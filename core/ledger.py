"""The cash history of closed accounts (e.g. the transaction list of a tax workbook: one row per cash
movement, with your own classification). It is kept apart from the statements: it doesn't change net
worth or returns, it's there to trace money between your accounts and back to where it first came from.
Read with local code only; nothing is sent anywhere."""
from __future__ import annotations

import io
from typing import Optional

import pandas as pd
from sqlalchemy import delete, insert, select, update

from core import db

SHEET = "PHL"
# workbook column -> ledger column
COLS = {"TR_ID": "tr_id", "Date 1": "trade_date", "Date 2": "value_date", "Description": "description",
        "Amount": "amount", "Balance": "balance", "GBP_Amount": "gbp_amount", "Attempted Bucket": "bucket",
        "Desc 1": "desc1", "Desc 2": "desc2", "To / From": "to_from", "Include": "include",
        "Complete": "complete", "Comment": "comment", "Arising Tax Year": "tax_year", "CCY": "currency",
        "Bank": "bank", "Conto": "account", "Open / Closed": "status"}
NEEDED = {"TR_ID", "Date 1", "Amount", "CCY", "Bank", "Conto"}


def _header_and_rows(raw: bytes):
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
    if SHEET not in wb.sheetnames:
        return None, []
    rows = wb[SHEET].iter_rows(values_only=True)
    head = next(rows, None)
    return [str(c).strip() if c is not None else "" for c in (head or [])], rows


def is_ledger(raw: bytes, file_name: str = "") -> bool:
    if not file_name.lower().endswith((".xlsx", ".xlsm")):
        return False
    try:
        head, _ = _header_and_rows(raw)
    except Exception:  # noqa: BLE001 - not a workbook we can read
        return False
    return bool(head) and NEEDED <= set(head)


def _txt(v) -> Optional[str]:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    s = str(v).strip()
    return s or None


def read(raw: bytes) -> pd.DataFrame:
    """Every row of the transaction list, in ledger columns. Rows without an id, a date or an amount are
    left out (totals, blank lines)."""
    head, rows = _header_and_rows(raw)
    idx = {c: head.index(c) for c in COLS if c in head}
    out = []
    for r in rows:
        rec = {COLS[c]: (r[i] if i < len(r) else None) for c, i in idx.items()}
        try:
            rec["tr_id"] = int(rec.get("tr_id"))
            rec["amount"] = float(rec.get("amount"))
        except (TypeError, ValueError):
            continue
        d = pd.to_datetime(rec.get("trade_date"), errors="coerce")
        if pd.isna(d):
            continue
        rec["trade_date"] = d.date()
        vd = pd.to_datetime(rec.get("value_date"), errors="coerce")
        rec["value_date"] = None if pd.isna(vd) else vd.date()
        for k in ("balance", "gbp_amount"):
            try:
                rec[k] = float(rec[k]) if rec.get(k) not in (None, "") else None
            except (TypeError, ValueError):
                rec[k] = None
        for k in ("description", "bucket", "desc1", "desc2", "to_from", "include", "complete", "comment",
                  "tax_year", "currency", "bank", "account", "status"):
            rec[k] = _txt(rec.get(k))
        rec["currency"] = (rec["currency"] or "").upper()[:3] or None
        out.append(rec)
    return pd.DataFrame(out)


def save(engine, df: pd.DataFrame, source: str) -> dict:
    """Add new rows and update changed ones, matched on the workbook's row id; rows no longer in the file
    are removed. Ids stay the same, so links between rows survive a re-import."""
    t = db.ledger
    cols = [c.name for c in t.columns if c.name not in ("id",)]
    with engine.begin() as conn:
        have = {r.tr_id: r.id for r in conn.execute(select(t.c.tr_id, t.c.id))}
        new = upd = 0
        seen = set()
        for rec in df.to_dict("records"):
            rec = {k: (None if isinstance(v, float) and pd.isna(v) else v) for k, v in rec.items() if k in cols}
            rec["source"] = source
            seen.add(rec["tr_id"])
            if rec["tr_id"] in have:
                conn.execute(update(t).where(t.c.id == have[rec["tr_id"]]).values(**rec))
                upd += 1
            else:
                conn.execute(insert(t).values(**rec))
                new += 1
        gone = [i for tr, i in have.items() if tr not in seen]
        if gone:
            conn.execute(delete(t).where(t.c.id.in_(gone)))
    return {"new": new, "updated": upd, "removed": len(gone)}


def table(engine) -> pd.DataFrame:
    return db.read_table(engine, db.ledger)


def summary(df: pd.DataFrame) -> pd.DataFrame:
    """One row per bank, account and currency: rows, first and last date, money in and out."""
    if df.empty:
        return df
    g = df.assign(inflow=df["amount"].clip(lower=0), outflow=df["amount"].clip(upper=0))
    return (g.groupby(["bank", "account", "currency"], dropna=False)
            .agg(rows=("tr_id", "size"), first=("trade_date", "min"), last=("trade_date", "max"),
                 money_in=("inflow", "sum"), money_out=("outflow", "sum"))
            .reset_index().sort_values(["bank", "first"]))


def pending_repairs(engine) -> pd.DataFrame:
    """Holding withdrawals still stored as a cash movement of 0 (what db.fix_holding_withdrawals mends)."""
    t = db.transactions
    with engine.connect() as conn:
        return pd.read_sql(select(t.c.id, t.c.account_id, t.c.trade_date, t.c.description)
                           .where(t.c.tx_type == "withdrawal", t.c.amount == 0, t.c.instrument_key.is_(None),
                                  t.c.description.like("Withdrawal: %")), conn)
