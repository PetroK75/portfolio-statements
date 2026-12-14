"""Marks on illiquid holdings: a value set as a multiple of cost (e.g. 2 = worth twice its cost,
0 = written off). The cost comes from the statements and manual entries, so the value follows
when more is paid in. Commitment funds are marked on the Private funds page instead."""
from __future__ import annotations

from typing import Optional

import pandas as pd
from sqlalchemy import select, update

from core import db
from core.funds import FUND_WORDS


def table(engine, with_funds: bool = False) -> pd.DataFrame:
    """Active illiquid holdings that can take a mark here (not commitment funds, unless with_funds:
    those are marked on the Private funds page, but can still take past values)."""
    m = db.read_table(engine, db.manual_items)
    if m.empty:
        return m
    m = m[(m["kind"] == "illiquid") & m["active"].astype(bool)]
    return m.copy() if with_funds else m[~m["label"].astype(str).str.contains(FUND_WORDS)].copy()


def value(cost: Optional[float], mark: Optional[float], current: float) -> float:
    if mark is None or pd.isna(mark) or cost is None or pd.isna(cost):
        return current
    return round(float(cost) * float(mark), 2)


def save(engine, item_id: int, mark: Optional[float], valued_on=None) -> None:
    mark = None if mark is None or pd.isna(mark) else float(mark)
    with engine.begin() as conn:
        r = conn.execute(select(db.manual_items).where(db.manual_items.c.id == item_id)).mappings().first()
        if r is None:
            return
        vals = {"mark": mark}
        if mark is not None and r["cost_basis"] is not None:
            vals["value"] = value(r["cost_basis"], mark, r["value"])
        if valued_on is not None and not pd.isna(valued_on):
            vals["valued_on"] = valued_on
        conn.execute(update(db.manual_items).where(db.manual_items.c.id == item_id).values(**vals))


def apply(engine) -> int:
    """Keep marked holdings at cost x mark when the cost changes (e.g. a new payment)."""
    n = 0
    with engine.begin() as conn:
        rows = conn.execute(select(db.manual_items).where(db.manual_items.c.mark.isnot(None))).mappings().all()
        for r in rows:
            if r["cost_basis"] is None or not r["active"]:
                continue
            v = value(r["cost_basis"], r["mark"], r["value"])
            if abs((r["value"] or 0) - v) > 0.005:
                conn.execute(update(db.manual_items).where(db.manual_items.c.id == r["id"]).values(value=v))
                n += 1
    return n


def set_value(engine, item_id: int, new_value: float, valued_on=None) -> None:
    """A valuation entered directly (e.g. a house or a painting): clears any mark, so it stays as typed."""
    vals = {"value": float(new_value), "mark": None}
    if valued_on is not None and not pd.isna(valued_on):
        vals["valued_on"] = valued_on
    with engine.begin() as conn:
        conn.execute(update(db.manual_items).where(db.manual_items.c.id == item_id).values(**vals))


CURRENCIES = ["EUR", "GBP", "USD", "CHF", "CAD", "JPY", "AUD", "SEK", "NOK", "DKK", "HKD", "SGD"]


def set_currency(engine, item_id: int, ccy: str) -> None:
    """The holding's own currency. The amounts stay as they are (they are taken to be in the new
    currency), so use this to correct a wrong currency, not to convert."""
    with engine.begin() as conn:
        conn.execute(update(db.manual_items).where(db.manual_items.c.id == item_id).values(currency=ccy.upper()))


def parse_history(text: str):
    """Pasted valuation rows: 'date, value' (and optional notes) per line, separated by tab or
    semicolon (or a comma when there is neither). Dates as 2026-03-31 or 31/03/2026; values may
    have thousands separators. Returns (rows, lines that couldn't be read)."""
    import re
    from core.own_marks import _day
    rows, bad = [], []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        parts = [p.strip() for p in re.split(r"[;\t]" if re.search(r"[;\t]", line) else r",(?!\d{3}\b)", line)]
        d = _day(parts[0]) if parts else None
        try:
            v = float(parts[1].replace(",", "").replace("'", "").replace(" ", "")) if len(parts) > 1 else None
        except ValueError:
            v = None
        if d is None or v is None:
            bad.append(line)
            continue
        rows.append({"valued_on": d, "value": v, "notes": parts[2] if len(parts) > 2 and parts[2] else None})
    return rows, bad
