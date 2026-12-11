import datetime as dt

import pandas as pd
import pytest

from core.position_irr import holding_returns, xirr

TODAY = dt.date(2026, 1, 2)


def tx(rows):
    cols = ["trade_date", "account_id", "tx_type", "instrument_key", "quantity", "amount", "currency"]
    return pd.DataFrame(rows, columns=cols)


def hold(key, qty, value, ccy="EUR", base=None):
    return pd.DataFrame([{"instrument_key": key, "currency": ccy, "quantity": qty, "value_local": value,
                          "value_base": value if base is None else base}])


def run(t, h, **kw):
    return holding_returns(t, h, "EUR", today=TODAY, **kw).iloc[0]


def test_xirr_doubling_over_one_year():
    assert xirr([(dt.date(2025, 1, 1), -100), (dt.date(2026, 1, 1), 200)]) == pytest.approx(1.0, abs=0.005)


def test_xirr_needs_money_in_and_out():
    assert xirr([(dt.date(2025, 1, 1), -100)]) is None


def test_buy_and_hold_two_years():
    t = tx([("2024-01-02", 1, "buy", "A1", 10, -1000.0, "EUR")])
    r = run(t, hold("A1", 10, 1210.0))
    assert r["irr_local"] == pytest.approx(0.10, abs=0.002)
    assert r["total_return"] == pytest.approx(0.21)
    assert r["since"] == dt.date(2024, 1, 2)


def test_dividends_and_partial_sale_count():
    t = tx([("2024-01-02", 1, "buy", "A1", 10, -1000.0, "EUR"),
            ("2025-01-02", 1, "dividend", "A1", None, 50.0, "EUR"),
            ("2025-01-02", 1, "withholding_tax", "A1", None, -10.0, "EUR"),
            ("2025-01-02", 1, "sell", "A1", -5, 600.0, "EUR")])
    r = run(t, hold("A1", 5, 600.0))
    # -1000, +640 after one year, +600 after two
    expect = xirr([(dt.date(2024, 1, 2), -1000), (dt.date(2025, 1, 2), 640), (TODAY, 600)])
    assert r["irr_local"] == pytest.approx(expect)


def test_sold_out_then_bought_again_starts_over():
    t = tx([("2020-01-02", 1, "buy", "A1", 10, -1000.0, "EUR"),
            ("2021-01-02", 1, "sell", "A1", -10, 3000.0, "EUR"),
            ("2024-01-02", 1, "buy", "A1", 10, -1000.0, "EUR")])
    r = run(t, hold("A1", 10, 1210.0))
    assert r["since"] == dt.date(2024, 1, 2)
    assert r["irr_local"] == pytest.approx(0.10, abs=0.002)


def test_moved_between_own_accounts_and_ticker_exchange_follow_the_shares():
    t = tx([("2023-01-02", 1, "buy", "OLD", 10, -1000.0, "USD"),
            ("2023-06-01", 1, "transfer_out", "OLD", -10, 0.0, "USD"),
            ("2023-06-03", 2, "transfer_in", "OLD", 10, 0.0, "USD"),
            ("2024-03-01", 2, "corporate_action", "OLD", -10, 0.0, "USD"),
            ("2024-03-01", 2, "corporate_action", "NEW", 10, 0.0, "USD")])
    r = run(t, hold("NEW", 10, 2000.0, "USD", base=1800.0), fx=lambda a, f, to, on: a * 0.9)
    assert r["since"] == dt.date(2023, 1, 2)
    assert r["irr_local"] > 0.2
    assert r["irr_base"] == pytest.approx(r["irr_local"], abs=1e-6)   # constant made-up rate: same return


def test_under_a_year_shows_total_return_only():
    t = tx([("2025-07-01", 1, "buy", "A1", 10, -1000.0, "EUR")])
    r = run(t, hold("A1", 10, 1100.0))
    assert r["irr_local"] is None and r["total_return"] == pytest.approx(0.10)


def test_held_before_first_statement_is_flagged_then_filled_by_an_opening_lot():
    t = tx([("2024-01-02", 1, "buy", "A1", 5, -500.0, "EUR")])
    r = run(t, hold("A1", 10, 2000.0))
    assert r["irr_local"] is None and "opening lot" in r["irr_note"]
    lots = pd.DataFrame([{"instrument_key": "A1", "lot_date": "2022-01-02", "quantity": 5, "currency": "EUR",
                          "cost_ccy": 400.0, "gbp_cost": None}])
    r = run(t, hold("A1", 10, 2000.0), lots=lots)
    assert r["irr_local"] is not None and r["since"] == dt.date(2022, 1, 2)


def test_large_transfer_from_another_broker_is_flagged_small_rewards_are_free():
    t = tx([("2024-01-02", 1, "buy", "S1", 90, -900.0, "USD"),
            ("2024-06-01", 1, "transfer_in", "S1", 10, 0.0, "USD")])
    r = run(t, hold("S1", 100, 1500.0, "USD"), fx=lambda a, f, to, on: a)
    assert r["irr_local"] is not None and "no cost" in r["irr_note"]
    t = tx([("2024-01-02", 1, "buy", "S1", 10, -100.0, "USD"),
            ("2024-06-01", 1, "transfer_in", "S1", 90, 0.0, "USD")])
    r = run(t, hold("S1", 100, 1500.0, "USD"), fx=lambda a, f, to, on: a)
    assert r["irr_local"] is None and "another broker" in r["irr_note"]
