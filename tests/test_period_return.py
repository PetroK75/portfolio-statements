import datetime as dt

import pandas as pd
import pytest

from core.period_return import liquid_return, period_starts, with_illiquid

START, TODAY = dt.date(2025, 12, 31), dt.date(2026, 12, 31)
IDX = pd.to_datetime(["2025-12-31", "2026-07-02", "2026-12-31"])


def lines(*rows):
    cols = ["account", "instrument_key", "asset_class", "units", "quantity", "quote_ccy", "market_value"]
    return pd.DataFrame(rows, columns=cols)


def txs(*rows):
    cols = ["account_name", "instrument_key", "tx_type", "trade_date", "quantity", "amount", "currency"]
    return pd.DataFrame(rows, columns=cols)


PRICES = {"XX:AAA": pd.Series([10.0, 11.0, 12.0], index=IDX)}
ps = lambda k: (PRICES[k], "EUR") if k in PRICES else (None, None)  # noqa: E731
flat_fx = lambda c, d: 1.0  # noqa: E731


def test_period_starts():
    s = period_starts(dt.date(2026, 12, 13))
    assert s == {"ytd": dt.date(2025, 12, 31), "ltm": dt.date(2025, 12, 13)}
    assert period_starts(dt.date(2028, 2, 29))["ltm"] == dt.date(2027, 2, 28)


def test_held_all_year():
    r = liquid_return(lines(["A", "XX:AAA", "Stock", 100, 100, "EUR", 1200.0]), txs(), START, TODAY, ps, flat_fx)
    assert r.start_value == pytest.approx(1000)
    assert r.gain == pytest.approx(200)
    assert r.pct == pytest.approx(0.2)


def test_purchase_in_the_year_is_not_a_gain():
    # 50 held at the start, 50 more bought mid-year at 11
    r = liquid_return(lines(["A", "XX:AAA", "Stock", 100, 100, "EUR", 1200.0]),
                      txs(["A", "XX:AAA", "buy", "2026-07-02", 50, -550.0, "EUR"]), START, TODAY, ps, flat_fx)
    assert r.start_value == pytest.approx(500)
    assert r.flows == pytest.approx(550)
    assert r.gain == pytest.approx(1200 - 500 - 550)
    assert r.pct == pytest.approx(150 / (500 + 550 * 182 / 365))


def test_sold_out_and_dividends_count():
    # 100 held at the start, all sold mid-year at 11, a dividend of 20 before that
    r = liquid_return(lines(), txs(["A", "XX:AAA", "dividend", "2026-03-01", None, 20.0, "EUR"],
                                   ["A", "XX:AAA", "sell", "2026-07-02", -100, 1100.0, "EUR"]),
                      START, TODAY, ps, flat_fx)
    # no lines today means no accounts in view: nothing counts
    assert r.start_value == 0
    r = liquid_return(lines(["A", None, "Cash", 1120.0, 1120.0, "EUR", 1120.0]),
                      txs(["A", "XX:AAA", "dividend", "2026-03-01", None, 20.0, "EUR"],
                          ["A", "XX:AAA", "sell", "2026-07-02", -100, 1100.0, "EUR"]),
                      START, TODAY, ps, flat_fx)
    # the cash counts at today's balance throughout, so the gain is the shares' 100 plus the dividend
    assert r.gain == pytest.approx(1100 - 1000 + 20)


def test_transfer_between_own_accounts_cancels():
    r = liquid_return(lines(["B", "XX:AAA", "Stock", 100, 100, "EUR", 1200.0]),
                      txs(["A", "XX:AAA", "transfer_out", "2026-07-02", -100, 0.0, "EUR"],
                          ["B", "XX:AAA", "transfer_in", "2026-07-02", 100, 0.0, "EUR"]),
                      START, TODAY, ps, flat_fx)
    # A isn't in today's lines, so only B's side is seen: the shares arrive as money put in at market value
    assert r.flows == pytest.approx(1100)
    r = liquid_return(lines(["A", None, "Cash", 0.0, 0.0, "EUR", 0.0], ["B", "XX:AAA", "Stock", 100, 100, "EUR", 1200.0]),
                      txs(["A", "XX:AAA", "transfer_out", "2026-07-02", -100, 0.0, "EUR"],
                          ["B", "XX:AAA", "transfer_in", "2026-07-02", 100, 0.0, "EUR"]),
                      START, TODAY, ps, flat_fx)
    assert r.flows == pytest.approx(0)
    assert r.gain == pytest.approx(200)
    assert r.pct == pytest.approx(0.2)


def test_currency_moves_count():
    fx = lambda c, d: 1.0 if pd.Timestamp(d) <= pd.Timestamp(START) else 1.1  # noqa: E731
    r = liquid_return(lines(["A", None, "Cash", 1000.0, 1000.0, "USD", 1100.0]), txs(), START, TODAY, ps, fx)
    assert r.gain == pytest.approx(100)
    n = with_illiquid(r, pd.DataFrame([{"currency": "USD", "net_local": 1000.0, "net": 1100.0}]), fx)
    assert n.gain == pytest.approx(200)
    assert n.pct == pytest.approx(0.1)


def test_no_price_history_keeps_todays_price_and_is_flagged():
    r = liquid_return(lines(["A", "XX:ZZZ", "Fund", 10, 10, "EUR", 500.0]), txs(), START, TODAY, ps, flat_fx,
                      history_from={"A": dt.date(2026, 3, 1)})
    assert r.gain == pytest.approx(0)
    assert r.no_history == ["XX:ZZZ"]
    assert r.short_history == ["A"]


def test_trades_after_the_statement_date_are_ignored():
    r = liquid_return(lines(["A", "XX:AAA", "Stock", 100, 100, "EUR", 1200.0]),
                      txs(["A", "XX:AAA", "buy", "2026-12-20", 50, -600.0, "EUR"]), START, TODAY, ps, flat_fx,
                      as_of={"A": dt.date(2026, 11, 30)})
    assert r.start_value == pytest.approx(1000)
    assert r.flows == 0
