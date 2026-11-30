import copy
from datetime import date

import pytest

from core import db
from core.parsers import saxo_pdf
from tests import saxo_pdf_fixture as fx


@pytest.fixture
def st():
    return saxo_pdf.parse_pages(fx.pages())


def test_header(st):
    assert st.bank == "Saxo" and st.account_ref == "12345" and st.base_currency == "EUR"
    assert (st.period_start, st.period_end) == (date(2026, 10, 1), date(2026, 10, 31))


def test_holdings_with_quantity_cost_isin(st):
    by = {p.instrument_key: p for p in st.positions}
    etf = by["DE0005933931"]
    assert etf.quantity == 100 and etf.symbol == "EXS1:xetr" and etf.currency == "EUR"
    assert etf.cost_basis == pytest.approx(15010) and etf.market_value == pytest.approx(15500)
    assert etf.close_price == 155 and etf.multiplier == 1


def test_option_holding(st):
    opt = next(p for p in st.positions if p.asset_class == "Option")
    assert opt.instrument_key == "Saxo:OPT:SPX:2026-12-18:5000:P"
    assert opt.quantity == -2 and opt.multiplier == 100
    assert opt.cost_basis == pytest.approx(-2 * 40 * 100) and opt.market_value == pytest.approx(-6000)
    assert opt.isin is None
    assert opt.description == "SPX 18 Dec 2026 5000 Put"


def test_cash_from_overview(st):
    assert {c.currency: c.amount for c in st.cash} == {"EUR": 5000, "GBP": 0, "USD": 18010}
    assert st.totals["account_value_client_ccy"] == pytest.approx(31750.40)


def test_transactions(st):
    by_type = sorted(t.tx_type for t in st.transactions)
    # holdings with no purchase in the statement (ACM, LSE1) become transfers in
    assert by_type == ["buy", "deposit", "deposit", "dividend", "sell", "transfer_in", "transfer_in", "withdrawal"]
    buy = next(t for t in st.transactions if t.tx_type == "buy")
    assert buy.external_id == "5550001111" and buy.quantity == 100 and buy.amount == -15010 and buy.fees == -10
    sell = next(t for t in st.transactions if t.tx_type == "sell")
    assert sell.quantity == -2 and sell.amount == pytest.approx(7997.5)


def test_checks_all_pass(st):
    status = {c.name: c.status for c in st.checks}
    assert status == {
        "Holdings value (EUR)": "ok", "Holdings value (GBP)": "ok", "Holdings value (USD)": "ok",
        "Holdings page totals": "ok",
        "Cash = start + bookings (EUR)": "ok", "Cash = start + bookings (USD)": "ok",
        "Trades reconcile with holdings (securities)": "ok",
    }
    assert st.all_checks_ok


def test_missing_booking_blocks():
    pages = fx.pages()
    pages[4] = [w for w in pages[4] if abs(w.top - 150) > 1]          # drop the EUR withdrawal row
    st = saxo_pdf.parse_pages(pages)
    assert {c.name: c.status for c in st.checks}["Cash = start + bookings (EUR)"] == "mismatch"
    assert not st.all_checks_ok


def test_missing_holding_blocks():
    pages = fx.pages()
    pages[2] = [w for w in pages[2] if abs(w.top - 72) > 1]           # drop the ETF row
    st = saxo_pdf.parse_pages(pages)
    assert not st.all_checks_ok


def test_trade_id_dedupe_across_reports(st, tmp_path):
    engine = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    db.save_statement(engine, st, "oct.pdf", "a" * 64, saxo_pdf.NAME)
    # a later report covering the same trade, laid out differently (description text changed)
    later = copy.deepcopy(st)
    for t in later.transactions:
        if t.external_id:
            t.description = "different layout " + t.description
    pv = db.preview_transactions(engine, later)
    assert pv["duplicates"] == len(st.transactions)


def test_detect_rejects_non_pdf():
    assert not saxo_pdf.sniff(b"Statement,Header,Field Name,Field Value\n")


def test_pence_quoted_gbp_holding(st):
    p = next(x for x in st.positions if x.instrument_key == "GB00BH4HKS39")
    assert p.currency == "GBP" and p.quantity == 1000 and p.multiplier == 1
    assert p.close_price == pytest.approx(3.00)            # 300p -> £3.00
    assert p.cost_basis == pytest.approx(2500)             # 1,000 x 250p, not £250,000
    assert p.market_value == pytest.approx(3000)


def test_unit_factors():
    assert saxo_pdf._unit_factors(1000, 250, 1.0, 2500) == (1.0, 100.0)     # pence
    assert saxo_pdf._unit_factors(-2, 40, 1.0, -8000) == (100.0, 1.0)       # option contract
    assert saxo_pdf._unit_factors(100, 155, 1.0, 15500) == (1.0, 1.0)


def test_names_cleaned_and_bounded(st):
    by = {p.instrument_key: p for p in st.positions}
    assert by["DE0005933931"].description == "iShares Core DAX UCITS ETF"
    assert by["DE000A1B2C34"].description == "Acme Holdings Inc."      # no tail from the ETF above
    assert by["DE000A1B2C34"].quantity == 10


@pytest.mark.parametrize("raw,clean", [
    ("AcmeHoldingsInc.(ISIN:", "Acme Holdings Inc."),
    ("Stocks currency WidgetGroupAG(ISIN:", "Widget Group AG"),
    ("iSharesCoreEURGovt BondUCITSETF(ISIN:", "iShares Core EUR Govt Bond UCITS ETF"),
    ("ExampleSoftwareCorp.ClassA", "Example Software Corp. Class A"),
    ("SampleFund NASDAQ-100EurHdg", "Sample Fund NASDAQ-100 Eur Hdg"),
    ("Demo Stock Yards Bancorp", "Demo Stock Yards Bancorp"),
    ("FooBar-ADR(ISIN: US1234567890)", "Foo Bar-ADR"),
])
def test_clean_description(raw, clean):
    assert saxo_pdf.clean_description(raw) == clean


def test_purchase_linked_to_security_by_name(st):
    buy = next(t for t in st.transactions if t.tx_type == "buy")
    assert buy.instrument_key == "DE0005933931"            # trade cell 'iShares' -> iShares Core DAX holding


def test_zero_cost_purchase_is_a_transfer_in():
    pages = fx.pages()
    # turn the ETF purchase into a zero-amount booking (how Saxo records a transfer-in)
    pages[4] = [w for w in pages[4] if abs(w.top - 130) > 1] + fx.tx_row(
        130, "01-Oct-2026", "5550001111", "ETF", "iShares", "EUR", "", "OPEN", "100", "150.000", "1.0000", "-",
        "0.00", "0", "0")
    pages[4] = [w for w in pages[4] if not (abs(w.top - 150) < 1)]       # drop the withdrawal row
    st = saxo_pdf.parse_pages(pages)
    xf = [t for t in st.transactions if t.tx_type == "transfer_in" and t.instrument_key == "DE0005933931"]
    assert len(xf) == 1 and xf[0].quantity == 100 and xf[0].external_id == "5550001111"


def test_option_trades_marked_not_unlinked(st):
    opt = [t for t in st.transactions if t.instrument_key == "Saxo:OPTION"]
    assert len(opt) == 1 and opt[0].tx_type == "sell"
    assert not any("couldn't be linked" in w for w in st.warnings)
