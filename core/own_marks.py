"""Our own marks: a price per unit, per day, for holdings the market data has no history for
(options, UK gilts). Each time the Dashboard runs it saves that day's mark, so every month-end
gets one; past ones can be pasted in (e.g. from your own records) or, for options, worked out
with the option model at past closes of the underlying.

The history (month-end values, period returns) uses these marks for such holdings: the value on a
date is the last mark on or before it. Prices are per unit in the holding's quote currency — the
same as the Dashboard's marks (an option's price per share, a gilt's price per £1 nominal)."""
from __future__ import annotations

import datetime as dt
import re
from typing import Dict, Iterable, List, Optional, Tuple

import pandas as pd
from sqlalchemy import and_, delete, insert, select
from sqlalchemy.engine import Engine

from core import db

APP, MODEL, MANUAL, STATEMENT = "app mark", "model", "manual", "statement"


import threading as _threading
import time as _time

# The marks are kept in memory once read: the Dashboard reads them and saves the day's marks on every run,
# which over the network took a round trip or two each time. This copy is updated by every write below;
# it is re-read after CACHE_SECONDS (another process may have written) and per database.
CACHE_SECONDS = 600
_mem: Dict[str, dict] = {}
_lock = _threading.Lock()


def _key(engine: Engine) -> str:
    return engine.url.render_as_string(hide_password=True)


def _rows(engine: Engine) -> Dict[Tuple[str, dt.date], Tuple[float, str]]:
    """{(instrument_key, day): (price, source)}, from memory when fresh."""
    k = _key(engine)
    with _lock:
        m = _mem.get(k)
        if m and _time.monotonic() - m["at"] < CACHE_SECONDS:
            return m["rows"]
    with engine.connect() as conn:
        rows = {(i, pd.Timestamp(d).date()): (float(p), s) for i, d, p, s in conn.execute(
            select(db.own_marks.c.instrument_key, db.own_marks.c.day, db.own_marks.c.price,
                   db.own_marks.c.source)).all()}
    with _lock:
        _mem[k] = {"at": _time.monotonic(), "rows": rows, "series": None}
    return rows


def _forget(engine: Engine) -> None:
    with _lock:
        _mem.pop(_key(engine), None)


def series(engine: Engine) -> Dict[str, pd.Series]:
    """{instrument_key: prices indexed by day, oldest first}."""
    rows = _rows(engine)
    k = _key(engine)
    with _lock:
        m = _mem.get(k)
        if m and m.get("series") is not None and m["rows"] is rows:
            return dict(m["series"])
    out: Dict[str, list] = {}
    for (i, d), (p, _src) in sorted(rows.items(), key=lambda x: x[0][1]):
        out.setdefault(i, []).append((pd.Timestamp(d), p))
    built = {i: pd.Series([p for _, p in v], index=pd.DatetimeIndex([d for d, _ in v])) for i, v in out.items()}
    with _lock:
        m = _mem.get(k)
        if m and m["rows"] is rows:
            m["series"] = built
    return dict(built)


def table(engine: Engine) -> pd.DataFrame:
    with engine.connect() as conn:
        return pd.read_sql(select(db.own_marks), conn)


def save(engine: Engine, rows: Iterable[Tuple[str, dt.date, float, str]], keep_sources: tuple = ()) -> int:
    """Write (instrument_key, day, price, source) rows, replacing any mark on the same day — except
    one whose source is in keep_sources. Returns the number written."""
    have = _rows(engine)
    todo = []
    for k, d, p, src in rows:
        if p is None or p != p:
            continue
        d = pd.Timestamp(d).date()
        old = have.get((k, d))
        if old is not None and (old[1] in keep_sources or (abs(old[0] - float(p)) < 1e-9 and old[1] == src)):
            continue
        todo.append((k, d, float(p), src, old is not None))
    if not todo:
        return 0                                   # nothing new: no trip to the database
    try:
        with engine.begin() as conn:
            for k, d, p, src, existed in todo:
                if existed:
                    conn.execute(delete(db.own_marks).where(and_(db.own_marks.c.instrument_key == k,
                                                                 db.own_marks.c.day == d)))
                conn.execute(insert(db.own_marks).values(instrument_key=k, day=d, price=p, source=src))
    except Exception:
        _forget(engine)                            # the copy may be out of step: read again next time
        raise
    with _lock:
        m = _mem.get(_key(engine))
        if m:
            new_rows = dict(m["rows"])
            for k, d, p, src, _e in todo:
                new_rows[(k, d)] = (p, src)
            m["rows"], m["series"] = new_rows, None
    return len(todo)


def record(engine: Engine, prices: Dict[str, float], day: dt.date) -> int:
    """Today's marks (per unit) for the holdings in `prices`. A mark you entered by hand for the same
    day is kept."""
    return save(engine, ((k, day, p, APP) for k, p in prices.items()), keep_sources=(MANUAL,))


def delete_marks(engine: Engine, instrument_key: str, source: Optional[str] = None) -> None:
    with engine.begin() as conn:
        w = db.own_marks.c.instrument_key == instrument_key
        if source:
            w = and_(w, db.own_marks.c.source == source)
        conn.execute(delete(db.own_marks).where(w))
    _forget(engine)


def _day(s: str) -> Optional[dt.date]:
    s = s.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d.%m.%Y", "%d-%m-%Y", "%d/%m/%y"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def parse(text: str, known: Iterable[str]) -> Tuple[List[Tuple[str, dt.date, float]], List[str]]:
    """Lines of 'date, holding, price' (comma, semicolon or tab). The holding is its instrument key or
    an unambiguous part of it. Returns the rows and the lines that couldn't be read."""
    known = list(known)
    rows, bad = [], []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        parts = [p.strip() for p in re.split(r"[;\t]" if re.search(r"[;\t]", line) else ",", line)]
        parts = [p for p in parts if p]
        if len(parts) != 3:
            bad.append(line)
            continue
        d, name, px = _day(parts[0]), parts[1], parts[-1]
        try:
            price = float(px.replace("'", "").replace(" ", ""))
        except ValueError:
            price = None
        hits = [k for k in known if k == name] or [k for k in known if name.upper() in k.upper()]
        if d is None or price is None or len(hits) != 1:
            bad.append(line)
            continue
        rows.append((hits[0], d, price))
    return rows, bad


def model_marks(key: str, expiry: dt.date, strike: float, pc: str, days: Iterable[dt.date],
                spot: pd.Series, anchor: Tuple[float, dt.date], rate: float = 0.04,
                div_yield: float = 0.015) -> List[Tuple[dt.date, float]]:
    """An option's price at past days with the option model: the underlying's close that day, the
    time left to expiry, and the vol implied by the statement price on the statement date (anchor)."""
    from core.options import bs_price, implied_vol, years_to_expiry

    def close(d):
        s = spot[spot.index <= pd.Timestamp(d)].dropna()
        return float(s.iloc[-1]) if len(s) else None

    px0, d0 = anchor
    s0 = close(d0)
    t0 = years_to_expiry(expiry, dt.datetime.combine(d0, dt.time(21, 0), tzinfo=dt.timezone.utc))
    vol = implied_vol(px0, s0, strike, t0, rate, div_yield, pc) if s0 and t0 > 0 else None
    if not vol:
        return []
    out = []
    for d in days:
        s = close(d)
        t = years_to_expiry(expiry, dt.datetime.combine(d, dt.time(21, 0), tzinfo=dt.timezone.utc))
        if s and t > 0:
            out.append((d, bs_price(s, strike, t, rate, div_yield, vol, pc)))
    return out


def fill_takeover_units(tx: pd.DataFrame, marks: Dict[str, pd.Series]) -> pd.DataFrame:
    """A cash takeover paid for the whole holding often comes with no share count on the statement, so the
    history can't tell what was held before it. Where the holding has an own mark on or before the takeover
    day, the shares are the payment divided by that price (the takeover price per share)."""
    if tx is None or tx.empty or not marks:
        return tx
    q = pd.to_numeric(tx["quantity"], errors="coerce")
    is_tko = (tx["tx_type"].eq("sell") & q.isna() & tx["instrument_key"].isin(list(marks))
              & tx["description"].astype(str).str.lower().str.startswith("takeover"))
    if not is_tko.any():
        return tx
    tx = tx.copy()
    for i in tx.index[is_tko]:
        s = marks[tx.at[i, "instrument_key"]]
        s = s[s.index <= pd.Timestamp(tx.at[i, "trade_date"])]
        amt = pd.to_numeric(tx.at[i, "amount"], errors="coerce")
        if s.empty or not s.iloc[-1] or pd.isna(amt):
            continue
        tx.at[i, "quantity"] = -round(abs(float(amt)) / float(s.iloc[-1]), 4)
        tx.at[i, "price"] = float(s.iloc[-1])
    return tx
