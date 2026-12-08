"""Manual entries for illiquid holdings: reading an entries CSV and adding only new rows.
Used by the Other holdings page and the Import page (which recognises these files)."""
from __future__ import annotations

import io

import pandas as pd

from core import db
from core.payments import FLOW_KINDS, sync_private_funds

COLUMNS = {"date", "holding", "type", "currency", "amount"}


def is_entries_file(raw: bytes) -> bool:
    first = raw[:600].decode("utf-8-sig", errors="replace").splitlines()[:1]
    cols = {c.strip().lower() for c in (first[0].split(",") if first else [])}
    return COLUMNS <= cols


def read(raw: bytes) -> pd.DataFrame:
    u = pd.read_csv(io.BytesIO(raw))
    u.columns = [c.strip().lower() for c in u.columns]
    return pd.DataFrame({"flow_date": pd.to_datetime(u["date"]).dt.date, "holding": u["holding"],
                         "holder": u.get("account"), "kind": u["type"].astype(str).str.lower().str.strip(),
                         "currency": u["currency"].astype(str).str.upper(), "amount": pd.to_numeric(u["amount"]).abs(),
                         "quantity": pd.to_numeric(u.get("quantity"), errors="coerce"), "notes": u.get("notes"),
                         "tax_scheme": u.get("tax")})


def _key(d: pd.DataFrame) -> pd.Series:
    return (pd.to_datetime(d["flow_date"]).dt.date.astype(str) + "|"
            + d["holding"].astype(str).str.upper().str.split().str.join(" ") + "|" + d["kind"].astype(str).str.lower()
            + "|" + d["currency"].astype(str).str.upper() + "|" + pd.to_numeric(d["amount"]).map(lambda x: f"{x:.2f}"))


def plan(engine, new: pd.DataFrame):
    """(rows not yet saved, rows with an unknown type)."""
    bad = new[~new["kind"].isin(FLOW_KINDS)]
    have = db.read_table(engine, db.manual_flows)
    known = set(_key(have)) if not have.empty else set()
    ok = new[new["kind"].isin(FLOW_KINDS)]
    return ok[~_key(ok).isin(known)], bad


def add(engine, rows: pd.DataFrame) -> int:
    if rows.empty:
        return 0
    have = db.read_table(engine, db.manual_flows)
    db.replace_rows(engine, db.manual_flows, pd.concat([have, rows], ignore_index=True) if not have.empty else rows)
    sync_private_funds(engine)
    return len(rows)
