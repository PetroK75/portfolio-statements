"""Add or update rows on Other holdings from a CSV: columns account, label, kind, currency, value and
optionally cost_basis, valued_on, notes, intercompany, owner. A row whose label matches an existing
row (any capitals or spacing) updates it; otherwise a row is added. 'owner' sets who owns that account."""
from __future__ import annotations

import io

import pandas as pd
from sqlalchemy import insert, select, update

from core import db
from core.payments import fund_key

REQUIRED = {"account", "label", "kind", "currency", "value"}


def is_items_file(raw: bytes) -> bool:
    first = raw[:600].decode("utf-8-sig", errors="replace").splitlines()[:1]
    cols = {c.strip().lower() for c in (first[0].split(",") if first else [])}
    return REQUIRED <= cols


def read(raw: bytes) -> pd.DataFrame:
    u = pd.read_csv(io.BytesIO(raw))
    u.columns = [c.strip().lower() for c in u.columns]
    out = pd.DataFrame({"holder": u["account"].astype(str).str.strip(), "label": u["label"].astype(str).str.strip(),
                        "kind": u["kind"].astype(str).str.strip().str.lower(),
                        "currency": u["currency"].astype(str).str.strip().str.upper(),
                        "value": pd.to_numeric(u["value"], errors="coerce")})
    for c in ("cost_basis", "valued_on", "notes", "intercompany", "owner"):
        out[c] = u[c] if c in u else None
    out["cost_basis"] = pd.to_numeric(out["cost_basis"], errors="coerce")
    out["valued_on"] = pd.to_datetime(out["valued_on"], errors="coerce").dt.date
    out["intercompany"] = out["intercompany"].map(lambda v: str(v).strip().lower() in ("1", "true", "yes", "y", "x"))
    return out


def plan(engine, new: pd.DataFrame) -> pd.DataFrame:
    """What applying the file would do: 'add' or 'update' (with the existing row's id) or 'invalid'."""
    have = db.read_table(engine, db.manual_items)
    by_key = {fund_key(r["label"]): r for r in have.to_dict("records")} if not have.empty else {}
    rows = []
    for r in new.to_dict("records"):
        ok = r["kind"] in ("cash", "illiquid") and pd.notna(r["value"]) and r["label"] and r["currency"]
        old = by_key.get(fund_key(r["label"]))
        rows.append({**r, "action": "invalid" if not ok else ("update" if old else "add"),
                     "id": old["id"] if old else None,
                     "was_account": old["holder"] if old else None, "was_value": old["value"] if old else None})
    return pd.DataFrame(rows)


def apply(engine, p: pd.DataFrame) -> int:
    n = 0
    with engine.begin() as conn:
        for r in p[p["action"].isin(["add", "update"])].to_dict("records"):
            vals = {"holder": r["holder"] or None, "label": r["label"], "kind": r["kind"], "currency": r["currency"],
                    "value": float(r["value"]), "intercompany": bool(r["intercompany"]), "active": True}
            for c in ("cost_basis", "valued_on", "notes"):
                v = r.get(c)
                if v is not None and not (isinstance(v, float) and pd.isna(v)) and not pd.isna(v):
                    vals[c] = v
            if r["action"] == "update":
                conn.execute(update(db.manual_items).where(db.manual_items.c.id == int(r["id"])).values(**vals))
            else:
                conn.execute(insert(db.manual_items).values(**vals))
            n += 1
    for acc, own in {r["holder"]: r["owner"] for r in p.to_dict("records")
                     if isinstance(r.get("owner"), str) and r["owner"].strip()}.items():
        db.set_other_account_owner(engine, acc, own)
    return n
