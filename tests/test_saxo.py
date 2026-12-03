from datetime import date

import pytest

from core import db
from core.parsers import detect, saxo
from tests import saxo_fixture as fx


@pytest.fixture
def raw():
    return fx.build()


def test_detect(raw):
    assert detect(raw, "AggregatedAmounts_1_2026-10-01_2026-10-03.xlsx") is saxo
    assert not saxo.sniff(b"Statement,Header,Field Name,Field Value\n")


def test_header(raw):
    st = saxo.parse(raw)
    assert st.bank == "Saxo" and st.account_ref == "12345" and st.base_currency == "CHF"
    assert st.period_start == date(2026, 10, 1) and st.period_end == date(2026, 10, 3)


def test_positions_latest_snapshot_only(raw):
    st = saxo.parse(raw)
    by = {p.symbol: p for p in st.positions}
    assert set(by) == {"EXS1:xetr", "AAPL:xnas", "SPXW:xcbf"}       # OLD sold before last day
    assert by["EXS1:xetr"].market_value == 15500 and by["EXS1:xetr"].currency == "EUR"
    assert by["AAPL:xnas"].currency == "USD" and by["AAPL:xnas"].quantity is None
    assert by["EXS1:xetr"].instrument_key == "Saxo:101"


def test_derived_cost(raw):
    st = saxo.parse(raw)
    by = {p.symbol: p for p in st.positions}
    assert by["EXS1:xetr"].cost_basis == pytest.approx(15010)
    assert by["AAPL:xnas"].cost_basis == pytest.approx(7516.25)
    assert by["SPXW:xcbf"].cost_basis == pytest.approx(-798)          # net premium received


def test_cash(raw):
    st = saxo.parse(raw)
    assert {c.currency: round(c.amount, 2) for c in st.cash} == {"EUR": 6187, "USD": 3292.37}


def test_transactions(raw):
    st = saxo.parse(raw)
    types = sorted(t.tx_type for t in st.transactions)
    assert len(types) == 15
    assert types.count("buy") == 3 and types.count("sell") == 2      # premium received counts as sell
    assert types.count("fx") == 2 and "deposit" in types and "dividend" in types
    assert not any("Position Values" in t.description or "Net P/L" in t.description for t in st.transactions)


def test_checks_pass(raw):
    st = saxo.parse(raw)
    status = {c.name: c.status for c in st.checks}
    assert status["Account value 2026-10-03 (CHF)"] == "ok"
    assert status["Cash rebuilt from bookings (EUR)"] == "ok"
    assert status["Cash rebuilt from bookings (USD)"] == "ok"
    assert st.all_checks_ok


def test_account_value_mismatch_blocks():
    st = saxo.parse(fx.build(account_value=fx.ACCOUNT_VALUE + 500))
    assert not st.all_checks_ok


def test_cash_rebuild_mismatch_is_informational():
    rows = [r for r in fx.ROWS if not (r[4] == "Cash Amount")]          # file starts after the deposit
    st = saxo.parse(fx.build(rows))
    cash_checks = [c for c in st.checks if c.name.startswith("Cash rebuilt")]
    assert any(c.status == "mismatch" for c in cash_checks)
    assert st.all_checks_ok                                             # doesn't block saving


def test_suggest_yahoo():
    assert saxo.suggest_yahoo("EXS1:xetr") == "EXS1.DE"
    assert saxo.suggest_yahoo("BRK.B:xnys") == "BRK-B"
    assert saxo.suggest_yahoo("VUSA:xlon") == "VUSA.L"
    assert saxo.suggest_yahoo("SPXW:xcbf") is None


def test_overlapping_exports_dedupe(raw, tmp_path):
    engine = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    st = saxo.parse(raw)
    assert {k: v for k, v in db.preview_transactions(engine, st).items() if k in ("total", "duplicates", "new")} == {"total": 15, "duplicates": 0, "new": 15}
    db.save_statement(engine, st, "a.xlsx", "a" * 64, saxo.NAME)
    # a later export overlapping the same days plus one new booking
    later = saxo.parse(fx.build(fx.ROWS + [fx.row("04-10-2026", fx.EUR, "Client Custody Fee", -3)]))
    assert {k: v for k, v in db.preview_transactions(engine, later).items() if k in ("total", "duplicates", "new")} == {"total": 16, "duplicates": 15, "new": 1}
    r = db.save_statement(engine, later, "b.xlsx", "b" * 64, saxo.NAME)
    assert r["transactions_new"] == 1 and len(db.all_transactions(engine)) == 16
    assert db.find_duplicate_transactions(engine).empty
