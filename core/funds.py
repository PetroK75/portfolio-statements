"""Private funds with commitments (e.g. feeder funds): what you've paid in according to the
statements, what you still owe against the commitment, and a mark you enter as a multiple of
the commitment. Net value = commitment x mark - still to pay; it is what counts in net worth."""
from __future__ import annotations

import re
from typing import Callable, Dict, Optional

import pandas as pd
from sqlalchemy import delete, insert, select, update

from core import db
from core.payments import fund_key

FUND_WORDS = re.compile(r"\b(feeder|scsp)\b", re.I)


def is_commitment_fund(label: str, settings: Optional[dict] = None) -> bool:
    return bool(FUND_WORDS.search(str(label))) or bool(settings and settings.get("commitment"))


def settings(engine) -> Dict[str, dict]:
    t = db.read_table(engine, db.fund_settings)
    return {r["fund_key"]: r for r in t.to_dict("records")} if not t.empty else {}


def gain_keys(engine) -> set:
    t = db.read_table(engine, db.fund_gains)
    return {(r.fund_key, pd.Timestamp(r.flow_date).date(), round(float(r.amount), 2)) for r in t.itertuples()} \
        if not t.empty else set()


def save_settings(engine, key: str, **vals) -> None:
    with engine.begin() as conn:
        w = db.fund_settings.c.fund_key == key
        if conn.execute(select(db.fund_settings.c.fund_key).where(w)).first():
            conn.execute(update(db.fund_settings).where(w).values(**vals))
        else:
            conn.execute(insert(db.fund_settings).values(fund_key=key, **vals))


def set_gain(engine, key: str, flow_date, amount: float, is_gain: bool) -> None:
    t = db.fund_gains
    with engine.begin() as conn:
        w = (t.c.fund_key == key) & (t.c.flow_date == flow_date) & (t.c.amount == round(float(amount), 2))
        conn.execute(delete(t).where(w))
        if is_gain:
            conn.execute(insert(t).values(fund_key=key, flow_date=flow_date, amount=round(float(amount), 2)))


def figures(x: pd.DataFrame, items: list, convert: Callable, sets: Dict[str, dict], gains: set):
    """(one row per commitment fund, its payments) in the fund's currency.
    x: illiquid-investment payments (money out negative); items: payments.illiquid_holdings output."""
    rows, pays = [], []
    for it in items:
        k, ccy = it["key"], it["currency"]
        s = sets.get(k, {})
        if not is_commitment_fund(it["label"], s):
            continue
        g = x[x["label"].map(fund_key) == k].sort_values("trade_date")
        calls = capital_back = gain_dist = 0.0
        missing = 0
        for r in g.itertuples():
            d = pd.Timestamp(r.trade_date).date()
            v = convert(float(r.amount), r.currency, ccy, d)
            gain = r.amount > 0 and (k, d, round(float(r.amount), 2)) in gains
            pays.append({"fund_key": k, "date": d, "currency": r.currency, "amount": float(r.amount),
                         "amount_fund_ccy": v, "kind": "call" if r.amount < 0 else ("gain" if gain else "capital back"),
                         "source": "manual entry" if getattr(r, "tx_type", "") == "manual" else "statement"})
            if v is None:
                missing += 1
                continue
            if r.amount < 0:
                calls -= v
            elif gain:
                gain_dist += v
            else:
                capital_back += v
        commitment = s.get("commitment")
        commitment = float(commitment) if commitment is not None and pd.notna(commitment) else None
        ovr = s.get("unfunded_override")
        ovr = float(ovr) if ovr is not None and pd.notna(ovr) else None
        computed = (commitment - calls) if commitment is not None else None
        outstanding = ovr if ovr is not None else computed
        mark = s.get("mark")
        mark = float(mark) if mark is not None and pd.notna(mark) else None
        cost = calls - capital_back
        value = commitment * mark if commitment is not None and mark is not None else None
        net = (value - (outstanding or 0.0)) if value is not None else cost
        rows.append({"fund_key": k, "label": it["label"], "fund": s.get("display_name") or it["label"],
                     "currency": ccy, "commitment": commitment, "paid_in": calls, "capital_back": capital_back,
                     "gains_received": gain_dist, "cost": cost, "outstanding": outstanding,
                     "outstanding_statements": computed,
                     "fees_or_gap": (computed - ovr) if computed is not None and ovr is not None else None,
                     "mark": mark, "mark_date": s.get("mark_date"), "value": value, "net_value": net,
                     "gain": net - cost + gain_dist, "marked": value is not None,
                     "not_converted": missing, "exited": it.get("exited", False)})
    return pd.DataFrame(rows), pd.DataFrame(pays)


def apply_marks(engine, x: pd.DataFrame, items: list, convert: Callable) -> int:
    """Value each marked fund on Other holdings at its net value (keeps the at-cost value otherwise)."""
    sets = settings(engine)
    if not any(s.get("mark") is not None and pd.notna(s.get("mark")) for s in sets.values()):
        return 0
    f, _ = figures(x, items, convert, sets, gain_keys(engine))
    if f.empty:
        return 0
    n = 0
    with engine.begin() as conn:
        rows = conn.execute(select(db.manual_items).where(db.manual_items.c.kind == "illiquid")).mappings().all()
        for r in f[f["marked"] & ~f["exited"]].itertuples():
            row = next((m for m in rows if fund_key(m["label"]) == r.fund_key and m["currency"] == r.currency), None)
            if row is None:
                continue
            val = round(float(r.net_value), 2)
            md = pd.Timestamp(r.mark_date).date() if r.mark_date is not None and pd.notna(r.mark_date) else row["valued_on"]
            if abs((row["value"] or 0) - val) > 0.005 or row["valued_on"] != md:
                conn.execute(update(db.manual_items).where(db.manual_items.c.id == row["id"])
                             .values(value=val, valued_on=md))
                n += 1
    return n
