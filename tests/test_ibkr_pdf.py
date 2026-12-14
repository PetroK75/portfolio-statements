"""IBKR Activity Statement (PDF) parser — made-up layouts."""
import pytest

from core.parsers import ibkr_pdf as ip
from core.parsers.ibkr_pdf import Word

LINES = """Activity Statement
April 6, 2024 - April 5, 2025
Account Information
Account U0000000
Base Currency GBP
Net Asset Value
Total Long Short Total Change
Cash 100.00 1,500.00 0.00 1,500.00 1,400.00
Stock 0.00 12,000.00 0.00 12,000.00 12,000.00
Interest Accruals 0.00 5.00 0.00 5.00 5.00
Total 100.00 13,505.00 0.00 13,505.00 13,405.00
Cash Report
Total Securities Futures
Base Currency Summary
Starting Cash 100.00 100.00 0.00
Deposits 20,000.00 20,000.00 0.00
Dividends 50.00 50.00 0.00
Cash Report
Trades (Purchase) -18,650.00 -18,650.00 0.00
Ending Cash 1,500.00 1,500.00 0.00
Open Positions
Symbol Quantity Mult Cost Price Cost Basis Close Price Value Unrealized P/L Unrealized P/L % Code
Stocks
GBP
ACME 1,000 1 9.32 9,320.00 10.00 10,000.00 680.00 7.30
WIDG 200 1 16.65 3,330.00 10.00 2,000.00 -1,330.00 -39.94
Total 12,650.00 12,000.00 -650.00
Trades
Symbol Date/Time Quantity T. Price C. Price Proceeds Comm/Fee Basis Realized P/L Realized P/L % MTM P/L Code
Stocks
GBP
2024-05-01,
ACME 1,000 9.30 9.30 -9,300.00 -20.00 9,320.00 0.00 0.00 0.00 O
10:00:00
Trades
2024-06-03,
WIDG 200 16.60 16.60 -3,320.00 -10.00 3,330.00 0.00 0.00 0.00 O
11:00:00
Total -12,620.00 -30.00 12,650.00 0.00 0.00
Dividends
Date Description Amount
GBP
ACME(GB0000000001) Cash Dividend GBP 0.05 per Share
2024-09-15 50.00
(Ordinary Dividend)
Total 50.00
Interest
GBP
2024-10-03 GBP Credit Interest for Sep-2024 0.00
Deposits & Withdrawals
Date Description Amount
GBP
2024-04-10 Electronic Fund Transfer 20,000.00
Total 20,000.00
Financial Instrument Information
Symbol Description Conid Security ID Listing Exch Multiplier Type Code
Stocks
ACME ACME PLC 12345678 GB0000000001 LSE 1 COMMON
WIDGET HOLDINGS
WIDG, WDG 23456789 GB0000000002 LSE 1 COMMON""".splitlines()


@pytest.fixture
def st():
    return ip.parse_lines(LINES)


def test_header(st):
    assert st.account_ref == "U0000000" and st.base_currency == "GBP"
    assert str(st.period_start) == "2024-04-06" and str(st.period_end) == "2025-04-05"


def test_positions_with_isin_including_wrapped_row(st):
    by = {p.symbol: p for p in st.positions}
    assert by["ACME"].instrument_key == "GB0000000001" and by["ACME"].quantity == 1000
    assert by["WIDG"].instrument_key == "GB0000000002"          # 'WIDG,' row, description on the line above
    assert by["WIDG"].cost_basis == 3330 and by["WIDG"].market_value == 2000


def test_trades_across_page_break(st):
    buys = [t for t in st.transactions if t.tx_type == "buy"]
    assert len(buys) == 2 and buys[1].instrument_key == "GB0000000002" and buys[1].amount == pytest.approx(-3330)


def test_dividend_and_deposit(st):
    div = next(t for t in st.transactions if t.tx_type == "dividend")
    assert div.amount == 50 and div.instrument_key == "GB0000000001"
    assert any(t.tx_type == "deposit" and t.amount == 20000 for t in st.transactions)


def test_checks(st):
    status = {c.name: c.status for c in st.checks}
    assert status["Holdings value (GBP)"] == "ok"
    assert status["Net asset value (GBP)"] == "ok"               # 12,000 + 1,500 + 5
    assert status["Deposits & withdrawals vs Cash Report (GBP)"] == "ok"
    assert status["Dividends vs Cash Report (GBP)"] == "ok"
    assert st.all_checks_ok


def test_two_column_page_is_split():
    def w(text, x, top):
        return Word(text, x, x + 5 * len(text), top)
    words = [w("Dividends", 30, 10), w("Interest", 400, 10),
             w("2024-09-15", 30, 30), w("50.00", 200, 30), w("2024-10-03", 400, 30), w("GBP", 470, 30),
             w("Credit", 500, 30), w("Interest", 540, 30), w("12.00", 600, 30)]
    lines = ip.stream([words])
    assert lines == ["Dividends", "2024-09-15 50.00", "Interest", "2024-10-03 GBP Credit Interest 12.00"]


def test_trade_ids_come_from_content_not_position(st):
    """A trade's id must not change when the statement covers a different period
    (other trades before it): it's built from date, symbol, quantity, price and amounts."""
    buys = [t for t in st.transactions if t.tx_type == "buy"]
    for t in buys:
        assert t.legacy_external_id and t.external_id != t.legacy_external_id
        assert t.external_id.startswith(f"{t.trade_date}:") and str(t.price) in t.external_id
    assert len({t.external_id for t in buys}) == len(buys)


FX_LINES = """Activity Statement
May 1, 2025 - May 31, 2025
Account Information
Account U0000000
Base Currency GBP
Trades
Symbol Date/Time Quantity T. Price Proceeds Comm in GBP MTM in GBP Code
Forex
GBP
2025-05-26,
EUR.GBP -1,000 0.85 850.00 -1.50 -2.00
06:59:48
Total EUR.GBP -1,000 850.00 -1.50 -2.00""".splitlines()


def test_a_currency_trade_without_a_c_price_column_moves_both_currencies_and_books_the_commission():
    fx = ip.parse_lines(FX_LINES)
    legs = sorted((t.tx_type, t.currency, t.amount) for t in fx.transactions)
    assert legs == [("fee", "GBP", -1.5), ("fx", "EUR", -1000.0), ("fx", "GBP", 850.0)]


def test_old_one_sided_currency_trades_are_repaired_once_and_match_a_reread():
    import datetime as dt
    from sqlalchemy import create_engine, insert
    from core import db
    eng = create_engine("sqlite://")
    db.init_schema(eng)
    with eng.begin() as conn:
        conn.execute(insert(db.accounts).values(id=1, bank="IBKR", account_ref="U0000000", base_currency="GBP"))
        conn.execute(insert(db.imports).values(id=1, account_id=1, period_end=dt.date(2025, 5, 31),
                                               file_sha256="x", parser="ibkr_activity_pdf"))
        # as the old reader saved it: the commission taken for the proceeds, the euro side missing
        conn.execute(insert(db.transactions).values(
            account_id=1, import_id=1, fingerprint="old", trade_date=dt.date(2025, 5, 26), tx_type="fx",
            description="FX EUR.GBP", currency="GBP", quantity=-1000.0, price=0.85, amount=-1.5, fees=-2.0))
    assert db.fix_ibkr_fx(eng) == 1
    assert db.fix_ibkr_fx(eng) == 0
    t = db.read_table(eng, db.transactions)
    assert sorted(zip(t["tx_type"], t["currency"], t["amount"])) == [
        ("fee", "GBP", -1.5), ("fx", "EUR", -1000.0), ("fx", "GBP", 850.0)]
    st = ip.parse_lines(FX_LINES)
    assert set(t["fingerprint"]) == {fp for _, fp in db.statement_fingerprints(st)}
