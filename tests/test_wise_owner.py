import io
from datetime import date

import pandas as pd

from core import db
from core.parsers import detect, wise


def _xlsx():
    d = pd.DataFrame({
        "Date": ["2024-01-02 10:00:00", "2024-01-05 09:00:00", "2024-02-01 12:00:00", "2024-02-03 08:00:00"],
        " Description": ["Topped up account", "Card payment ACME SOFTWARE", "Received money from Example Co", "Fee"],
        " Value": [100.0, -20.0, 500.0, -1.5],
        " Balance": [100.0, 80.0, 500.0, 498.5],
        " Account Name": ["EXAMPLE LTD GBP", "EXAMPLE LTD GBP", "EXAMPLE LTD EUR", "EXAMPLE LTD EUR"],
        "Currency": ["GBP", "GBP", "EUR", "EUR"],
        "Desc 3": ["TRANSFER", "SUBSCRIPTIONS", "FEE REVENUE", "BANK CHARGES"],
    })
    b = io.BytesIO()
    d.to_excel(b, index=False)
    return b.getvalue()


def test_wise_parses_balances_and_labels():
    raw = _xlsx()
    assert detect(raw, "statement.xlsx") is wise
    ps = wise.parse(raw)
    assert ps.bank == "Wise" and ps.account_ref == "EXAMPLE LTD"
    assert {(c.currency, c.amount) for c in ps.cash} == {("GBP", 80.0), ("EUR", 498.5)}
    assert all(c.status == "ok" for c in ps.checks)
    assert [t.tx_type for t in ps.transactions] == ["deposit", "withdrawal", "deposit", "withdrawal"]
    assert ps.transactions[1].note == "Subscriptions"
    assert len({t.fingerprint(ps.account_ref) for t in ps.transactions}) == 4


def test_owner_map(tmp_path):
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    db.init_schema(eng)
    ps = wise.parse(_xlsx())
    db.save_statement(eng, ps, "s.xlsx", "sha1", wise.NAME)
    acc = db.accounts_overview(eng)
    db.save_account_settings(eng, int(acc["account_id"].iloc[0]), "Company Wise", None, "company", "Example Ltd")
    db.set_other_account_owner(eng, "Company assets", "Example Ltd")
    m = db.owner_map(eng)
    assert m["Company Wise"] == "Example Ltd" and m["Company assets"] == "Example Ltd"
    assert "Private funds" not in m
    w = db.account_wrappers(eng)
    assert w["wrapper"].iloc[0] == "company"      # left out of personal tax (not 'taxable')
