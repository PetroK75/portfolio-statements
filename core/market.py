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
