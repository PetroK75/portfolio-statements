"""Market data for the dashboard tabs: company fundamentals, earnings dates and analyst targets per
Yahoo ticker, a snapshot of major markets, and news headlines. Only tickers and market symbols are
sent to Yahoo / Google News, never holdings or amounts."""
from __future__ import annotations

import datetime as dt
import math
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Optional

import pandas as pd
import streamlit as st
import yfinance as yf


def _num(x) -> Optional[float]:
    try:
        f = float(x)
        return None if math.isnan(f) or math.isinf(f) else f
    except (TypeError, ValueError):
        return None


def _price_from_chart(t, info: Dict) -> Dict:
    """Fallback when Yahoo's quote API refuses us: the chart API still gives price, currency and type."""
    try:
        hist = t.history(period="5d", auto_adjust=False)
        meta = t.history_metadata or {}
    except Exception:  # noqa: BLE001
        return info
    closes = hist["Close"].dropna() if "Close" in hist else pd.Series(dtype=float)
    price = _num(meta.get("regularMarketPrice")) or (float(closes.iloc[-1]) if len(closes) else None)
    if price is None:
        return info
    qt = {"EQUITY": "EQUITY", "ETF": "ETF", "MUTUALFUND": "MUTUALFUND",
          "CRYPTOCURRENCY": "CRYPTOCURRENCY"}.get(meta.get("instrumentType"))
    return {**info, "regularMarketPrice": price, "currency": meta.get("currency"), "quoteType": qt,
            "longName": meta.get("longName"), "shortName": meta.get("shortName"),
            "fiftyTwoWeekHigh": meta.get("fiftyTwoWeekHigh"), "fiftyTwoWeekLow": meta.get("fiftyTwoWeekLow"),
            "_fallback": True}


def _fetch_one(symbol: str) -> Dict:
    t = yf.Ticker(symbol)
    out: Dict = {"symbol": symbol, "error": None}
    info = {}
    for _ in range(2):   # Yahoo throttles cloud servers; back off and retry once
        try:
            info = t.info or {}
            out["error"] = None
        except Exception as e:  # noqa: BLE001
            info, out["error"] = {}, str(e)[:200]
        if info.get("currentPrice") or info.get("regularMarketPrice") or info.get("navPrice"):
            break
        time.sleep(1.0)
    else:
        info = _price_from_chart(t, info)
    out["info"] = info
    earnings_date = eps_est = None
    if info.get("quoteType") == "EQUITY":
        try:
            cal = t.calendar or {}
            ed = cal.get("Earnings Date")
            earnings_date = ed[0] if isinstance(ed, list) and ed else (ed if isinstance(ed, (dt.date, dt.datetime)) else None)
            eps_est = cal.get("Earnings Average")
        except Exception:  # noqa: BLE001
            pass
        if isinstance(earnings_date, dt.datetime):
            earnings_date = earnings_date.date()
        if earnings_date is not None and earnings_date < dt.date.today():
            earnings_date, eps_est = None, None          # already reported
        if earnings_date is None and info.get("earningsTimestamp"):
            ts = dt.datetime.utcfromtimestamp(info["earningsTimestamp"]).date()
            if ts >= dt.date.today():
                earnings_date = ts
    out["earnings_date"], out["eps_estimate"] = earnings_date, _num(eps_est)
    return out


@st.cache_data(ttl=900, show_spinner=False)
def fundamentals(symbols: tuple) -> Dict[str, Dict]:
    """{ticker: {info, earnings_date, eps_estimate, error}} from Yahoo, cached 15 minutes."""
    if not symbols:
        return {}
    results = [_fetch_one(symbols[0])]   # first call alone lets yfinance get Yahoo's cookie
    with ThreadPoolExecutor(max_workers=6) as ex:
        results += list(ex.map(_fetch_one, symbols[1:]))
    out = {r["symbol"]: r for r in results}
    if sum(1 for r in results if (r.get("info") or {}).get("quoteType")) < len(symbols) / 2:
        fundamentals.clear()             # throttled: don't keep an empty answer for 15 minutes
    return out


def weighted(df: pd.DataFrame, col: str) -> Optional[float]:
    if col not in df:
        return None
    s = df[[col, "market_value"]].dropna()
    if s.empty or s["market_value"].sum() == 0:
        return None
    return float((s[col] * s["market_value"]).sum() / s["market_value"].sum())


def harmonic_pe(df: pd.DataFrame, col: str = "pe") -> Optional[float]:
    """Portfolio P/E = total value / total look-through earnings (positive P/E only)."""
    if col not in df:
        return None
    s = df[[col, "market_value"]].dropna()
    s = s[s[col] > 0]
    if s.empty:
        return None
    return float(s["market_value"].sum() / (s["market_value"] / s[col]).sum())


MARKET_TICKERS = {
    "S&P 500": "^GSPC", "Nasdaq": "^IXIC", "Euro Stoxx 50": "^STOXX50E", "DAX": "^GDAXI",
    "FTSE 100": "^FTSE", "Nikkei 225": "^N225", "VIX": "^VIX", "US 10Y yield": "^TNX",
    "EUR/USD": "EURUSD=X", "GBP/EUR": "GBPEUR=X", "Gold": "GC=F", "Brent": "BZ=F", "WTI crude": "CL=F",
    "Bitcoin": "BTC-USD",
}


@st.cache_data(ttl=900, show_spinner=False)
def fetch_market_snapshot() -> Dict[str, Dict]:
    """Level, day % and month-to-date % for major indices, rates, FX and commodities."""
    out: Dict[str, Dict] = {}
    first = dt.date.today().replace(day=1)
    try:
        hist = yf.download(list(MARKET_TICKERS.values()), start=first - dt.timedelta(days=20),
                           auto_adjust=False, progress=False, threads=True)["Close"]
    except Exception:  # noqa: BLE001
        return out
    for name, sym in MARKET_TICKERS.items():
        if sym not in hist:
            continue
        s = hist[sym].dropna()
        if len(s) < 2:
            continue
        last, prev = float(s.iloc[-1]), float(s.iloc[-2])
        before = s[s.index.date < first]
        m0 = float(before.iloc[-1]) if len(before) else None
        out[name] = {"last": last, "prev": prev, "m0": m0, "day": last / prev - 1,
                     "mtd": (last / m0 - 1) if m0 else None, "date": s.index[-1].date()}
    if not out:
        fetch_market_snapshot.clear()
    return out


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_headlines(query: str, n: int = 1) -> list:
    """Latest headlines for a topic from Google News RSS (past 2 days)."""
    url = ("https://news.google.com/rss/search?q=" + urllib.parse.quote(query + " when:2d")
           + "&hl=en-GB&gl=GB&ceid=GB:en")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        root = ET.fromstring(urllib.request.urlopen(req, timeout=15).read())
    except Exception:  # noqa: BLE001
        return []
    out = []
    for it in root.iter("item"):
        title, src = it.findtext("title") or "", it.findtext("source") or ""
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3]
        out.append({"title": title, "source": src, "link": it.findtext("link")})
        if len(out) >= n:
            break
    return out


# ---------- company data kept in the database (Yahoo rate-limits shared cloud servers) ----------
def _ok(r: Dict) -> bool:
    info = r.get("info") or {}
    return bool(info.get("quoteType")) and not info.get("_fallback")


def _to_json(r: Dict) -> str:
    import json
    return json.dumps({"info": r.get("info") or {}, "earnings_date": r.get("earnings_date"),
                       "eps_estimate": r.get("eps_estimate")}, default=str)


def _from_json(s: str) -> Dict:
    import json
    d = json.loads(s)
    ed = d.get("earnings_date")
    if ed:
        try:
            ed = dt.date.fromisoformat(str(ed)[:10])
        except ValueError:
            ed = None
    if ed is not None and ed < dt.date.today():
        ed = None                                     # already reported
    return {"info": d.get("info") or {}, "earnings_date": ed, "eps_estimate": _num(d.get("eps_estimate"))}


# The stored company data, kept in memory between page runs (it was read and parsed on every run).
# Writes by fundamentals_cached update this copy; it is re-read after MC_CACHE_SECONDS.
MC_CACHE_SECONDS = 600
_mc_mem: dict = {}
_mc_parsed: dict = {}
_mc_lock = __import__("threading").Lock()


def _mc_rows(engine) -> dict:
    key = engine.url.render_as_string(hide_password=True)
    with _mc_lock:
        m = _mc_mem.get(key)
        if m is None or time.monotonic() - m["at"] > MC_CACHE_SECONDS:
            m = {"at": time.monotonic(), "rows": {}}
            _mc_mem[key] = m
        return m["rows"]


def fundamentals_cached(engine, symbols: tuple, max_age_hours: float = 24, retry_hours: float = 2,
                        batch: int = 20, force: bool = False):
    """Company data per ticker: the stored copy, refreshed from Yahoo when older than a day.
    At most `batch` tickers are fetched per call, three at a time, and fetching stops as soon as
    Yahoo starts refusing. A failed ticker isn't tried again for `retry_hours`.
    Returns ({ticker: {info, earnings_date, eps_estimate}}, meta) with meta = oldest / newest
    fetch time (UTC), how many tickers have data, and how many are still to refresh."""
    from sqlalchemy import insert, select, update
    from core import db
    now = dt.datetime.utcnow()
    have = {}
    if symbols:
        mem = _mc_rows(engine)
        missing = [s for s in symbols if s not in mem]
        if missing:
            with engine.connect() as conn:
                found = {r["ticker"]: dict(r) for r in conn.execute(
                    select(db.market_cache).where(db.market_cache.c.ticker.in_(missing))).mappings()}
            with _mc_lock:
                for s in missing:
                    mem[s] = found.get(s)          # None: nothing stored for it yet
        have = {s: dict(mem[s]) for s in symbols if mem.get(s)}
    due = []
    for s in symbols:
        r = have.get(s)
        fresh = r and r["fetched_at"] and (now - r["fetched_at"]).total_seconds() < max_age_hours * 3600
        recently_tried = r and r["tried_at"] and (now - r["tried_at"]).total_seconds() < retry_hours * 3600
        if force or (not fresh and not recently_tried):
            due.append(s)
    fetched, refused = {}, 0
    for i in range(0, min(len(due), batch), 3):
        chunk = due[i:i + 3]
        with ThreadPoolExecutor(max_workers=3) as ex:
            res = list(ex.map(_fetch_one, chunk))
        for s, r in zip(chunk, res):
            fetched[s] = r
        if not any(_ok(r) for r in res):
            refused += 1
            break                                     # Yahoo is refusing: stop and try later
        time.sleep(0.5)
    if fetched:
        with engine.begin() as conn:
            for s, r in fetched.items():
                vals = {"tried_at": now}
                if _ok(r):
                    vals.update(data=_to_json(r), fetched_at=now)
                if s in have:
                    conn.execute(update(db.market_cache).where(db.market_cache.c.ticker == s).values(**vals))
                else:
                    conn.execute(insert(db.market_cache).values(ticker=s, **vals))
                    have[s] = {"ticker": s, "data": None, "fetched_at": None, "tried_at": None}
                have[s].update(vals)
        mem = _mc_rows(engine)
        with _mc_lock:
            for s in fetched:
                mem[s] = dict(have[s])
    out, times = {}, []
    for s in symbols:
        r = have.get(s)
        if r and r.get("data"):
            hit = _mc_parsed.get(s)
            if hit is None or hit[0] != r["fetched_at"]:
                hit = (r["fetched_at"], _from_json(r["data"]))
                _mc_parsed[s] = hit
            out[s] = hit[1]
            times.append(r["fetched_at"])
    meta = {"oldest": min(times) if times else None, "newest": max(times) if times else None,
            "with_data": len(out), "total": len(symbols), "refused": bool(refused),
            "still_due": max(0, len(due) - sum(1 for r in fetched.values() if _ok(r)))}
    return out, meta
