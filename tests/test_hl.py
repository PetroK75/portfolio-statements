"""HL transaction-history export: parsing, merging years and sub-accounts, holdings and
cash rebuilt from the full history, ISA treatment, and batch import. Made-up data."""
import pytest

from core import batch, db
from core.parsers import detect, hl

HEAD = ("Portfolio Summary\nClient Name:,Example Client\nClient Number:,1234567\nValuation as at,03-12-2026 12:00\n\n"
        "Trade date,Settle date,Reference,Description,Unit cost (p),Quantity,Value (\xa3)\n")
CAP_2024 = HEAD + "\n".join([
    '"10/12/2024","10/12/2024","MANAGE FEE","HL Stocks & Shares ISA To A/C 00C0000000000","n/a","n/a","-3.75"',
    '"05/11/2024","07/11/2024","B000000002","Example Homes plc Ordinary 10p 500 @  1200.00","1200.00","500.000000","-6011.95"',
    '"01/11/2024","01/11/2024","Transfer","Transfer from Income Account ","n/a","n/a","150.00"',
    '"01/10/2024","01/10/2024","INTEREST","Interest From 01/09/2024 TO 30/09/2024","n/a","n/a","2.10"',
    '"02/05/2024","04/05/2024","B000000001","Example Homes plc Ordinary 10p 1000 @  1000.00","1000.00","1,000.000000","-10011.95"',
    '"01/05/2024","01/05/2024","Card Web","Opening Subscription ","n/a","n/a","20000.00"',
]) + "\n"
CAP_2025 = HEAD + "\n".join([
    '"10/03/2025","12/03/2025","S000000003","Example Homes plc Ordinary 10p 300 @  1300.00","1300.00","300.000000","3888.05"',
]) + "\n"
INC_2024 = HEAD + "\n".join([
    '"01/11/2024","01/11/2024","Transfer","Transfer to Capital Account ","n/a","n/a","-150.00"',
    '"28/10/2024","28/10/2024","ST DIV","Example Homes plc Ordinary 10p Dividend Payment","n/a","1,000.000000","150.00"',
]) + "\n"


def enc(s):
    return s.encode("cp1252")


def test_detect_and_parse_one_file():
    raw = enc(CAP_2024)
    assert detect(raw, "portfolio-summary.csv") is hl
    st = hl.parse(raw, "portfolio-summary.csv")
    kinds = sorted(t.tx_type for t in st.transactions)
    assert kinds == ["buy", "buy", "deposit", "fee", "interest", "internal"]
    assert st.account_ref == "HL 1234567" and st.wrapper == "ISA" and st.rebuild_from_history
    buy = next(t for t in st.transactions if t.tx_type == "buy")
    assert buy.price == pytest.approx(10.0) and buy.fees == pytest.approx(11.95)   # pence -> pounds; dealing charge


def test_merge_years_and_sub_accounts_rebuilds_holdings_and_checks():
    parts = [hl.parse_one(enc(x), n) for x, n in ((CAP_2024, "a"), (CAP_2025, "b"), (INC_2024, "c"), (CAP_2024, "a2"))]
    st = hl.merge(parts)                                    # the repeated file adds nothing
    assert len(st.transactions) == 6 + 1 + 2
    [p] = st.positions
    assert p.quantity == 1200 and p.close_price == pytest.approx(13.0)
    assert p.cost_basis == pytest.approx((10011.95 + 6011.95) * 1200 / 1500)
    assert st.cash[0].amount == pytest.approx(20000 - 10011.95 + 2.10 - 6011.95 - 3.75 + 3888.05 + 150)
    assert st.all_checks_ok and {c.name: c.status for c in st.checks}["Dividend holdings match the rebuilt quantities"] == "ok"


def test_batch_import_then_newer_file_alone(tmp_path):
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    items, skipped = batch.analyse(eng, [("a.csv", enc(CAP_2024)), ("c.csv", enc(INC_2024)), ("a.csv", enc(CAP_2024)),
                                         ("x.csv", b"not a statement")])
    assert len(items) == 1 and len(items[0]["names"]) == 2
    assert {why.split(" ")[0] for _, why in skipped} == {"same", "format"}
    it = items[0]
    db.save_statement(eng, it["st"], ",".join(it["names"]), it["sha"], it["parser"].NAME)
    acc = db.accounts_overview(eng).iloc[0]
    assert acc.wrapper == "ISA"
    assert db.current_positions(eng).iloc[0].quantity == 1500
    # the next year on its own: holdings are rebuilt from everything saved
    items, _ = batch.analyse(eng, [("b.csv", enc(CAP_2025))])
    assert items[0]["st"].all_checks_ok and items[0]["pv"]["new"] == 1
    db.save_statement(eng, items[0]["st"], "b.csv", items[0]["sha"], "hl")
    assert db.current_positions(eng).iloc[0].quantity == 1200
    # uploading the same files again: nothing to do
    items, skipped = batch.analyse(eng, [("a.csv", enc(CAP_2024)), ("c.csv", enc(INC_2024)), ("b.csv", enc(CAP_2025))])
    assert not items and all("already imported" in why for _, why in skipped)
    # internal sweeps aren't payments; the subscription is
    assert list(db.payments(eng)["tx_type"]) == ["deposit"]


SIPP_CAP = HEAD + "\n".join([
    '"11/12/2024","11/12/2024","MANAGE FEE","HL SIPP To A/C 00C0000000000","n/a","n/a","-4.00"',
    '"03/12/2024","03/12/2024","Transfer","Transfer from Income Account","n/a","n/a","80.00"',
    '"20/06/2024","22/06/2024","B000000009","Example Airlines SA Ord EUR0.10 (CDI) 1000 @  300.00","300.00","1,000.000000","-3011.95"',
    '"15/06/2024","15/06/2024","SP000000001","SIPP Contribution Claim","n/a","n/a","500.00"',
    '"01/06/2024","01/06/2024","Card Web","Sipp Contribution","n/a","n/a","2000.00"',
    '"01/05/2024","01/05/2024","COMMISSION","Trading Offer Refund From 01/04/2024 To 30/04/2024","n/a","n/a","5.95"',
]) + "\n"
SIPP_INC = HEAD + "\n".join([       # no product clue in this one
    '"03/12/2024","03/12/2024","Transfer","Transfer to Capital Account","n/a","n/a","-80.00"',
    '"01/12/2024","01/12/2024","OVR CR","Example Airlines SA Ord EUR0.10 (CDI) Overseas Dividend Payment","n/a","1,000.000000","80.00"',
]) + "\n"


def test_sipp_rows_and_clue():
    st = hl.parse_one(enc(SIPP_CAP), "s")
    assert st.product == "SIPP" and st.account_ref == "HL 1234567 SIPP" and st.wrapper == "SIPP" and not st.warnings
    by = {t.description.split(":")[0]: t for t in st.transactions}
    assert by["SIPP tax relief (HMRC)"].tx_type == "deposit" and by["SIPP tax relief (HMRC)"].amount == 500
    refund = next(t for t in st.transactions if "Refund" in t.description)
    assert refund.tx_type == "fee" and refund.amount == pytest.approx(5.95)
    inc = hl.parse_one(enc(SIPP_INC), "i")
    assert inc.product is None and inc.account_ref.endswith("(product unknown)")
    div = next(t for t in inc.transactions if t.tx_type == "dividend")
    buy = next(t for t in st.transactions if t.tx_type == "buy")
    assert div.instrument_key == buy.instrument_key           # overseas dividend names the same security


def test_isa_and_sipp_with_one_client_number_become_two_accounts(tmp_path):
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    files = [("isa_cap.csv", enc(CAP_2024)), ("isa_inc.csv", enc(INC_2024)), ("sipp_cap.csv", enc(SIPP_CAP)),
             ("sipp_inc.csv", enc(SIPP_INC))]
    items, skipped = batch.analyse(eng, files)
    assert not skipped and len(items) == 2
    by = {it["st"].account_ref: it for it in items}
    assert set(by) == {"HL 1234567", "HL 1234567 SIPP"}
    assert sorted(by["HL 1234567 SIPP"]["names"]) == ["sipp_cap.csv", "sipp_inc.csv"]    # linked by the sweep
    assert all(it["st"].all_checks_ok for it in items)
    for it in items:
        db.save_statement(eng, it["st"], ",".join(it["names"]), it["sha"], "hl")
    acc = db.accounts_overview(eng).set_index("account_ref")
    assert acc.loc["HL 1234567", "wrapper"] == "ISA" and acc.loc["HL 1234567 SIPP", "wrapper"] == "SIPP"


def test_clue_less_file_alone_is_placed_by_saved_history_or_held_back(tmp_path):
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    items, skipped = batch.analyse(eng, [("sipp_inc.csv", enc(SIPP_INC))])
    assert not items and "can't tell which HL account" in skipped[0][1]
    items, _ = batch.analyse(eng, [("sipp_cap.csv", enc(SIPP_CAP))])
    db.save_statement(eng, items[0]["st"], "sipp_cap.csv", items[0]["sha"], "hl")
    items, skipped = batch.analyse(eng, [("sipp_inc.csv", enc(SIPP_INC))])
    assert not skipped and items[0]["st"].account_ref == "HL 1234567 SIPP"


def test_name_queries_drop_share_class_details():
    from core.automap import name_queries
    assert name_queries("XY Group plc Ordinary 5p")[0] == "XY Group"
    assert "Examplecap Frontier Opportunity Fund" in name_queries("Examplecap Frontier Opportunity Fund Ltd USD0.01")
    assert "Example Airlines" in name_queries("Example Airlines SA Ord EUR0.10 (CD")
    assert "Exampleshares Example Internet UCITS ETF" in name_queries("Exampleshares ICAV Example Internet UCITS ETF GBP")


FS_CAP = HEAD + "\n".join([
    '"10/12/2025","10/12/2025","MANAGE FEE","HL Stocks & Shares ISA To A/C 00C0000000000","n/a","n/a","-3.75"',
    '"10/12/2025","10/12/2025","MANAGE FEE","HL SIPP To A/C 00C0000000000","n/a","n/a","-4.00"',
    '"20/10/2025","20/10/2025","TKO CR","Example Foods plc ORD GBP0.005 Net Takeover Payment","n/a","n/a","1800.00"',
    '"22/04/2025","22/04/2025","INT CR","Treasury 4.5% 07/09/2034 Gilt Interest Payment Bulk","n/a","n/a","225.00"',
    '"03/03/2025","05/03/2025","S000000021","Treasury 4.5% 07/09/2034 Gilt 5000 @  99.00","99.00","5,000.000000","4950.00"',
    '"02/01/2025","04/01/2025","B000000020","Treasury 4.5% 07/09/2034 Gilt 10000 @  97.00","97.00","10,000.000000","-9700.00"',
    '"01/01/2025","01/01/2025","FPD","Payment to Client Bank A/C:000000/******00","n/a","n/a","-500.00"',
    '"01/12/2024","01/12/2024","Card Web","Vantage Fund Receipt","n/a","n/a","15000.00"',
]) + "\n"


def test_fund_and_share_paying_other_fees_gilts_and_takeover(tmp_path):
    st = hl.parse_one(enc(FS_CAP), "fs")
    assert st.product == "F&S" and st.account_ref == "HL 1234567 Fund & Share" and st.wrapper == "taxable"
    kinds = {t.description.split(":")[0]: t.tx_type for t in st.transactions}
    assert kinds["Paid to your bank account"] == "withdrawal" and kinds["Coupon"] == "interest"
    tko = next(t for t in st.transactions if t.description.startswith("Takeover"))
    assert tko.tx_type == "sell" and tko.quantity is None
    merged = hl.merge([st])
    assert any("Takeover payment" in w for w in merged.warnings)
    # tax: gilt gain left out; the takeover uses an opening lot's quantity and cost
    import pandas as pd
    from core.tax_report import build, year_buckets
    tx = pd.DataFrame([dict(account_id=1, trade_date=t.trade_date, tx_type=t.tx_type, instrument_key=t.instrument_key,
                            quantity=t.quantity, amount=t.amount, currency="GBP", symbol=t.symbol,
                            description=t.description) for t in st.transactions])
    lots = pd.DataFrame([dict(lot_date="2021-06-01", gbp_cost=1000.0, basis="purchased", description="Example Foods",
                              quantity=500.0, instrument_key=tko.instrument_key, notes=None)])
    rep = build(tx, pd.DataFrame(), lots, pd.DataFrame(), {}, commissions=None)
    b = year_buckets(rep, "2025/26")
    assert b["Shares – gains"] == pytest.approx(800)               # £1,800 takeover - £1,000 cost; gilt excluded
    assert any("gilt" in n for n in rep.notes)
    assert b["Interest received"] == pytest.approx(225)          # gilt coupon is income (22 Apr 2025 -> 2025/26)


def test_takeover_with_quantityless_lot_uses_whole_cost():
    import pandas as pd
    from core.tax_report import build, year_buckets
    st = hl.parse_one(enc(FS_CAP), "fs")
    tko = next(t for t in st.transactions if t.description.startswith("Takeover"))
    tx = pd.DataFrame([dict(account_id=1, trade_date=tko.trade_date, tx_type="sell", instrument_key=tko.instrument_key,
                            quantity=None, amount=tko.amount, currency="GBP", symbol=tko.symbol, description=tko.description)])
    lots = pd.DataFrame([dict(lot_date="2014-04-29", gbp_cost=None, basis="purchased", description="Example Foods (old name)",
                              quantity=None, instrument_key=tko.instrument_key, notes=None, currency="GBP", cost_ccy=1000.0)])
    rep = build(tx, pd.DataFrame(), lots, pd.DataFrame(), {})
    assert year_buckets(rep, "2025/26")["Shares – gains"] == pytest.approx(800)
