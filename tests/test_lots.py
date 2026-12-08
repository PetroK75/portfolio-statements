from datetime import date

import pandas as pd
import pytest

from core import db
from core.lots import fill_gbp, from_upload


def test_upload_reads_currency_from_explicit_or_named_columns():
    a = from_upload(pd.DataFrame({"currency": ["eur"], "cost_ccy": [5000.0]}))
    assert a.iloc[0].currency == "EUR" and a.iloc[0].cost_ccy == 5000
    b = from_upload(pd.DataFrame({"probate_value_eur": [1234.5]}))
    assert b.iloc[0].currency == "EUR" and b.iloc[0].cost_ccy == 1234.5
    c = from_upload(pd.DataFrame({"gbp_cost": [1.0]}))
    assert pd.isna(c.iloc[0].currency)


def test_gbp_filled_from_own_currency_at_lot_date_and_kept_when_given():
    lots = pd.DataFrame([dict(lot_date=date(2025, 7, 9), currency="EUR", cost_ccy=10000.0, gbp_cost=None),
                         dict(lot_date=date(2025, 7, 9), currency="EUR", cost_ccy=10000.0, gbp_cost=8500.0),
                         dict(lot_date=date(2025, 7, 9), currency="GBP", cost_ccy=700.0, gbp_cost=None)])
    out = fill_gbp(lots, lambda c, d: 0.8629 if (c, d) == ("EUR", date(2025, 7, 9)) else None)
    assert list(out.gbp_cost) == [pytest.approx(8629.0), 8500.0, 700.0]


def test_lot_currency_columns_saved(tmp_path):
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    db.replace_rows(eng, db.opening_lots, pd.DataFrame([dict(instrument_key="GEN:EXAMPLE", description="Example",
                                                             lot_date=date(2025, 7, 9), quantity=10.0, gbp_cost=862.9,
                                                             basis="inherited", notes=None, currency="EUR",
                                                             cost_ccy=1000.0)]))
    r = db.read_table(eng, db.opening_lots).iloc[0]
    assert r.currency == "EUR" and r.cost_ccy == 1000 and r.gbp_cost == pytest.approx(862.9)


def test_tax_converts_lot_currency_at_lot_date_unless_gbp_fixed():
    from core.tax_report import build, year_buckets
    rates = {"EUR": pd.Series([0.80, 0.86], index=pd.to_datetime(["2020-01-01", "2025-07-09"]))}
    tx = pd.DataFrame([dict(account_id=1, trade_date="2025-09-01", tx_type="sell", instrument_key="GEN:EXAMPLE",
                            quantity=-10.0, amount=1200.0, currency="EUR", symbol="Example", description="Sell 10")])
    lots = pd.DataFrame([dict(instrument_key="GEN:EXAMPLE", description="Example", lot_date="2025-07-09", quantity=10.0,
                              gbp_cost=None, basis="inherited", notes=None, currency="EUR", cost_ccy=1000.0)])
    rep = build(tx, pd.DataFrame(), lots, pd.DataFrame(), rates)
    assert year_buckets(rep, "2025/26")["Shares – gains"] == pytest.approx(1200 * 0.86 - 1000 * 0.86)
    fixed = lots.assign(gbp_cost=800.0)              # a GBP cost you fixed wins
    rep2 = build(tx, pd.DataFrame(), fixed, pd.DataFrame(), rates)
    assert year_buckets(rep2, "2025/26")["Shares – gains"] == pytest.approx(1200 * 0.86 - 800)


def test_lots_file_recognised_by_its_columns():
    import importlib
    src = open("views/import_statement.py").read()
    ns = {}
    exec(src[src.index("def _is_lots_file"):src.index("def _suggest")], ns)
    f = ns["_is_lots_file"]
    assert f(b"date,gbp_cost,basis,instrument_description,quantity,notes\n")
    assert f(b"date,instrument_description,quantity,currency,cost_ccy,gbp_cost,basis,notes\n")
    assert not f(b"Date;Order #;Transaction;Symbol\n")


def test_manual_entries_build_illiquid_holdings_and_close_on_exit(tmp_path):
    from core.payments import sync_private_funds
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    flows = pd.DataFrame([
        dict(flow_date=date(2022, 1, 1), holding="Example Fund I", holder="Private funds", kind="paid in", currency="USD", amount=1000.0),
        dict(flow_date=date(2023, 1, 1), holding="example fund  i", holder=None, kind="paid in", currency="USD", amount=500.0),
        dict(flow_date=date(2024, 1, 1), holding="Example Fund I", holder=None, kind="received", currency="USD", amount=200.0),
        dict(flow_date=date(2021, 1, 1), holding="Example Loan", holder="Loans", kind="paid in", currency="EUR", amount=300.0),
        dict(flow_date=date(2025, 1, 1), holding="Example Loan", holder="Loans", kind="exit", currency="EUR", amount=300.0),
    ])
    db.replace_rows(eng, db.manual_flows, flows)
    sync_private_funds(eng)
    m = db.read_table(eng, db.manual_items).set_index("label")
    assert m.loc["Example Fund I", "cost_basis"] == pytest.approx(1300) and m.loc["Example Fund I", "holder"] == "Private funds"
    assert bool(m.loc["Example Fund I", "active"]) and m.loc["Example Fund I", "value"] == pytest.approx(1300)
    assert m.loc["Example Loan", "cost_basis"] == pytest.approx(0) and not bool(m.loc["Example Loan", "active"])
    assert m.loc["Example Loan", "holder"] == "Loans"


def test_entries_file_recognised_and_added_once(tmp_path):
    from core import flows
    raw = (b"date,holding,account,type,currency,amount,quantity,notes,tax\n"
           b"2022-01-01,Example Fund I,Private funds,paid in,USD,1000,,,\n"
           b"2023-01-01,Example EIS Co,Private funds,paid in,GBP,500,100,,EIS\n")
    assert flows.is_entries_file(raw) and not flows.is_entries_file(b"date,gbp_cost,basis,instrument_description\n")
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    add, bad = flows.plan(eng, flows.read(raw))
    assert len(add) == 2 and bad.empty and flows.add(eng, add) == 2
    assert flows.plan(eng, flows.read(raw))[0].empty
    m = db.read_table(eng, db.manual_items).set_index("label")
    assert m.loc["Example EIS Co", "tax_scheme"] == "EIS"
