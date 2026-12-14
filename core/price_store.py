"""Daily closes kept in the database once they are final, so a long history is downloaded from Yahoo once.

Each load reads the stored history, downloads only the last few weeks (for today's prices and any days
not stored yet) and, for a symbol seen for the first time, its full history once. Only market data is
stored: symbols, dates and closing prices."""
from __future__ import annotations

import datetime as dt
from typing import Callable, Tuple

import pandas as pd
from sqlalchemy import and_, insert, select, update
from sqlalchemy.engine import Engine

FINAL_AFTER_DAYS = 4          # a close older than this is not revised any more: it is stored
RECENT_DAYS = 40              # always downloaded fresh: today's prices and the latest month


def _read(engine: Engine, symbols, start: dt.date):
    from core import db
    with engine.connect() as conn:
        rows = conn.execute(select(db.price_history.c.symbol, db.price_history.c.day, db.price_history.c.close)
                            .where(and_(db.price_history.c.symbol.in_(list(symbols)),
                                        db.price_history.c.day >= start))).all()
        checked = dict(conn.execute(select(db.price_history_from.c.symbol, db.price_history_from.c.checked_from)
                                    .where(db.price_history_from.c.symbol.in_(list(symbols)))).all())
    if rows:
        h = pd.DataFrame(rows, columns=["symbol", "day", "close"])
        h["day"] = pd.to_datetime(h["day"])
        wide = h.pivot_table(index="day", columns="symbol", values="close", aggfunc="last")
    else:
        wide = pd.DataFrame()
    return wide, {k: pd.Timestamp(v).date() for k, v in checked.items()}


def _near(x, target: float, tol: float = 0.3) -> bool:
    return x is not None and target > 0 and abs(x / target - 1) < tol


def _last_before(conn, sym: str, d: dt.date):
    from core import db
    r = conn.execute(select(db.price_history.c.day, db.price_history.c.close)
                     .where(and_(db.price_history.c.symbol == sym, db.price_history.c.day < d))
                     .order_by(db.price_history.c.day.desc()).limit(1)).first()
    return (pd.Timestamp(r.day).date(), float(r.close)) if r and r.close else (None, None)


def _first_from(conn, sym: str, d: dt.date):
    from core import db
    r = conn.execute(select(db.price_history.c.close)
                     .where(and_(db.price_history.c.symbol == sym, db.price_history.c.day >= d))
                     .order_by(db.price_history.c.day).limit(1)).first()
    return float(r.close) if r and r.close else None


def _stored_unadjusted(conn, sym: str, d: dt.date, r: float, fresh: pd.DataFrame = None) -> bool:
    """Whether the stored closes before a split are still in pre-split terms (so they need dividing).
    Checked against a freshly downloaded (adjusted) close for the same day, else against the first stored
    close from the split on: pre-split terms are about `r` times higher; adjusted ones about the same. When
    the stored history was saved after the split (already adjusted), dividing again would be wrong."""
    day, before = _last_before(conn, sym, d)
    if before is None:
        return False                                  # nothing stored before the split: nothing to adjust
    ref = None
    if fresh is not None and sym in getattr(fresh, "columns", []) and day is not None:
        v = fresh[sym].get(pd.Timestamp(day))
        ref = float(v) if v is not None and v == v and v else None
    if ref is None:
        ref = _first_from(conn, sym, d)
    if ref is None:
        return True                                   # no way to check: the usual case is pre-split terms
    return _near(before / ref, r)


def _apply_splits(engine: Engine, have: pd.DataFrame, found: dict, fresh: pd.DataFrame = None) -> pd.DataFrame:
    """Yahoo adjusts past closes when a share splits. For a split not seen before, the stored closes before
    it are divided by its ratio (in the database and in `have`) if they are still in pre-split terms, and
    the split is recorded."""
    from core import db
    if not found:
        return have
    with engine.connect() as conn:
        known = {(r.symbol, pd.Timestamp(r.day).date()) for r in conn.execute(
            select(db.price_splits.c.symbol, db.price_splits.c.day)
            .where(db.price_splits.c.symbol.in_(list(found)))).all()}
    new = [(sym, d, r) for sym, sp in found.items() for d, r in sp.items() if (sym, d) not in known and r > 0]
    if not new:
        return have
    have = have.copy() if have is not None else pd.DataFrame()
    with engine.begin() as conn:
        for sym, d, r in new:
            if r != 1.0 and _stored_unadjusted(conn, sym, d, r, fresh):
                conn.execute(update(db.price_history)
                             .where(and_(db.price_history.c.symbol == sym, db.price_history.c.day < d))
                             .values(close=db.price_history.c.close / r))
                if sym in have.columns:
                    before = have.index < pd.Timestamp(d)
                    have.loc[before, sym] = have.loc[before, sym] / r
            conn.execute(insert(db.price_splits).values(symbol=sym, day=d, ratio=r))
    return have


def _save(engine: Engine, frame: pd.DataFrame, have: pd.DataFrame, until: dt.date, checked_from: dict) -> None:
    """Store final closes not stored yet, and how far back each symbol has been fetched."""
    from core import db
    rows = []
    for sym in frame.columns:
        s = frame[sym].dropna()
        s = s[s.index.date <= until]
        if sym in have.columns:
            s = s[~s.index.isin(have[sym].dropna().index)]
        rows += [dict(symbol=sym, day=d.date(), close=float(v)) for d, v in s.items()]
    with engine.begin() as conn:
        for i in range(0, len(rows), 5000):
            conn.execute(insert(db.price_history), rows[i:i + 5000])
        known = dict(conn.execute(select(db.price_history_from.c.symbol, db.price_history_from.c.checked_from)
                                  .where(db.price_history_from.c.symbol.in_(list(checked_from)))).all())
        for sym, d in checked_from.items():
            if sym in known:
                if pd.Timestamp(known[sym]).date() > d:
                    conn.execute(update(db.price_history_from).where(db.price_history_from.c.symbol == sym)
                                 .values(checked_from=d))
            else:
                conn.execute(insert(db.price_history_from).values(symbol=sym, checked_from=d))


def stored_closes(engine: Engine, tickers: Tuple[str, ...], start: str,
                  download: Callable[[Tuple[str, ...], str], pd.DataFrame],
                  today: dt.date = None) -> pd.DataFrame:
    """Daily closes from start to today, like prices.closes, from the stored history plus a fresh
    download of the last RECENT_DAYS. download(tickers, start) → daily closes (prices.closes)."""
    if not tickers:
        return pd.DataFrame()
    today = today or dt.date.today()
    start_d = pd.Timestamp(start).date()
    recent_from = today - dt.timedelta(days=RECENT_DAYS)
    if start_d >= recent_from:                       # a short window: nothing to gain from the store
        return download(tickers, start)
    try:
        have, checked = _read(engine, tickers, start_d)
    except Exception as e:                           # no table yet, or the database is unreachable
        print(f"[prices] stored history unavailable: {e!r}")
        return download(tickers, start)
    # a symbol needs its older history once, unless it was fetched from this far back already
    need_old = tuple(sorted(t for t in tickers if checked.get(t) is None or checked[t] > start_d))
    # …and the days since its last stored close (the app may not have been opened for a while)
    last = [have[t].dropna().index.max().date() for t in tickers
            if t not in need_old and t in have.columns and have[t].notna().any()]
    if last:
        recent_from = max(start_d, min(recent_from, min(last) - dt.timedelta(days=7)))
    recent = download(tickers, recent_from.isoformat())
    old = download(need_old, start) if need_old else pd.DataFrame()
    found: dict = {}
    for part in (old, recent):
        for sym, sp in (getattr(part, "attrs", {}) or {}).get("splits", {}).items():
            found.setdefault(sym, {}).update(sp)
    try:
        fresh = pd.concat([x for x in (old, recent) if x is not None and not x.empty], axis=1) \
            if any(x is not None and not x.empty for x in (old, recent)) else None
        if fresh is not None:
            fresh = fresh.T.groupby(level=0).last().T
        have = _apply_splits(engine, have, found, fresh)
    except Exception as e:                           # stored history may then be off by a split: say so
        print(f"[prices] could not apply splits: {e!r}")
    parts = [x for x in (have, old) if x is not None and not x.empty]
    out = pd.concat(parts, axis=1) if parts else pd.DataFrame()
    if not out.empty:
        out = out.T.groupby(level=0).last().T             # one column per symbol: stored, then downloaded
    if recent is not None and not recent.empty:
        out = recent.combine_first(out) if not out.empty else recent
    out = out.sort_index()
    out = out[out.index >= pd.Timestamp(start_d)]
    try:
        until = today - dt.timedelta(days=FINAL_AFTER_DAYS)
        new = pd.concat([x for x in (old, recent) if x is not None and not x.empty], axis=1) \
            if (old is not None and not old.empty) or (recent is not None and not recent.empty) else pd.DataFrame()
        if not new.empty:
            new = new.T.groupby(level=0).last().T
            _save(engine, new, have, until, {t: start_d for t in need_old})
    except Exception as e:                           # storing is a saving, never a reason to fail
        print(f"[prices] could not store history: {e!r}")
    if recent is not None and hasattr(recent, "attrs"):
        out.attrs.update(recent.attrs)
    out.attrs["splits"] = found
    return out


def fix_double_split_adjustments(engine: Engine) -> int:
    """Repair stored closes that were divided by a split ratio although they were already adjusted (saved
    after the split): the history then drops by the ratio on the split day. Those closes before the split
    are multiplied back. Runs once: a corrected history no longer jumps. Returns symbols fixed."""
    from core import db
    fixed = 0
    with engine.begin() as conn:
        for sym, d, r in conn.execute(select(db.price_splits.c.symbol, db.price_splits.c.day,
                                             db.price_splits.c.ratio)).all():
            r = float(r or 0)
            if not (r >= 1.5 or 0 < r <= 1 / 1.5):
                continue                                   # small ratios (e.g. a 1% stock dividend) can't be told apart
            d = pd.Timestamp(d).date()
            _, before = _last_before(conn, sym, d)
            after = _first_from(conn, sym, d)
            if before and after and _near(after / before, r):
                conn.execute(update(db.price_history)
                             .where(and_(db.price_history.c.symbol == sym, db.price_history.c.day < d))
                             .values(close=db.price_history.c.close * r))
                fixed += 1
    return fixed
