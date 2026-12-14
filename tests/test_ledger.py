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
