"""Market data from Yahoo Finance. Only tickers, FX pairs, ISINs and option
contract codes are sent to Yahoo — never quantities, values or account details."""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from typing import Dict, Iterable, Optional, Tuple

import pandas as pd
import streamlit as st


def fx_ticker(ccy: str, rep: str) -> str:
    return f"{ccy}{rep}=X"


@st.cache_data(ttl=900, show_spinner="Fetching live prices…")
def closes(tickers: Tuple[str, ...], start: str) -> pd.DataFrame:
    """Daily closes from `start` (YYYY-MM-DD) to today; columns = tickers. Kept for 15 minutes;
    df.attrs['fetched_at'] says when (UTC)."""
    if not tickers:
        return pd.DataFrame()
    from datetime import datetime, timezone
    import yfinance as yf
    df = yf.download(list(tickers), start=start, interval="1d", auto_adjust=False, actions=True,
                     progress=False, group_by="column", threads=True)
    if df.empty:
        return pd.DataFrame()
    c = df["Close"]
    if isinstance(c, pd.Series):
        c = c.to_frame(tickers[0])
    c.index = pd.to_datetime(c.index).tz_localize(None).normalize()
    # closes are adjusted for splits; the splits themselves let stored history be adjusted too
    splits = {}
    if "Stock Splits" in df:
        sp = df["Stock Splits"]
        if isinstance(sp, pd.Series):
            sp = sp.to_frame(tickers[0])
        sp.index = c.index
        for t in sp.columns:
            x = sp[t].dropna()
            x = x[x > 0]
            if len(x):
                splits[t] = {d.date(): float(v) for d, v in x.items()}
    # Yahoo's daily history for some (mostly European) listings lags a day behind its
    # intraday data; top up with the latest intraday price where it is newer.
    try:
        intr = yf.download(list(tickers), period="5d", interval="60m", auto_adjust=False,
                           progress=False, group_by="column", threads=True)
        ic = intr["Close"] if not intr.empty else pd.DataFrame()
        if isinstance(ic, pd.Series):
            ic = ic.to_frame(tickers[0])
        c = merge_latest(c, ic, official=_official_price)
    except Exception:
        pass
    # no forward-fill: a missing day must stay visible so stale prices can be detected
    c = c.sort_index()
    c.attrs["splits"] = splits
    c.attrs["fetched_at"] = datetime.now(timezone.utc).isoformat()
    return c


@st.cache_data(ttl=900, show_spinner="Fetching live prices…")
def closes_stored(_engine, tickers: Tuple[str, ...], start: str, db_key: str = "") -> pd.DataFrame:
    """closes() for a long window: the history is kept in the database once final and only the last
    weeks are downloaded (see core/price_store.py). db_key tells databases apart in the cache."""
    from core.price_store import stored_closes
    return stored_closes(_engine, tickers, start, closes)


def _official_price(ticker: str, day: pd.Timestamp) -> Optional[float]:
    """Yahoo's regular-market price if it is for `day` (includes closing auctions)."""
    try:
        import yfinance as yf
        info = yf.Ticker(ticker).get_info()
        p, t = info.get("regularMarketPrice"), info.get("regularMarketTime")
        if p and t:
            tz = info.get("exchangeTimezoneName") or "UTC"
            if pd.Timestamp(t, unit="s", tz="UTC").tz_convert(tz).normalize().tz_localize(None) == day:
                return float(p)
    except Exception:
        return None
    return None


def merge_latest(daily: pd.DataFrame, intraday: pd.DataFrame, official=None) -> pd.DataFrame:
    """Add each ticker's latest price as a new day when Yahoo's intraday data has a newer
    trading day than its daily history. Uses the official market price for that day when
    available (`official(ticker, day)`), else the last intraday bar."""
    if intraday is None or intraday.empty:
        return daily
    out = daily.copy()
    for t in intraday.columns:
        s = intraday[t].dropna()
        if s.empty:
            continue
        ts = pd.Timestamp(s.index[-1])
        day = pd.Timestamp(ts.date())
        last_daily = out[t].dropna().index.max() if t in out.columns and out[t].notna().any() else None
        if last_daily is None or day > last_daily:
            px = official(t, day) if official else None
            out.loc[day, t] = px if px else float(s.iloc[-1])
    return out.sort_index()


@st.cache_data(ttl=7 * 86400, show_spinner=False)
def quote_currencies(tickers: Tuple[str, ...]) -> Dict[str, str]:
    import yfinance as yf
    from core.bg import pmap

    def one(t):
        try:
            return yf.Ticker(t).fast_info["currency"]
        except Exception:
            return None
    out = dict(zip(tickers, pmap(one, tickers)))
    if tickers and sum(v is None for v in out.values()) > len(tickers) / 2:
        quote_currencies.clear()           # throttled: don't keep a mostly empty answer for a week
    return out


def needed_fx(currencies: Iterable[str], rep: str) -> Tuple[str, ...]:
    return tuple(sorted({fx_ticker(c, rep) for c in currencies if c and c.upper() != rep}))


@st.cache_data(ttl=7 * 86400, show_spinner="Looking up company names…")
def names(tickers: Tuple[str, ...]) -> Dict[str, str]:
    """Company/fund name per Yahoo ticker. Only the ticker is sent."""
    import yfinance as yf
    out = {}
    for t in tickers:
        try:
            info = yf.Ticker(t).get_info()
            n = info.get("longName") or info.get("shortName")
            if n:
                out[t] = str(n).strip()
        except Exception:
            continue
    return out


# --------------------------------------------------------------------------- #
# Ticker discovery
# --------------------------------------------------------------------------- #
def _norm_ccy(c: Optional[str]) -> Optional[str]:
    if not c:
        return None
    return "GBP" if c in ("GBp", "GBX") else c.upper()


def check_ticker(ticker: str, currency: Optional[str] = None) -> bool:
    """True if Yahoo returns recent prices for `ticker` (in `currency`, if given)."""
    import yfinance as yf
    try:
        h = yf.Ticker(ticker).history(period="10d", auto_adjust=False)
        if h.empty or h["Close"].dropna().empty:
            return False
        if currency:
            qc = _norm_ccy(yf.Ticker(ticker).fast_info["currency"])
            return qc == _norm_ccy(currency)
        return True
    except Exception:
        return False


CCY_SUFFIXES = {"EUR": [".AS", ".DE", ".MI", ".PA", ".F"], "GBP": [".L"], "USD": ["", ".L"],
                "CHF": [".SW"], "CAD": [".TO"], "SEK": [".ST"], "DKK": [".CO"], "NOK": [".OL"]}


def search_isin(isin: str, currency: Optional[str] = None) -> Optional[str]:
    """Yahoo ticker for an ISIN. Yahoo's search often returns a single listing, so
    the same base symbol is also tried on exchanges trading in `currency`; if no
    listing in that currency has prices, the found listing is used (FX-converted)."""
    import yfinance as yf
    try:
        quotes = yf.Search(isin, max_results=10, news_count=0).quotes
    except Exception:
        return None
    cands = [q.get("symbol") for q in quotes
             if q.get("symbol") and q.get("quoteType") in ("EQUITY", "ETF", "MUTUALFUND")]
    for t in cands[:6]:
        if check_ticker(t, currency):
            return t
    for t in cands[:3]:                                    # same fund, other venue in our currency
        base = t.split(".")[0]
        for suf in CCY_SUFFIXES.get(_norm_ccy(currency) or "", []):
            if base + suf != t and check_ticker(base + suf, currency):
                return base + suf
    for t in cands[:3]:                                    # last resort: any currency, priced
        if check_ticker(t, None):
            return t
    return None


# --------------------------------------------------------------------------- #
# Options: OCC contract codes, marks from Yahoo's option chain
# --------------------------------------------------------------------------- #
OPTION_UNDERLYING = {"SPX": "^SPX", "SPXW": "^SPX", "XSP": "^XSP", "NDX": "^NDX", "NDXP": "^NDX",
                     "RUT": "^RUT", "RUTW": "^RUT", "VIX": "^VIX"}
OCC_RE = re.compile(r"^(?P<root>[A-Z]{1,6})(?P<ymd>\d{6})(?P<pc>[CP])(?P<strike>\d{8})$")


def occ_symbol(root: str, expiry: date, pc: str, strike: float) -> str:
    return f"{root}{expiry:%y%m%d}{pc}{int(round(strike * 1000)):08d}"


def is_option_symbol(ticker: Optional[str]) -> bool:
    return bool(ticker and OCC_RE.match(ticker))


def _chain(underlying: str, expiry: date):
    import yfinance as yf
    ch = yf.Ticker(underlying).option_chain(expiry.strftime("%Y-%m-%d"))
    return pd.concat([ch.calls.assign(type="C"), ch.puts.assign(type="P")], ignore_index=True)


def resolve_option(und: str, expiry: date, strike: float, pc: str) -> Optional[str]:
    """Find the contract code Yahoo uses (e.g. SPXW261218P05000000) for an option."""
    yu = OPTION_UNDERLYING.get(und, und)
    try:
        df = _chain(yu, expiry)
    except Exception:
        return None
    roots = [und] + [r for r in OPTION_UNDERLYING if r.startswith(und) and r != und]
    for root in roots:                       # e.g. SPX (AM-settled) before SPXW (PM)
        sym = occ_symbol(root, expiry, pc, strike)
        if (df["contractSymbol"] == sym).any():
            return sym
    return None


def yahoo_market():
    """Market-data accessors for the option pricer, memoised for one pricing run."""
    import yfinance as yf
    from core.options import Market
    memo = {}

    def spot(u):
        if ("spot", u) not in memo:
            try:
                h = yf.Ticker(u).history(period="7d", auto_adjust=False)["Close"].dropna()
                memo[("spot", u)] = (float(h.iloc[-1]), float(h.iloc[-2]) if len(h) > 1 else float(h.iloc[-1]))
            except Exception:
                memo[("spot", u)] = None
        return memo[("spot", u)]

    def chain(u, exp):
        if ("chain", u, exp) not in memo:
            try:
                memo[("chain", u, exp)] = _chain(u, exp).to_dict("records")
            except Exception:
                memo[("chain", u, exp)] = None
        return memo[("chain", u, exp)]

    def rate():
        s = spot("^IRX")
        return s[0] / 100 if s else None

    def vix():
        s = spot("^VIX")
        return s[0] / 100 if s else None

    def close_on(u, day):
        if ("hist", u) not in memo:
            try:
                h = yf.Ticker(u).history(period="3mo", auto_adjust=False)["Close"].dropna()
                h.index = pd.to_datetime(h.index).tz_localize(None).normalize()
                memo[("hist", u)] = h
            except Exception:
                memo[("hist", u)] = None
        h = memo[("hist", u)]
        if h is None:
            return None
        h = h[h.index <= pd.Timestamp(day)]
        return float(h.iloc[-1]) if len(h) else None

    return Market(spot=spot, chain=chain, rate=rate, vix=vix, close_on=close_on)


@st.cache_data(ttl=900, show_spinner="Pricing options…")
def option_marks(specs: Tuple[tuple, ...]) -> Dict[str, dict]:
    """specs: (instrument_key, underlying, expiry ISO, strike, 'C'|'P', contract code or None
    [, statement price per unit, statement date ISO]).
    Returns {instrument_key: mark} — Yahoo mid when quoted, else Black-Scholes."""
    from core.options import mark
    mkt = yahoo_market()
    out = {}
    for spec in specs:
        key, und, exp, strike, pc, contract = spec[:6]
        anchor = (spec[6], spec[7]) if len(spec) >= 8 and spec[6] else None
        m = mark(und, date.fromisoformat(exp), float(strike), pc, contract,
                 OPTION_UNDERLYING.get(und, "^" + und if und in ("SPX", "NDX", "RUT") else und), mkt,
                 anchor=anchor)
        if m:
            out[key] = m
    return out


@st.cache_data(ttl=6 * 3600, show_spinner="Fetching GBP exchange rates…")
def gbp_rates(currencies: Tuple[str, ...], start: str) -> Dict[str, pd.Series]:
    """Daily 'GBP per 1 unit' series per currency from Yahoo ({CCY}GBP=X)."""
    out = {}
    ccys = [c for c in currencies if c and c != "GBP"]
    if not ccys:
        return out
    c = closes(tuple(f"{x}GBP=X" for x in ccys), start)
    for x in ccys:
        col = f"{x}GBP=X"
        if col in c.columns:
            out[x] = c[col].dropna()
    return out


@st.cache_data(ttl=4 * 3600, show_spinner="Fetching UK gilt prices…")
def gilt_prices() -> dict:
    """HL's public UK gilt price table (see core/gilts.py), at most every 4 hours."""
    from core import gilts
    return gilts.fetch()
