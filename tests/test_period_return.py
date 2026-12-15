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
    # cash at the start is today's less what came in since (0); the sale's cash cancels the shares' side,
    # so the gain is the shares' 100 plus the dividend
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


def test_lines_at_undoes_trades_and_cash():
    from core.period_return import lines_at
    now = lines(["A", "XX:AAA", "Stock", 100, 100, "EUR", 1200.0], ["A", None, "Cash", 450.0, 450.0, "EUR", 450.0])
    t = txs(["A", "XX:AAA", "buy", "2026-07-02", 50, -550.0, "EUR"])
    at = lines_at(now, t, START, TODAY, ps, flat_fx)
    cash = at[at["asset_class"] == "Cash"].iloc[0]
    stock = at[at["asset_class"] == "Stock"].iloc[0]
    assert cash["units"] == pytest.approx(1000)          # the 550 spent is back in cash
    assert stock["units"] == pytest.approx(50)
    assert stock["market_value"] == pytest.approx(500)   # 50 at the start price of 10


def test_monthly_history_chains_to_the_direct_return():
    from core.period_return import chained, monthly_history
    idx = pd.date_range("2025-12-01", "2026-12-31", freq="D")
    PRICES["XX:BBB"] = pd.Series([10 + i / 100 for i in range(len(idx))], index=idx)
    now = lines(["A", "XX:BBB", "Stock", 100, 100, "EUR", 100 * float(PRICES["XX:BBB"].iloc[-1])])
    h = monthly_history(now, txs(), pd.DataFrame(), TODAY, ps, flat_fx, months=12)
    assert list(h["date"])[:2] == [dt.date(2025, 11, 30), dt.date(2025, 12, 31)]
    assert len(h) == 14                                   # 13 month-ends and today
    direct = float(PRICES["XX:BBB"].iloc[-1]) / float(PRICES["XX:BBB"][PRICES["XX:BBB"].index <= "2025-12-31"].iloc[-1]) - 1
    assert chained(h["liquid_return"].iloc[2:]) == pytest.approx(direct)
    assert h["net_worth"].iloc[1] == pytest.approx(100 * float(PRICES["XX:BBB"][PRICES["XX:BBB"].index <= "2025-12-31"].iloc[-1]))
    del PRICES["XX:BBB"]


def test_a_split_is_not_a_trade_and_units_are_in_todays_terms():
    from core.period_return import lines_at
    # 50 held at the start (pre-split), a 2-for-1 split mid-year: 100 today. Yahoo prices are split-adjusted.
    now = lines(["A", "XX:AAA", "Stock", 100, 100, "EUR", 1200.0])
    t = txs(["A", "XX:AAA", "corporate_action", "2026-07-02", 50, 0.0, "EUR"])
    r = liquid_return(now, t, START, TODAY, ps, flat_fx)
    assert r.flows == 0
    assert r.start_value == pytest.approx(1000)         # 100 split-adjusted units at 10
    assert r.pct == pytest.approx(0.2)
    at = lines_at(now, t, START, TODAY, ps, flat_fx)
    assert at.iloc[0]["units"] == pytest.approx(100)


def test_a_purchase_before_a_split_counts_in_todays_terms():
    # 20 bought in the year before a 2-for-1 split: 40 of today's 100 came from it
    now = lines(["A", "XX:AAA", "Stock", 100, 100, "EUR", 1200.0])
    t = txs(["A", "XX:AAA", "buy", "2026-03-01", 20, -210.0, "EUR"],
            ["A", "XX:AAA", "corporate_action", "2026-07-02", 50, 0.0, "EUR"])
    r = liquid_return(now, t, START, TODAY, ps, flat_fx)
    assert r.start_value == pytest.approx(600)          # 60 of today's units at 10
    assert r.flows == pytest.approx(210)


def test_illiquid_history_and_payments():
    from core.period_return import PeriodReturn, illiquid_value
    hist = {1: [(dt.date(2025, 6, 30), 900.0), (dt.date(2026, 6, 30), 1300.0)]}
    flows = {1: [(dt.date(2025, 3, 1), -1000.0), (dt.date(2026, 3, 1), -200.0)]}
    assert illiquid_value(1, 1300.0, hist, flows, dt.date(2025, 1, 1)) == 0.0       # before the first payment
    assert illiquid_value(1, 1300.0, hist, flows, dt.date(2025, 4, 1)) == 1000.0    # paid in, not yet valued
    assert illiquid_value(1, 1300.0, hist, flows, dt.date(2025, 12, 31)) == 900.0
    ill = pd.DataFrame([{"item_id": 1, "currency": "EUR", "net_local": 1300.0, "net": 1300.0}])
    n = with_illiquid(PeriodReturn(start=START), ill, flat_fx, hist, flows, end=TODAY)
    assert n.start_value == 900 and n.end_value == 1300
    assert n.flows == 200                                  # the 200 paid in is not a gain
    assert n.gain == pytest.approx(200)
    assert n.pct == pytest.approx(200 / (900 + 200 * (TODAY - dt.date(2026, 3, 1)).days / 365))


def test_cash_starts_at_its_real_balance_and_income_is_gain():
    # a bank account: 100 at the start; a 500 loan received, a 250 dividend labelled 'income', 30 spent
    t = txs(["W", None, "deposit", "2026-05-21", None, 500.0, "EUR"],
            ["W", None, "deposit", "2026-06-05", None, 250.0, "EUR"],
            ["W", None, "expense", "2026-08-01", None, -30.0, "EUR"])
    t["category"] = ["other", "income", "spending"]
    r = liquid_return(lines(["W", None, "Cash", 820.0, 820.0, "EUR", 820.0]), t, START, TODAY, ps, flat_fx)
    assert r.start_value == pytest.approx(100)
    assert r.flows == pytest.approx(500 - 30)            # the loan in, the spending out
    assert r.gain == pytest.approx(250)                  # the dividend


def test_a_purchase_from_cash_is_not_money_put_in():
    now = lines(["A", "XX:AAA", "Stock", 100, 100, "EUR", 1200.0], ["A", None, "Cash", 450.0, 450.0, "EUR", 450.0])
    r = liquid_return(now, txs(["A", "XX:AAA", "buy", "2026-07-02", 50, -550.0, "EUR"]), START, TODAY, ps, flat_fx)
    assert r.start_value == pytest.approx(500 + 1000)    # 50 shares at 10 and the 1000 cash before the purchase
    assert r.flows == pytest.approx(0)
    assert r.gain == pytest.approx(1200 + 450 - 1500)


def test_staking_rewards_are_gain_but_a_large_crypto_deposit_is_money_in():
    def run(q, desc):
        t = txs(["A", "XX:AAA", "transfer_in", "2026-07-02", q, 0.0, "EUR"])
        t["description"] = desc
        return liquid_return(lines(["A", "XX:AAA", "Stock", 100 + q, 100 + q, "EUR", (100 + q) * 12.0]),
                             t, START, TODAY, ps, flat_fx)
    small = run(2, "Crypto Deposit: 2 AAA")          # 2 x 11 = 22: a reward, so it's gain
    assert small.flows == pytest.approx(0) and small.gain == pytest.approx(200 + 24)
    big = run(100, "Crypto Deposit: 100 AAA")        # 1,100: coins moved in, money put in at market value
    assert big.flows == pytest.approx(1100)
    other = run(2, "Securities transfer - In: 2 AAA")  # not a crypto deposit: money put in
    assert other.flows == pytest.approx(22)


def test_a_currency_emptied_by_the_last_statement_still_counts_in_the_past():
    import datetime as dt
    import pandas as pd
    from core.period_return import liquid_return, lines_at
    today = dt.date(2025, 6, 30)
    lines = pd.DataFrame([dict(account="A", instrument_key=None, asset_class="Cash", units=10.0, quantity=10.0,
                               quote_ccy="GBP", market_value=10.0)])
    tx = pd.DataFrame([
        dict(account_name="A", instrument_key=None, tx_type="deposit", trade_date=dt.date(2025, 1, 10),
             quantity=None, amount=1000.0, currency="EUR"),
        dict(account_name="A", instrument_key=None, tx_type="interest", trade_date=dt.date(2025, 3, 5),
             quantity=None, amount=20.0, currency="EUR"),
        dict(account_name="A", instrument_key=None, tx_type="withdrawal", trade_date=dt.date(2025, 5, 20),
             quantity=None, amount=-1020.0, currency="EUR")])
    fx = lambda c, d: 1.0  # noqa: E731
    ps = lambda k: (None, None)  # noqa: E731
    then = lines_at(lines, tx, dt.date(2025, 4, 30), today, ps, fx)
    assert then["market_value"].sum() == 1030.0           # the euros held then are there
    r = liquid_return(lines, tx, dt.date(2024, 12, 31), today, ps, fx)
    assert round(r.gain, 2) == 20.0                         # the interest is the gain; deposits are not


def test_spin_off_and_stock_dividend_shares_are_gain_and_counted_in_their_own_units():
    import datetime as dt
    import pandas as pd
    from core.period_return import liquid_return, lines_at
    today = dt.date(2025, 12, 31)
    lines = pd.DataFrame([dict(account="A", instrument_key="B1", asset_class="Equity", units=110.0, quantity=110.0,
                               quote_ccy="USD", market_value=1100.0)])
    tx = pd.DataFrame([
        dict(account_name="A", instrument_key="B1", tx_type="corporate_action", trade_date=dt.date(2025, 2, 1),
             quantity=100.0, amount=0.0, currency="USD", description="Spin off: 100 B1"),
        dict(account_name="A", instrument_key="B1", tx_type="corporate_action", trade_date=dt.date(2025, 6, 1),
             quantity=10.0, amount=0.0, currency="USD", description="Stock dividend: 10 B1")])
    ps = lambda k: (pd.Series([10.0], index=pd.to_datetime(["2024-12-31"])), "USD")  # noqa: E731
    fx = lambda c, d: 1.0  # noqa: E731
    mid = lines_at(lines, tx, dt.date(2025, 3, 31), today, ps, fx)
    assert mid["units"].sum() == 100.0                     # before the stock dividend: 100, not 110
    r = liquid_return(lines, tx, dt.date(2024, 12, 31), today, ps, fx)
    assert r.flows == 0.0 and r.gain == 1100.0             # nil cost: all of it is gain


def test_an_option_closed_at_expiry_for_nothing_is_a_loss_not_money_out():
    import datetime as dt
    import pandas as pd
    from core.period_return import liquid_return
    k = "Saxo:OPT:SPX:2025-11-21:6000:P"
    lines = pd.DataFrame([dict(account="A", instrument_key=None, asset_class="Cash", units=0.0, quantity=0.0,
                               quote_ccy="USD", market_value=0.0)])
    tx = pd.DataFrame([dict(account_name="A", instrument_key=k, tx_type="buy", trade_date=dt.date(2025, 11, 21),
                            quantity=1.0, amount=0.0, currency="USD", description="Option expired")])
    marks = pd.Series([5.0], index=pd.to_datetime(["2025-10-31"]))        # 5 per share, 100 shares a contract
    ps = lambda key: (marks, "USD") if key == k else (None, None)  # noqa: E731
    fx = lambda c, d: 1.0  # noqa: E731
    r = liquid_return(lines, tx, dt.date(2025, 10, 31), dt.date(2025, 11, 30), ps, fx)
    assert r.flows == 0.0 and r.gain == 500.0       # the short put (−€500) ended worthless: +500, no money out
