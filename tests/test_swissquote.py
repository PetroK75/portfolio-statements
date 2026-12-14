from pathlib import Path

import pandas as pd
import pytest

from core import db
from core.parsers import detect, swissquote
from core.payments import suggest_pairs

RAW = (Path(__file__).parent / "fixtures" / "swissquote_synthetic.csv").read_bytes()


def test_detect_and_period():
    assert detect(RAW, "transactions-from-01012024-to-30062024.csv") is swissquote
    st = swissquote.parse(RAW)
    assert str(st.period_start) == "2024-04-01" and str(st.period_end) == "2024-06-20"


def test_cash_checks_and_balances():
    st = swissquote.parse(RAW)
    assert {c.currency: c.amount for c in st.cash} == {"CHF": 7000.0, "USD": 19620.0}
    assert st.all_checks_ok
    assert {c.name: c.status for c in st.checks}["Cash = sum of movements (USD)"] == "ok"


def test_holdings_rebuilt_with_split_and_transfer():
    st = swissquote.parse(RAW)
    by = {p.instrument_key: p for p in st.positions}
    assert by["US0000000001"].quantity == pytest.approx(100)        # 60 - 10 = 50, split 2:1 -> 100
    assert by["CH0000000002"].quantity == 200 and by["CH0000000002"].cost_basis is None
    assert by["US0000000001"].cost_basis == pytest.approx(6010 * 50 / 60)


def test_transaction_types():
    st = swissquote.parse(RAW)
    kinds = sorted(t.tx_type for t in st.transactions)
    assert kinds.count("deposit") == 2 and kinds.count("withdrawal") == 1 and "transfer_in" in kinds
    sell = next(t for t in st.transactions if t.tx_type == "sell")
    assert sell.quantity == -10 and sell.amount == 1190


def test_payment_labels_survive_reimport_and_pairs(tmp_path):
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    st = swissquote.parse(RAW)
    db.save_statement(eng, st, "a.csv", "a" * 64, swissquote.NAME)
    p = db.payments(eng)
    assert len(p) == 3 and p["label"].isna().all()
    first = p.iloc[0]
    db.save_label(eng, int(first.account_id), first.fingerprint, "school fees", "spending")
    # undo + re-import the same statement: the label is still attached (same fingerprint)
    imp = db.list_imports(eng).iloc[0]["id"]
    db.delete_import(eng, int(imp))
    db.save_statement(eng, swissquote.parse(RAW), "a2.csv", "b" * 64, swissquote.NAME)
    p2 = db.payments(eng)
    assert (p2["label"] == "school fees").sum() == 1


def test_suggest_own_transfer_pairs():
    p = pd.DataFrame([
        dict(id=1, account_id=1, fingerprint="a", trade_date="2024-04-01", currency="EUR", amount=-1000.0,
             bank="Saxo", account_ref="1", label=None),
        dict(id=2, account_id=2, fingerprint="b", trade_date="2024-04-03", currency="EUR", amount=995.0,
             bank="SQ", account_ref="Swissquote", label=None),
        dict(id=3, account_id=2, fingerprint="c", trade_date="2024-04-03", currency="EUR", amount=700.0,
             bank="SQ", account_ref="Swissquote", label=None),
        dict(id=4, account_id=1, fingerprint="d", trade_date="2024-05-01", currency="USD", amount=-50.0,
             bank="Saxo", account_ref="1", label="already labelled"),
    ])
    pairs = suggest_pairs(p)
    assert len(pairs) == 1 and pairs[0]["out_id"] == 1 and pairs[0]["in_id"] == 2 and pairs[0]["days_apart"] == 2


def test_dividend_recorded_gross_with_withholding():
    raw = RAW.decode().replace(
        "15-06-2024 09:00:00;9000006;Dividend;ACME;Acme Corp;US0000000001;50.0;0.4;0.0;0.0;20.0;19620.0;USD",
        "15-06-2024 09:00:00;9000006;Dividend;ACME;Acme Corp;US0000000001;1.0;23.53;3.53;0.0;20.0;19620.0;USD").encode()
    st = swissquote.parse(raw)
    div = [t for t in st.transactions if t.tx_type == "dividend"][0]
    wht = [t for t in st.transactions if t.tx_type == "withholding_tax"][0]
    assert div.amount == pytest.approx(23.53) and wht.amount == pytest.approx(-3.53)
    assert st.all_checks_ok          # cash still reconciles: gross + withholding = net


def test_suggest_pairs_across_currencies():
    rates = {"EUR": pd.Series([0.86], index=pd.to_datetime(["2024-01-01"]))}
    from core.tax import to_gbp
    p = pd.DataFrame([
        dict(id=1, account_id=1, fingerprint="a", trade_date="2024-04-01", currency="GBP", amount=-50000.0,
             bank="Saxo", account_ref="1", label=None),
        dict(id=2, account_id=2, fingerprint="b", trade_date="2024-04-03", currency="EUR", amount=57500.0,
             bank="SQ", account_ref="S", label=None),                # 57,500 x 0.86 = 49,450 (1.1% off)
        dict(id=3, account_id=2, fingerprint="c", trade_date="2024-04-03", currency="EUR", amount=30000.0,
             bank="SQ", account_ref="S", label=None),
    ])
    pairs = suggest_pairs(p, to_gbp=lambda a, c, d: to_gbp(a, c, d, rates))
    assert len(pairs) == 1 and pairs[0]["in_id"] == 2 and pairs[0]["conversion"] == "GBP → EUR"
    assert suggest_pairs(p) == []                                   # without rates, no cross-currency match


SPEND = """Date;Order #;Transaction;Symbol;Name;ISIN;Quantity;Unit price;Costs;Accrued Interest;Net Amount;Balance;Currency
20-03-2025 10:00:00;7000012;Payment;;;;1;0;0;0;300.0;141950.0;USD
15-03-2025 10:00:00;7000011;Payment;;Example Feeder Z1 SCSP;;1;0;0;0;1000.0;141650.0;USD
10-03-2025 10:00:00;7000010;Debit;;Example Feeder Z1 Scsp;;1;0;0;0;-5000.0;140650.0;USD
05-03-2025 10:00:00;7000009;Debit;;Example Builders Ltd;;1;0;0;0;-2000.0;145650.0;USD
01-03-2025 10:00:00;7000008;Redemption;EXNT;EXAMPLE NOTE;US0000000099;1;100000;0;0;100000.0;147650.0;USD
01-03-2025 10:00:00;7000008;Redemption;EXNT;EXAMPLE NOTE;US0000000099;-4000;25;0;0;-;-;USD
31-01-2025 10:00:00;7000007;Coupon;EXNT;EXAMPLE NOTE;US0000000099;1;2000;0;0;2000.0;47650.0;USD
10-12-2024 10:00:00;7000006;Reversal (Securities transfer -  In);EXNT;EXAMPLE NOTE;US0000000099;4000;25.5;0;0;-;-;USD
15-11-2024 10:00:00;7000005;Securities transfer -  In;EXNT;EXAMPLE NOTE;US0000000099;4000;25.7;0;0;-;-;USD
01-11-2024 10:00:00;7000004;Securities transfer -  In;EXNT;EXAMPLE NOTE;US0000000099;4000;25.5;0;0;-;-;USD
05-10-2024 10:00:00;7000003;Card subscription fee;;;;1;0;0;0;-30.0;45650.0;USD
04-10-2024 10:00:00;7000002;Transaction card;;Example Cafe;;1;0;0;0;-20.0;45680.0;USD
01-10-2024 10:00:00;7000001;Payment;;;;1;0;0;0;45700.0;45700.0;USD
"""


def test_card_spending_named_payments_and_bond_events():
    st = swissquote.parse(SPEND.encode())
    assert st.all_checks_ok and not [w for w in st.warnings if "Unrecognised" in w]
    tx = st.transactions
    assert sorted(t.description for t in tx if t.tx_type == "expense") == ["Card subscription fee", "Card: Example Cafe"]
    assert any(t.description == "Debit: Example Builders Ltd" for t in tx)
    # the reversal cancels the transfer with the same price (1 Nov), leaving the 15 Nov one
    tin = [t for t in tx if t.tx_type == "transfer_in"]
    assert len(tin) == 1 and str(tin[0].trade_date) == "2024-11-15"
    red = next(t for t in tx if t.tx_type == "sell")
    assert red.quantity == -4000 and red.amount == 100000
    assert next(t for t in tx if t.tx_type == "interest").amount == 2000
    assert not st.positions


def test_payment_defaults_and_illiquid_holdings(tmp_path):
    from core.payments import illiquid_holdings, with_defaults
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    db.save_statement(eng, swissquote.parse(SPEND.encode()), "s.csv", "c" * 64, swissquote.NAME)
    p = with_defaults(db.payments(eng))
    card = p[p.tx_type == "expense"]
    assert len(card) == 2 and (card.category == "spending").all() and "Example Cafe" in set(card.label)
    named = p[p.description == "Debit: Example Builders Ltd"].iloc[0]
    assert named.label == "Example Builders Ltd" and named.auto
    todo = p[(p.tx_type != "expense") & p.label.isna()]
    assert len(todo) == 2                                  # the two payments with no name
    ill = illiquid_holdings(p)
    assert len(ill) == 1 and ill[0]["cost"] == 4000 and ill[0]["payments"] == 2   # 5,000 in, 1,000 back
    assert db.sync_illiquid(eng, ill) == 1
    m = db.read_table(eng, db.manual_items).iloc[0]
    assert m.kind == "illiquid" and m.value == 4000 and m.cost_basis == 4000 and m.holder == "Private funds"
    # a valuation you enter is kept when the cost moves; an untouched value follows the cost
    with eng.begin() as c:
        c.execute(db.manual_items.update().values(value=4500))
    db.sync_illiquid(eng, [dict(ill[0], cost=6000)])
    m = db.read_table(eng, db.manual_items).iloc[0]
    assert m.value == 4500 and m.cost_basis == 6000
    # your own saved label wins over the statement's name
    db.save_label(eng, int(named.account_id), named.fingerprint, "House works", "spending")
    p2 = with_defaults(db.payments(eng))
    assert p2[p2.fingerprint == named.fingerprint].iloc[0].label == "House works"


def test_base_currency_from_account_fees():
    assert swissquote.parse(SPEND.encode()).base_currency == "USD"     # no fees: most cash movements
    fee = SPEND.replace("05-10-2024 10:00:00;7000003;Card subscription fee;;;;1;0;0;0;-30.0;45650.0;USD",
                        "05-10-2024 10:00:00;7000003;Card subscription fee;;;;1;0;0;0;-30.0;-30.0;CHF")
    assert swissquote.parse(fee.encode()).base_currency == "CHF"


def test_account_names_and_settings(tmp_path):
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    db.save_statement(eng, swissquote.parse(SPEND.encode()), "s.csv", "d" * 64, swissquote.NAME)
    ov = db.accounts_overview(eng).iloc[0]
    assert ov.statement_base_currency == "USD" and ov.statements == 1 and ov.wrapper == "taxable"
    assert db.payments(eng)["account_name"].iloc[0] == "Swissquote from 2024-10"      # default
    db.save_account_settings(eng, int(ov.account_id), "SQ cards", "chf", "ISA")
    assert set(db.payments(eng)["account_name"]) == {"SQ cards"}
    assert set(db.all_transactions(eng)["account_name"]) == {"SQ cards"}
    ov = db.accounts_overview(eng).iloc[0]
    assert ov.base_currency == "CHF" and ov.wrapper == "ISA"
    db.save_account_settings(eng, int(ov.account_id), "  ", None, "taxable")     # blank name -> back to default
    assert db.payments(eng)["account_name"].iloc[0] == "Swissquote from 2024-10"


def test_new_columns_added_to_existing_tables(tmp_path):
    import sqlalchemy as sa
    url = f"sqlite:///{tmp_path/'old.db'}"
    raw = sa.create_engine(url)
    with raw.begin() as c:     # an account_settings table from before the new columns
        c.execute(sa.text("create table account_settings (account_id integer primary key, wrapper varchar(20) not null)"))
    eng = db.make_engine(url)
    cols = {c["name"] for c in sa.inspect(eng).get_columns("account_settings")}
    assert {"display_name", "base_currency"} <= cols


def test_one_fund_per_name_across_payment_currencies(tmp_path):
    from core.payments import illiquid_holdings
    p = pd.DataFrame([
        dict(trade_date="2025-01-10", currency="USD", amount=-5000.0, label="Example Feeder Z1 SCSP", category="illiquid investment"),
        dict(trade_date="2025-02-10", currency="USD", amount=-3000.0, label="Example Feeder Z1 Scsp", category="illiquid investment"),
        dict(trade_date="2025-03-10", currency="EUR", amount=-1000.0, label="example feeder z1  scsp", category="illiquid investment"),
    ])
    conv = lambda a, f, t, d: a * 1.10 if (f, t) == ("EUR", "USD") else (a / 1.10 if (f, t) == ("USD", "EUR") else None)
    [f] = illiquid_holdings(p, convert=conv)
    assert f["currency"] == "USD" and f["cost"] == pytest.approx(9100) and f["converted"] == 1
    [e] = illiquid_holdings(p, currency_of={f["key"]: "EUR"}, convert=conv)     # you set the fund to EUR
    assert e["currency"] == "EUR" and e["cost"] == pytest.approx(8000 / 1.10 + 1000)
    [m] = illiquid_holdings(p)                                                  # no rates: EUR one left out
    assert m["cost"] == 8000 and m["not_converted"] == 1

    # the extra row an earlier sync made per currency is merged into one
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    with eng.begin() as c:
        for ccy, v in (("USD", 8000), ("EUR", 1000)):
            c.execute(db.manual_items.insert().values(kind="illiquid", label="Example Feeder Z1 SCSP", currency=ccy,
                                                      value=v, cost_basis=v, holder="from payments", active=True,
                                                      notes=db.SYNC_NOTE))
    db.sync_illiquid(eng, [f])
    rows = db.read_table(eng, db.manual_items)
    assert len(rows) == 1 and rows.iloc[0].currency == "USD" and rows.iloc[0].value == pytest.approx(9100)
    assert rows.iloc[0].holder == "Private funds"
    db.sync_illiquid(eng, [e])          # currency changed to EUR: cost and untouched value follow
    r = db.read_table(eng, db.manual_items).iloc[0]
    assert r.currency == "EUR" and r.cost_basis == pytest.approx(round(8000 / 1.10 + 1000, 2)) and r.value == r.cost_basis


def test_other_account_currency(tmp_path):
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    db.set_other_account_currency(eng, "Private funds", "usd")
    db.set_other_account_currency(eng, "Private funds", "EUR")
    t = db.read_table(eng, db.other_accounts)
    assert t.to_dict("records") == [{"name": "Private funds", "base_currency": "EUR", "owner": None}]


def test_reimport_with_comments_and_newer_rows_keeps_labels(tmp_path):
    """Rows saved by the earlier, position-based ids are re-matched by content; your
    comments become labels unless you've set one; a newer row is the only new one."""
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    first = swissquote.parse(SPEND.encode())
    db.save_statement(eng, first, "a.csv", "e" * 64, swissquote.NAME)
    # make the saved rows look like an earlier version saved them (old position-based ids)
    with eng.begin() as c:
        for t, fp in db.statement_fingerprints(first):
            old = db._legacy_fp(t, first.account_ref)
            if old:
                c.execute(db.transactions.update().where(db.transactions.c.fingerprint == fp).values(fingerprint=old))
    p = db.payments(eng)
    unnamed = p[p.description.str.contains("not given")].sort_values("trade_date")
    kept = unnamed.iloc[0]
    db.save_label(eng, int(kept.account_id), kept.fingerprint, "Set in the app", "income")

    # the same history with a Comment column, plus a newer row at the top (positions shift)
    lines = SPEND.strip().splitlines()
    hdr = lines[0] + ";Comment"
    body = [l + (";my note" if (";Payment;;;" in l) else ";") for l in lines[1:]]
    newer = "25-03-2025 10:00:00;7000013;Transaction card;;Example Shop;;1;0;0;0;-10.0;141940.0;USD;"
    again = "\n".join([hdr, newer] + body) + "\n"
    st = swissquote.parse(again.encode())
    pv = db.preview_transactions(eng, st)
    assert pv["new"] == 1 and pv["notes"] == 2 and pv["notes_to_labels"] == 1 and pv["notes_differ"] == 1
    res = db.save_statement(eng, st, "b.csv", "f" * 64, swissquote.NAME)
    assert res["transactions_new"] == 1 and res["labels_from_comments"] == 1
    p2 = db.payments(eng)
    assert len(db.all_transactions(eng)) == len(first.transactions) + 1
    lab = p2[p2.label == "Set in the app"]
    assert len(lab) == 1 and lab.iloc[0].trade_date == kept.trade_date and lab.iloc[0].amount == kept.amount
    assert (p2.label == "my note").sum() == 1
    assert db.preview_transactions(eng, swissquote.parse(again.encode()))["new"] == 0     # stable from now on


def test_only_comment_columns_become_labels():
    lines = SPEND.strip().splitlines()
    hdr = lines[0] + ";Arising Tax Year;GBP Net Amount;My notes"
    body = [l + ";2024/2025;123.45;" + ("paid the builder" if "7000009" in l else "") for l in lines[1:]]
    st = swissquote.parse(("\n".join([hdr] + body) + "\n").encode())
    notes = [t.note for t in st.transactions if t.note]
    assert notes == ["paid the builder"]          # workings columns ignored, 'notes' column read



def test_same_day_conversions_marked_spot_fx():
    from core.payments import mark_spot_fx
    rate = {"GBP": 1.0, "EUR": 0.85, "CHF": 0.90, "USD": 0.78}
    to_gbp = lambda a, c, d: a * rate[c]
    p = pd.DataFrame([
        dict(account_id=1, trade_date="2024-02-02", tx_type="withdrawal", currency="CHF", amount=-40000.0, label=None, category=None),
        dict(account_id=1, trade_date="2024-02-02", tx_type="deposit", currency="USD", amount=46100.0, label=None, category=None),
        dict(account_id=1, trade_date="2024-03-01", tx_type="deposit", currency="EUR", amount=5000.0, label=None, category=None),   # real deposit
        dict(account_id=2, trade_date="2024-02-02", tx_type="deposit", currency="EUR", amount=42300.0, label=None, category=None),  # other account
        dict(account_id=1, trade_date="2024-04-01", tx_type="withdrawal", currency="EUR", amount=-1000.0, label="mine", category="gift"),
        dict(account_id=1, trade_date="2024-04-01", tx_type="deposit", currency="USD", amount=1090.0, label=None, category=None),
    ])
    out = mark_spot_fx(p, to_gbp)
    assert list(out["category"].iloc[:2]) == ["spot FX", "spot FX"] and out["label"].iloc[0] == "Spot FX CHF → USD"
    assert out["category"].iloc[2:4].isna().all()                  # lone deposit / other account untouched
    assert out["label"].iloc[4] == "mine" and pd.isna(out["category"].iloc[5])   # your label wins; no pair left


def test_paying_services_is_commission_and_loans_go_to_loans(tmp_path):
    from core.payments import sync_private_funds, with_defaults
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    st = swissquote.parse(RAW)                      # the fixture has one 'Paying Services' debit
    db.save_statement(eng, st, "a.csv", "a" * 64, swissquote.NAME)
    p = with_defaults(db.payments(eng))
    ps = p[p.description.str.startswith("Paying Services")].iloc[0]
    assert ps.category == "commission" and ps.label == "Swissquote flat-fee trading"
    other = p[~p.description.str.startswith("Paying Services")].iloc[0]
    db.save_label(eng, int(other.account_id), other.fingerprint, "EXAMPLE CO LOAN", "illiquid investment")
    sync_private_funds(eng)
    m = db.read_table(eng, db.manual_items).set_index("label")
    assert m.loc["EXAMPLE CO LOAN", "holder"] == "Loans"


def test_crypto_moved_out_with_no_money_is_a_transfer_out():
    raw = (RAW.decode("utf-8").rstrip("\n") + "\n"
           "21-06-2024 10:00:00;9990001;Crypto Deposit;BTC;\"BTC\";EX0X00XBT000;2.0;0;0.00;0.00;-;;USD\n"
           "21-06-2024 11:00:00;9990002;Withdrawal;BTC;\"BTC\";EX0X00XBT000;0.5;0;0.00;0.00;-;;USD\n").encode()
    st = swissquote.parse(raw)
    out = [t for t in st.transactions if t.instrument_key == "EX0X00XBT000" and t.tx_type == "transfer_out"]
    assert len(out) == 1 and out[0].quantity == -0.5 and out[0].amount == 0
    assert not [t for t in st.transactions if t.tx_type == "withdrawal" and t.description.startswith("Withdrawal: ")]
    assert {p.instrument_key: p.quantity for p in st.positions}["EX0X00XBT000"] == pytest.approx(1.5)
