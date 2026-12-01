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
