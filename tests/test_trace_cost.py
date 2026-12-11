import pandas as pd

from core.trace_cost import fill_missing_costs


def tx(rows):
    cols = ["trade_date", "account_id", "tx_type", "instrument_key", "quantity", "amount", "currency"]
    return pd.DataFrame(rows, columns=cols)


def pos(key, qty, ccy="EUR", cost=None):
    return pd.DataFrame([{"id": 1, "instrument_key": key, "quantity": qty, "currency": ccy, "cost_basis": cost}])


def test_move_between_own_accounts_keeps_cost():
    t = tx([("2022-01-03", 1, "buy", "XX1", 100, -1000.0, "EUR"),
            ("2023-03-14", 1, "transfer_out", "XX1", -100, 0.0, "EUR"),
            ("2023-03-14", 2, "transfer_in", "XX1", 100, 0.0, "EUR")])
    out = fill_missing_costs(pos("XX1", 100), t)
    assert out["cost_basis"].iloc[0] == 1000.0 and bool(out["cost_traced"].iloc[0])


def test_move_where_old_account_never_recorded_it_leaving():
    t = tx([("2022-01-03", 1, "buy", "C1", 1, -500.0, "USD"),
            ("2022-02-03", 2, "buy", "C1", 2, -800.0, "USD"),
            ("2023-03-09", 2, "transfer_in", "C1", 1, 0.0, "USD")])
    out = fill_missing_costs(pos("C1", 3, "USD"), t)
    assert round(out["cost_basis"].iloc[0], 6) == 1300.0


def test_rewards_come_at_no_cost():
    t = tx([("2022-01-03", 1, "buy", "S1", 90, -900.0, "USD"),
            ("2022-06-01", 1, "transfer_in", "S1", 10, 0.0, "USD")])
    out = fill_missing_costs(pos("S1", 100, "USD"), t)
    assert out["cost_basis"].iloc[0] == 900.0


def test_ticker_change_cancels_out():
    t = tx([("2022-01-03", 1, "buy", "M1", 300, -56000.0, "USD"),
            ("2022-06-11", 1, "corporate_action", "M1", 300, 0.0, "USD"),
            ("2022-06-11", 1, "corporate_action", "M1", -300, 0.0, "USD"),
            ("2022-10-14", 1, "buy", "M1", 100, -13000.0, "USD")])
    out = fill_missing_costs(pos("M1", 400, "USD"), t)
    assert out["cost_basis"].iloc[0] == 69000.0


def test_share_exchange_carries_cost_to_new_line():
    t = tx([("2022-01-03", 1, "buy", "OLD", 3000, -36000.0, "USD"),
            ("2023-06-28", 1, "corporate_action", "OLD", -3000, 0.0, "USD"),
            ("2023-06-28", 1, "corporate_action", "NEW", 3000, 0.0, "USD")])
    out = fill_missing_costs(pos("NEW", 3000, "USD"), t)
    assert out["cost_basis"].iloc[0] == 36000.0


def test_sells_keep_average_cost():
    t = tx([("2022-01-03", 1, "buy", "A1", 100, -1000.0, "EUR"),
            ("2022-02-03", 1, "buy", "A1", 100, -3000.0, "EUR"),
            ("2022-03-03", 1, "sell", "A1", -100, 2500.0, "EUR"),
            ("2023-01-01", 2, "transfer_in", "A1", 100, 0.0, "EUR"),
            ("2023-01-01", 1, "transfer_out", "A1", -100, 0.0, "EUR")])
    out = fill_missing_costs(pos("A1", 100), t)
    assert out["cost_basis"].iloc[0] == 2000.0


def test_buys_in_another_currency_are_converted():
    t = tx([("2022-01-03", 1, "buy", "B1", 1, -1000.0, "EUR"),
            ("2022-02-03", 1, "buy", "B1", 1, -1000.0, "USD")])
    fx = lambda a, f, to, d: a * 1.25 if (f, to) == ("EUR", "USD") else None
    out = fill_missing_costs(pos("B1", 2, "USD"), t, fx=fx)
    assert out["cost_basis"].iloc[0] == 2250.0


def test_never_bought_and_existing_costs_left_alone():
    t = tx([("2026-11-17", 1, "corporate_action", "R1", 2000, 0.0, "EUR"),
            ("2022-01-03", 1, "buy", "K1", 10, -100.0, "EUR")])
    p = pd.concat([pos("R1", 2000), pos("K1", 10, cost=999.0)], ignore_index=True)
    out = fill_missing_costs(p, t)
    assert pd.isna(out["cost_basis"].iloc[0]) and out["cost_basis"].iloc[1] == 999.0
