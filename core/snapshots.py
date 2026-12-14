"""Month-end reports from the banks (e.g. Saxo's monthly Portfolio Report): what was held at each
month-end and at what price. Saved holdings are a record to check the history against; option prices
from them become own marks (source 'statement'), so past month-ends use the bank's own price rather than
the option model. Read with local code only; nothing is sent anywhere."""
from __future__ import annotations

import datetime as dt
import io
import re
from typing import List, Optional, Tuple

import pandas as pd
from sqlalchemy import and_, delete, insert, select

from core import db, own_marks
from core.automap import SAXO_UNDERLYING

_NUM = r"-?[\d,]+(?:\.\d+)?"
_OPT = re.compile(rf"^(?P<ccy>[A-Z]{{3}})\s+(?P<ls>Long|Short)\s+(?P<q>{_NUM})\s+(?P<fx>{_NUM})\s+"
                  rf"(?P<exp>\d{{2}}-[A-Za-z]{{3}}-\d{{4}})\s+(?P<k>{_NUM})\s+(?P<cp>Put|Call)\s+(?P<open>{_NUM})\s+"
                  rf"(?P<px>{_NUM})\s+(?P<chg>{_NUM})%\s+(?P<pl>{_NUM})\s+(?P<expo>{_NUM})\s+(?P<mv>{_NUM})\s+"
                  rf"(?P<w>{_NUM})%")
_NAME = re.compile(r"(.*?)(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\d{4}\d*$")


def _n(s: str) -> float:
    return float(s.replace(",", ""))


def _text(raw: bytes) -> str:
    import pdfplumber
    with pdfplumber.open(io.BytesIO(raw)) as p:
        return "\n".join((pg.extract_text() or "") for pg in p.pages)


def is_saxo_report(text: str) -> bool:
    return "Portfolio Report" in text and "SaxoBank" in text.replace(" ", "")


def saxo_report(raw: bytes) -> Tuple[Optional[dt.date], Optional[str], str, List[dict]]:
    """(month-end date, account, report currency, option holdings) from a Saxo monthly Portfolio Report.
    Each holding: instrument_key, description, quantity (contracts, short negative), price per share,
    currency, market_value (report currency)."""
    return saxo_report_text(_text(raw))


def saxo_report_text(text: str) -> Tuple[Optional[dt.date], Optional[str], str, List[dict]]:
    if not is_saxo_report(text):
        return None, None, "", []
    a = re.search(r"Asof\s*\n?\s*(\d{2}-[A-Za-z]{3}-\d{4})", text)
    day = dt.datetime.strptime(a.group(1), "%d-%b-%Y").date() if a else None
    acct = re.search(r"\bCH\s*-\s*(\d+)", text)
    rc = re.search(r"Currency:\s*([A-Z]{3})", text)
    lines, out = text.splitlines(), []
    for i, line in enumerate(lines):
        r = _OPT.match(line.strip())
        if not r:
            continue
        name = lines[i - 1].strip()
        m = _NAME.match(name)
        und = SAXO_UNDERLYING.get((m.group(1) if m else name).upper().replace(" ", ""))
        if not und:
            continue
        exp = dt.datetime.strptime(r["exp"], "%d-%b-%Y").date()
        k, cp = _n(r["k"]), r["cp"][0]
        out.append(dict(instrument_key=f"Saxo:OPT:{und}:{exp.isoformat()}:{k:g}:{cp}",
                        description=f"{und} {exp:%d %b %Y} {k:g} {r['cp']}", quantity=_n(r["q"]),
                        price=_n(r["px"]), currency=r["ccy"], market_value=_n(r["mv"])))
    return day, (f"Saxo {acct.group(1)}" if acct else "Saxo"), (rc.group(1) if rc else ""), out


def save(engine, account: str, day: dt.date, rows: List[dict], report_ccy: str, source: str) -> int:
    """Replace the account's holdings for that month-end with these, and save their prices as own marks
    (source 'statement') on the report date and on the calendar month-end after it, replacing the option
    model's marks in between. Returns the number of holdings saved."""
    t = db.snapshot_positions
    month_end = (pd.Timestamp(day) + pd.offsets.MonthEnd(0)).date()
    with engine.begin() as conn:
        conn.execute(delete(t).where(and_(t.c.account == account, t.c.day == day)))
        for r in rows:
            conn.execute(insert(t).values(account=account, day=day, report_currency=report_ccy, source=source,
                                          **{k: r[k] for k in ("instrument_key", "description", "quantity",
                                                               "price", "currency", "market_value")}))
        for r in rows:
            conn.execute(delete(db.own_marks).where(and_(
                db.own_marks.c.instrument_key == r["instrument_key"], db.own_marks.c.day > day,
                db.own_marks.c.day <= month_end, db.own_marks.c.source == own_marks.MODEL)))
    days = {day, month_end}
    own_marks.save(engine, [(r["instrument_key"], d, r["price"], own_marks.STATEMENT) for r in rows for d in days],
                   keep_sources=(own_marks.MANUAL,))
    return len(rows)


def table(engine) -> pd.DataFrame:
    return db.read_table(engine, db.snapshot_positions)


def _expiry(key: str) -> dt.date:
    try:
        return dt.date.fromisoformat(key.split(":")[3])
    except (IndexError, ValueError):
        return dt.date.max


def check_against_trades(snap: pd.DataFrame, tx: pd.DataFrame) -> pd.DataFrame:
    """Each month-end: the contracts the report shows versus what the trades say was held then (units
    bought less sold up to that day). Rows where they differ, for you to look at."""
    if snap.empty:
        return snap
    t = tx[tx["instrument_key"].astype(str).str.startswith("Saxo:OPT:")].copy() if not tx.empty else tx
    t["trade_date"] = pd.to_datetime(t["trade_date"]).dt.date
    out = []
    for day, g in snap.groupby("day"):
        held = (t[t["trade_date"] <= day].groupby("instrument_key")["quantity"].sum()
                if not t.empty else pd.Series(dtype=float))
        held = held[(held.abs() > 1e-9) & held.index.map(lambda k: _expiry(k) >= day)]   # expired: not held
        rep = g.set_index("instrument_key")["quantity"]
        for k in sorted(set(rep.index) | set(held.index)):
            a, b = float(rep.get(k, 0.0)), float(held.get(k, 0.0))
            if abs(a - b) > 1e-9:
                out.append(dict(day=day, contract=k, report=a, trades=b))
    return pd.DataFrame(out)
