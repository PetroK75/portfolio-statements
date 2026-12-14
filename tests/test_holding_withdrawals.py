import datetime as dt

import pandas as pd
from sqlalchemy import create_engine, insert, select

from core import db


def _tx(conn, **kw):
    row = dict(account_id=1, currency="USD", amount=0.0)
    row.update(kw)
    row["fingerprint"] = row.pop("fp")
    conn.execute(insert(db.transactions).values(**row))


def test_a_stored_zero_withdrawal_of_coins_becomes_a_move_out_and_a_reimport_wins():
    eng = create_engine("sqlite://")
    db.init_schema(eng)
    with eng.begin() as conn:
        conn.execute(insert(db.accounts).values(id=1, bank="SQ", account_ref="Test old"))
        _tx(conn, fp="b1", trade_date=dt.date(2022, 9, 13), tx_type="buy", instrument_key="EX0X00XBT000",
            symbol="BTC", quantity=0.4, amount=-8000.0, description="Buy 0.4 BTC")
        _tx(conn, fp="b2", trade_date=dt.date(2022, 11, 10), tx_type="buy", instrument_key="EX0X00XBT000",
            symbol="BTC", quantity=0.6, amount=-10000.0, description="Buy 0.6 BTC")
        _tx(conn, fp="w1", trade_date=dt.date(2023, 3, 9), tx_type="withdrawal", description="Withdrawal: BTC")
        _tx(conn, fp="w2", trade_date=dt.date(2023, 3, 9), tx_type="withdrawal", description="Withdrawal: XYZ")
    assert db.fix_holding_withdrawals(eng) == 1
    t = db.read_table(eng, db.transactions)
    out = t[t["tx_type"] == "transfer_out"]
    assert len(out) == 1 and out["quantity"].iloc[0] == -1.0 and out["instrument_key"].iloc[0] == "EX0X00XBT000"
    assert db.fix_holding_withdrawals(eng) == 0                       # idempotent
    with eng.begin() as conn:                                         # the statement re-imported since
        _tx(conn, fp="new", trade_date=dt.date(2023, 3, 9), tx_type="transfer_out",
            instrument_key="EX0X00XBT000", symbol="BTC", quantity=-1.0, description="Withdrawal: 1 BTC")
    assert db.fix_holding_withdrawals(eng) == 1
    t = db.read_table(eng, db.transactions)
    out = t[t["tx_type"] == "transfer_out"]
    assert list(out["fingerprint"]) == ["new"]


def test_saxo_report_options_and_holiday_expiry():
    from datetime import date
    from core import snapshots
    from core.automap import monthly_expiry, saxo_option_key
    assert monthly_expiry(date(2026, 6, 1)) == date(2026, 6, 18)          # Juneteenth Friday
    assert monthly_expiry(date(2025, 4, 1)) == date(2025, 4, 17)          # Good Friday
    assert saxo_option_key("Option Sep20266850P — S&P500Index") == "Saxo:OPT:SPX:2026-09-18:6850:P"
    text = ("Portfolio Report\nSaxoBank CH - 12345\nCurrency:EUR\nHoldings, EUR\nAsof\n30-Jun-2025\n"
            "S&P500IndexNov2025\n"
            "USD Short -1 0.84831 21-Nov-2025 4,900 Put 146.82000 32.70000 77.73% 10,117.25 34,820 -2,774 -0.15%\n"
            "4900P\nS&P500IndexJun20266300\n"
            "USD Long 2 0.84831 18-Jun-2026 6,300 Call 100.00000 120.50000 20.50% 1,000.00 5,000 20,444 1.00%\n")
    day, acct, rc, rows = snapshots.saxo_report_text(text)
    assert day == date(2025, 6, 30) and acct == "Saxo 12345" and rc == "EUR"
    assert [(r["instrument_key"], r["quantity"], r["price"]) for r in rows] == [
        ("Saxo:OPT:SPX:2025-11-21:4900:P", -1.0, 32.7), ("Saxo:OPT:SPX:2026-06-18:6300:C", 2.0, 120.5)]


def test_option_trades_legs_fifo_and_results():
    import datetime as dt
    import pandas as pd
    from core import option_trades
    K = "Saxo:OPT:SPX:2025-11-21:5550:P"
    C = "Saxo:OPT:SPX:2025-11-21:6000:C"
    tx = pd.DataFrame([
        dict(id=1, trade_date="2025-06-06", instrument_key=K, quantity=-1, price=124.11, amount=12410.5, currency="USD"),
        dict(id=2, trade_date="2025-06-06", instrument_key=C, quantity=-1, price=147.07, amount=14706.5, currency="USD"),
        dict(id=3, trade_date="2025-07-07", instrument_key=K, quantity=-1, price=78.23, amount=7820.5, currency="USD"),
        dict(id=4, trade_date="2025-11-21", instrument_key=K, quantity=2, price=0.0, amount=0.0, currency="USD"),
        dict(id=5, trade_date="2025-11-21", instrument_key=C, quantity=1, price=0.0, amount=-56085.0, currency="USD")])
    lg = option_trades.legs(tx, today=dt.date(2026, 1, 1))
    assert len(lg) == 3 and set(lg["how"]) == {"at expiry"}
    assert lg.loc[lg["contract"] == C, "result"].iloc[0] == 14706.5 - 56085.0
    tr = option_trades.trades(lg)
    assert list(tr["opened"]) == [dt.date(2025, 6, 6), dt.date(2025, 7, 7)]
    assert tr["result"].sum() == 12410.5 + 14706.5 + 7820.5 - 56085.0
