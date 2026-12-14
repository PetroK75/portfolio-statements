import datetime as dt
import io

import openpyxl
from sqlalchemy import create_engine, insert

from core import db, ledger

HEAD = ["TR_ID", "Date 1", "Date 2", "Description", "Arising Date", "Arising Tax Year", "FX Tax Year", "D/C",
        "Attempted Bucket", "Desc 1", "Desc 2", "To / From", "Complete", "Include", "Comment", "Amount",
        "Balance", "CCY", "Bank", "Conto", "Open / Closed", "GBPRATE", "GBP_Amount"]


def _book(rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "PHL"
    ws.append(HEAD)
    for r in rows:
        ws.append([r.get(h) for h in HEAD])
    wb.create_sheet("Other")
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


ROWS = [
    {"TR_ID": 1, "Date 1": dt.datetime(2020, 1, 2), "Description": "Transfer to B", "Amount": -100.0,
     "CCY": "EUR", "Bank": "BankA", "Conto": "A EUR", "Attempted Bucket": "Wash", "To / From": "B EUR",
     "Include": "Y", "Open / Closed": "Closed"},
    {"TR_ID": 2, "Date 1": dt.datetime(2020, 1, 3), "Description": "Transfer from A", "Amount": 100.0,
     "CCY": "EUR", "Bank": "BankB", "Conto": "B EUR", "Attempted Bucket": "Wash", "Include": "N"},
    {"TR_ID": None, "Description": "total"},
]


def test_reads_every_row_and_reimport_keeps_ids():
    raw = _book(ROWS)
    assert ledger.is_ledger(raw, "tax.xlsx") and not ledger.is_ledger(raw, "tax.csv")
    df = ledger.read(raw)
    assert list(df["tr_id"]) == [1, 2] and list(df["include"]) == ["Y", "N"]
    eng = create_engine("sqlite://")
    db.init_schema(eng)
    assert ledger.save(eng, df, "tax.xlsx") == {"new": 2, "updated": 0, "removed": 0}
    ids = dict(zip(ledger.table(eng)["tr_id"], ledger.table(eng)["id"]))
    with eng.begin() as conn:
        conn.execute(insert(db.ledger_links).values(ledger_id=ids[1], other_ledger_id=ids[2], kind="transfer"))
    df.loc[df["tr_id"] == 2, "amount"] = 99.0
    assert ledger.save(eng, df[df["tr_id"] <= 2], "tax.xlsx") == {"new": 0, "updated": 2, "removed": 0}
    t = ledger.table(eng)
    assert dict(zip(t["tr_id"], t["id"])) == ids and t.loc[t["tr_id"] == 2, "amount"].iloc[0] == 99.0
    assert len(db.read_table(eng, db.ledger_links)) == 1
    s = ledger.summary(t)
    assert list(s["rows"]) == [1, 1]


def test_snapshot_table_roundtrip_and_price_merge():
    import pandas as pd
    from core import snapshots
    rep = {"day": dt.date(2025, 6, 30), "account": "Bank 1", "currency": "EUR", "total": 150.0,
           "rows": [dict(instrument_key="XX0000000001", description="Acme", kind="security", quantity=10.0,
                         price=10.0, currency="USD", value=100.0),
                    dict(instrument_key=None, description="Cash EUR", kind="cash", quantity=50.0, price=1.0,
                         currency="EUR", value=50.0)]}
    df = snapshots.parse_table(snapshots.to_table([rep]))
    assert len(df) == 3 and list(df["kind"]) == ["total", "security", "cash"]
    eng = create_engine("sqlite://")
    db.init_schema(eng)
    assert snapshots.save_table(eng, df, "t") == 3
    pts, ccy = snapshots.price_points(eng)
    assert list(pts) == ["XX0000000001"] and ccy["XX0000000001"] == "USD"
    mkt = pd.Series([9.0, 9.5, 9.8], index=pd.to_datetime(["2025-06-27", "2025-06-30", "2025-07-01"]))
    fx = lambda c, d: 1.0  # noqa: E731
    s, c = snapshots.merge_points(mkt, "USD", pts["XX0000000001"], "USD", fx)
    assert s.loc["2025-06-30"] == 10.0 and s.loc["2025-07-01"] == 9.8 and c == "USD"
    pence = pd.Series([1000.0], index=pd.to_datetime(["2025-06-30"]))      # 100x the market price: pence
    assert snapshots.merge_points(mkt, "USD", pence, "USD", fx)[0].loc["2025-06-30"] == 10.0
    odd = pd.Series([30.0], index=pd.to_datetime(["2025-06-30"]))          # 3x away: left out
    assert snapshots.merge_points(mkt, "USD", odd, "USD", fx)[0].loc["2025-06-30"] == 9.5


def test_snapshot_prices_in_pence_are_put_in_pounds():
    import pandas as pd
    from core import snapshots
    rep = {"day": dt.date(2025, 6, 30), "account": "Bank 1", "currency": "EUR", "total": 100.0,
           "rows": [dict(instrument_key="JE0000000001", description="Gl", kind="security", quantity=1000.0,
                         price=283.6, currency="GBP", value=3300.0)]}        # 1,000 x £2.836 ≈ €3,300
    eng = create_engine("sqlite://")
    db.init_schema(eng)
    snapshots.save_table(eng, snapshots.parse_table(snapshots.to_table([rep])), "t")
    pts, _ = snapshots.price_points(eng)
    assert abs(pts["JE0000000001"].iloc[0] - 2.836) < 1e-9


def test_snapshot_table_saves_rows_with_empty_cells_as_nan():
    import numpy as np
    import pandas as pd
    from core import snapshots
    df = pd.DataFrame([dict(account="B", day=dt.date(2025, 1, 31), kind="cash total", instrument_key=np.nan,
                            quantity=np.nan, price=np.nan, currency=np.nan, value=10.0, description=np.nan)])
    eng = create_engine("sqlite://")
    db.init_schema(eng)
    assert snapshots.save_table(eng, df, "t") == 1
    t = snapshots.table(eng)
    assert t["quantity"].isna().all() and t["market_value"].iloc[0] == 10.0


def test_euro_reports_give_the_price_per_unit_from_the_value_whatever_the_price_currency():
    import datetime as dt
    from core import snapshots
    rows = [("US0000000001", dt.date(2025, 11, 30), 116.89, None, 500.0, 50382.28, "SQ 0000001"),   # $ price, € value
            ("IE0000000001", dt.date(2025, 11, 30), 92.92, None, 1000.0, 92920.0, "Saxo 0000001"),
            ("IE0000000002", dt.date(2025, 11, 30), 9.146, "GBP", 25000.0, 228650.0, "IBKR U0000001")]
    pts, ccy = snapshots._points(rows)
    assert abs(pts["US0000000001"].iloc[0] - 100.76456) < 1e-4 and ccy["US0000000001"] == "EUR"
    assert pts["IE0000000001"].iloc[0] == 92.92 and ccy["IE0000000001"] == "EUR"
    assert pts["IE0000000002"].iloc[0] == 9.146 and ccy["IE0000000002"] == "GBP"     # other banks: as before


def test_prices_divided_twice_for_a_split_are_repaired_once_and_a_new_split_is_not_divided_twice():
    import datetime as dt
    import pandas as pd
    from sqlalchemy import insert, select
    from core import price_store
    eng = create_engine("sqlite://")
    db.init_schema(eng)
    with eng.begin() as conn:
        # saved after a 10:1 split (already adjusted, ~110), then divided by 10 again: ~11 before the split
        conn.execute(insert(db.price_history), [dict(symbol="XX", day=dt.date(2025, 11, 13), close=11.0),
                                                dict(symbol="XX", day=dt.date(2025, 11, 14), close=11.1),
                                                dict(symbol="XX", day=dt.date(2025, 11, 17), close=110.0)])
        conn.execute(insert(db.price_splits).values(symbol="XX", day=dt.date(2025, 11, 17), ratio=10.0))
    assert db.fix_split_prices(eng) == 1
    assert db.fix_split_prices(eng) == 0
    with eng.connect() as conn:
        assert [round(r.close, 1) for r in conn.execute(select(db.price_history.c.close)
                                                         .order_by(db.price_history.c.day))] == [110.0, 111.0, 110.0]
    # a split seen for the first time on history that is already adjusted: recorded, not divided
    with eng.begin() as conn:
        conn.execute(insert(db.price_history), [dict(symbol="YY", day=dt.date(2025, 6, 2), close=50.0),
                                                dict(symbol="YY", day=dt.date(2025, 6, 3), close=51.0)])
    fresh = pd.DataFrame({"YY": [50.0]}, index=pd.to_datetime(["2025-06-02"]))
    price_store._apply_splits(eng, pd.DataFrame(), {"YY": {dt.date(2025, 6, 3): 2.0}}, fresh)
    with eng.connect() as conn:
        assert conn.execute(select(db.price_history.c.close).where(db.price_history.c.symbol == "YY")
                            .order_by(db.price_history.c.day)).scalars().all() == [50.0, 51.0]
    # …and on history still in pre-split terms: divided
    with eng.begin() as conn:
        conn.execute(insert(db.price_history), [dict(symbol="ZZ", day=dt.date(2025, 6, 2), close=100.0)])
    fresh = pd.DataFrame({"ZZ": [50.0]}, index=pd.to_datetime(["2025-06-02"]))
    price_store._apply_splits(eng, pd.DataFrame(), {"ZZ": {dt.date(2025, 6, 3): 2.0}}, fresh)
    with eng.connect() as conn:
        assert conn.execute(select(db.price_history.c.close).where(db.price_history.c.symbol == "ZZ")).scalar() == 50.0
