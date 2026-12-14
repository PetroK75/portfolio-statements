"""Find a Yahoo ticker for every held instrument, so every holding is priced live.

Order per instrument:
  options  -> parse underlying/expiry/strike/put-call, find the contract in
              Yahoo's option chain (e.g. SPXW261218P05000000)
  others   -> 1) exchange-based suggestion from the bank symbol (EXS1:xetr -> EXS1.DE),
                 accepted only if Yahoo returns prices in the holding's currency
              2) ISIN search on Yahoo, preferring a listing in that currency
              3) the bank symbol as-is (e.g. IBKR 'AAPL'), same currency check
Only identifiers (symbols, ISINs, contract codes) are sent to Yahoo.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable, List, Optional

import pandas as pd

CRYPTO = {"BTC", "ETH", "SOL", "DOT", "ADA", "XRP", "LTC", "BCH", "LINK", "AVAX", "MATIC", "POL", "DOGE", "XLM",
          "ATOM", "UNI", "ALGO", "XTZ", "EOS", "TRX", "SHIB", "NEAR", "ETC", "AAVE", "USDT", "USDC"}
NO_PRICE = "-"        # ticker meaning "no market price: value at 0" (e.g. temporary rights)
RIGHTS = re.compile(r"\b(RIGHTS?|RTS?|DRIP|BEZUGSRECHT|DROITS?)\b", re.I)
SAXO_OPT = re.compile(r"^Saxo:OPT:(?P<und>[A-Z]+):(?P<exp>\d{4}-\d{2}-\d{2}):(?P<strike>[\d.]+):(?P<pc>[CP])$")
IBKR_OPT = re.compile(r"^IBKR:(?P<und>[A-Z]+)W?\s+(?P<exp>\d{2}[A-Z]{3}\d{2})\s+(?P<strike>[\d.]+)\s+(?P<pc>[CP])$")


@dataclass
class Lookups:
    suggest: Callable[[str], Optional[str]]
    check: Callable[[str, Optional[str]], bool]
    search_isin: Callable[[str, Optional[str]], Optional[str]]
    resolve_option: Callable[[str, date, float, str], Optional[str]]


def default_lookups() -> Lookups:
    from core import prices
    from core.parsers.saxo import suggest_yahoo
    return Lookups(suggest=suggest_yahoo, check=prices.check_ticker,
                   search_isin=prices.search_isin, resolve_option=prices.resolve_option)


SAXO_TX_OPT = re.compile(r"\bOption\s+(?P<mon>[A-Z][a-z]{2})(?P<yr>\d{4})(?P<strike>\d+(?:\.\d+)?)(?P<pc>[PC])\b"
                         r"[^—]*—\s*(?P<und>\S+)")
SAXO_UNDERLYING = {"S&P500INDEX": "SPX", "S&P500": "SPX", "NASDAQ100INDEX": "NDX", "NASDAQ100": "NDX",
                   "RUSSELL2000INDEX": "RUT", "RUSSELL2000": "RUT"}


def saxo_option_key(description: str) -> Optional[str]:
    """The contract key ('Saxo:OPT:SPX:2026-09-18:6850:P') for a Saxo option trade described like
    'Option Sep20266850P — S&P500Index Buy1@300.30'. Index options expire on the month's third Friday.
    None when the text isn't an option Saxo names this way."""
    m = SAXO_TX_OPT.search(description or "")
    if not m:
        return None
    und = SAXO_UNDERLYING.get(m["und"].upper())
    if not und:
        return None
    first = datetime.strptime(m["mon"] + m["yr"], "%b%Y").date()
    return f"Saxo:OPT:{und}:{monthly_expiry(first).isoformat()}:{float(m['strike']):g}:{m['pc']}"


def _easter(y: int) -> date:
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month = (h + l_ - 7 * m + 114) // 31
    return date(y, month, (h + l_ - 7 * m + 114) % 31 + 1)


def monthly_expiry(first_of_month: date) -> date:
    """US index options' monthly expiry: the third Friday, or the Thursday before it when the exchange is
    closed that Friday (Good Friday; Juneteenth from 2022; New Year's Day, 4 July and Christmas when they
    fall on it)."""
    fri = first_of_month.replace(day=1 + (4 - first_of_month.weekday()) % 7 + 14)
    y = fri.year
    closed = {_easter(y) - timedelta(days=2), date(y, 1, 1), date(y, 7, 4), date(y, 12, 25)}
    if y >= 2022:
        closed.add(date(y, 6, 19))
    return fri - timedelta(days=1) if fri in closed else fri


def option_parts(instrument_key: str):
    m = SAXO_OPT.match(instrument_key)
    if m:
        return m["und"], date.fromisoformat(m["exp"]), float(m["strike"]), m["pc"]
    m = IBKR_OPT.match(instrument_key)
    if m:
        return m["und"], datetime.strptime(m["exp"].title(), "%d%b%y").date(), float(m["strike"]), m["pc"]
    return None


def name_queries(name: str) -> List[str]:
    """Search texts for a security known only by name: share-class details dropped
    ('Ordinary 10p', 'USD0.01', '(Dist)'), then also without legal-form words."""
    q = re.sub(r"\s+(Ordinary|Ord|ORD)\b.*$", "", name)
    q = re.sub(r"\(.*?(\)|$)", " ", q)                                   # (Dist), (CDI), cut-off brackets
    q = re.sub(r"\b[A-Z]{3}\d+(\.\d+)?\b|\b\d+(\.\d+)?p\b|\bShares\b", " ", q)    # USD0.01, 2.5p
    q = re.sub(r"\s+(GBP|USD|EUR)\s*$", "", " ".join(q.split()))
    plain = " ".join(re.sub(r"\b(ICAV|SICAV|PLC|plc|Plc|Inc|Ltd|Limited|N\.?V\.?|S\.?A\.?)\b", " ", q).split())
    no_plc = " ".join(re.sub(r"\b(PLC|plc|Plc)\b", " ", q).split())
    return [x for x in dict.fromkeys([no_plc, plain, q]) if x]


def find_ticker(row: dict, lk: Lookups) -> tuple:
    """(ticker or None, how) for one instrument row with keys
    instrument_key, symbol, isin, currency."""
    key, sym, ccy = row["instrument_key"], row.get("symbol") or "", row.get("currency")
    isin = row.get("isin") if isinstance(row.get("isin"), str) else None
    opt = option_parts(key)
    if opt:
        t = lk.resolve_option(*opt)
        return (t, "option chain") if t else (None, "option not found in Yahoo chain")
    base = sym.split(":")[0].upper().strip()
    if base in CRYPTO:
        # Yahoo lists crypto as BTC-USD etc.; the plain symbol can be a different security (e.g. a fund)
        for c in [ccy or "USD", "USD"]:
            t = f"{base}-{(c or 'USD').upper()}"
            if lk.check(t, c):
                return t, "crypto pair"
        return None, f"crypto pair {base}-{ccy} not found on Yahoo"
    if RIGHTS.search(f"{sym} {row.get('description') or ''}"):
        return NO_PRICE, "temporary rights: no market price, valued at 0"
    s = lk.suggest(sym) if ":" in sym else None
    if s and lk.check(s, ccy):
        return s, "exchange suggestion"
    if isin:
        t = lk.search_isin(isin, ccy)
        if t:
            return t, "ISIN search"
    if sym and ":" not in sym and " " not in sym and lk.check(sym, ccy):
        return sym, "bank symbol"
    if key.startswith("HL:") and sym:
        # HL gives only the security's name: search Yahoo by name, accept only a listing quoted in
        # the holding's currency (pounds/pence), so a same-named foreign stock isn't picked
        for query in name_queries(sym):
            t = lk.search_isin(query, ccy)
            if t and lk.check(t, ccy):
                return t, "name search"
    return None, "no Yahoo listing found in " + (ccy or "?")


def plan(positions: pd.DataFrame, ticker_map: pd.DataFrame, lk: Lookups, only_missing: bool = True) -> List[dict]:
    """One result per distinct instrument that needs a ticker."""
    mapped = set()
    if only_missing and not ticker_map.empty:
        mapped = set(ticker_map.loc[ticker_map["yahoo_ticker"].notna(), "instrument_key"])
    if positions.empty:
        return []
    inst = positions.drop_duplicates("instrument_key")
    out = []
    for r in inst.to_dict("records"):
        if r["instrument_key"] in mapped:
            continue
        t, how = find_ticker(r, lk)
        out.append({"instrument_key": r["instrument_key"], "symbol": r.get("symbol"),
                    "ticker": t, "how": how})
    return out


def apply(engine, results: List[dict], names: Callable = None) -> int:
    """(A ticker of '-' means: no market price, value at 0.)"""
    """Save found tickers (with Yahoo names when available). Returns count saved."""
    from core import db
    found = [r for r in results if r["ticker"]]
    nm = {}
    if names and found:
        stock_tickers = tuple(sorted({r["ticker"] for r in found if r["ticker"] != NO_PRICE
                                      and not re.match(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$", r["ticker"])}))
        nm = names(stock_tickers) if stock_tickers else {}
    for r in found:
        db.upsert_ticker(engine, r["instrument_key"], r["ticker"], nm.get(r["ticker"]), source="auto")
    return len(found)
