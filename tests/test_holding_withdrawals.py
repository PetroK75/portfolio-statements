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
