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
