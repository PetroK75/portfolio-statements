"""Option marks: Yahoo bid/ask midpoint when quoted, otherwise Black-Scholes.

Black-Scholes inputs (all market data from Yahoo; nothing about holdings is sent):
  spot    live underlying level (e.g. ^SPX), and previous close for day change
  vol     calibrated to the market: implied from live bid/ask mids of other strikes
          (same expiry and type), interpolated to this strike; else Yahoo's IV
          field for the contract / across strikes; else VIX (or 20%)
  rate    13-week T-bill yield (^IRX), continuous compounding approximation
  q       dividend yield per underlying (DIVIDEND_YIELD), default 1.5%
  T       calendar time to expiry (16:00 New York on the expiry date)
Index options (SPX, NDX, RUT, XSP) are European, so Black-Scholes applies
directly. For American-style stock options it is an approximation.
Last trades are not used as marks: on illiquid strikes they can be days old.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone, timedelta
from typing import Callable, Dict, Optional

DIVIDEND_YIELD = {"SPX": 0.013, "SPXW": 0.013, "XSP": 0.013, "NDX": 0.007, "NDXP": 0.007, "RUT": 0.014}
EUROPEAN = {"SPX", "SPXW", "XSP", "NDX", "NDXP", "RUT", "RUTW", "VIX"}
DEFAULT_VOL = 0.20


def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(S: float, K: float, T: float, r: float, q: float, sigma: float, pc: str) -> float:
    """Black-Scholes(-Merton) price of a European call ('C') or put ('P')."""
    if T <= 0 or sigma <= 0:
        intrinsic = max(0.0, S - K) if pc == "C" else max(0.0, K - S)
        return intrinsic
    sq = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / sq
    d2 = d1 - sq
    if pc == "C":
        return S * math.exp(-q * T) * _ncdf(d1) - K * math.exp(-r * T) * _ncdf(d2)
    return K * math.exp(-r * T) * _ncdf(-d2) - S * math.exp(-q * T) * _ncdf(-d1)


def implied_vol(price: float, S: float, K: float, T: float, r: float, q: float, pc: str) -> Optional[float]:
    """Volatility that reproduces `price` (bisection, 1%-500%); None if out of bounds."""
    if not (price and S and K and T > 0):
        return None
    lo, hi = 0.01, 5.0
    if not (bs_price(S, K, T, r, q, lo, pc) <= price <= bs_price(S, K, T, r, q, hi, pc)):
        return None
    for _ in range(80):
        mid = (lo + hi) / 2
        if bs_price(S, K, T, r, q, mid, pc) < price:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def years_to_expiry(expiry: date, now: Optional[datetime] = None) -> float:
    """Calendar years until 16:00 New York (≈ 21:00 UTC) on the expiry date."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    exp_dt = datetime.combine(expiry, time(21, 0), tzinfo=timezone.utc)
    return max(0.0, (exp_dt - now).total_seconds() / (365.0 * 86400))


def interpolate_vol(chain_rows, strike: float) -> Optional[float]:
    """Implied vol at `strike` from (strike, iv) pairs of the same expiry/type."""
    pts = sorted((k, v) for k, v in chain_rows if v and 0.02 < v < 3.0)
    if not pts:
        return None
    if strike <= pts[0][0]:
        return pts[0][1]
    if strike >= pts[-1][0]:
        return pts[-1][1]
    for (k0, v0), (k1, v1) in zip(pts, pts[1:]):
        if k0 <= strike <= k1:
            return v0 + (v1 - v0) * (strike - k0) / (k1 - k0) if k1 != k0 else v0
    return None


@dataclass
class Market:
    """Market-data accessors (injected so the pricer is testable offline)."""
    spot: Callable[[str], Optional[tuple]]            # yahoo underlying -> (last, prev_close)
    chain: Callable[[str, date], Optional[list]]      # -> list of dicts: contractSymbol, strike, type, bid, ask, impliedVolatility
    rate: Callable[[], Optional[float]]               # annual risk-free (decimal)
    vix: Callable[[], Optional[float]]                # VIX level / 100


def mark(und: str, expiry: date, strike: float, pc: str, contract: Optional[str], yahoo_und: str,
         mkt: Market, now: Optional[datetime] = None) -> Optional[dict]:
    """Price one option. Returns dict with price, prev, basis ('mid' | 'black-scholes'),
    as_of and the inputs used; None if no spot is available."""
    now = now or datetime.now(timezone.utc)
    rows = mkt.chain(yahoo_und, expiry) or []
    row = next((r for r in rows if contract and r.get("contractSymbol") == contract), None)
    if row is None:   # find the contract by strike/type when no code is known
        row = next((r for r in rows if r.get("type") == pc and abs(float(r.get("strike", -1)) - strike) < 1e-6), None)

    sp = mkt.spot(yahoo_und)
    S, S_prev = (sp if sp else (None, None))

    bid = float(row.get("bid") or 0) if row else 0.0
    ask = float(row.get("ask") or 0) if row else 0.0
    T = years_to_expiry(expiry, now)
    r = mkt.rate()
    r = 0.04 if r is None else r
    q = DIVIDEND_YIELD.get(und, 0.015)

    vol, vol_src = None, None
    # 1) calibrate to the market: vols implied by live mids of quoted strikes, same expiry/type
    if S:
        smile = []
        for x in rows:
            if x.get("type") != pc or x is row:
                continue
            b, a = float(x.get("bid") or 0), float(x.get("ask") or 0)
            if b > 0 and a > 0:
                iv = implied_vol((b + a) / 2, S, float(x["strike"]), T, r, q, pc)
                if iv:
                    smile.append((float(x["strike"]), iv))
        if smile:
            vol = interpolate_vol(smile, strike)
            vol_src = f"implied from {len(smile)} quoted strikes" if vol else None
    # 2) Yahoo's IV field for the contract, 3) Yahoo IVs across strikes
    if vol is None and row and row.get("impliedVolatility") and 0.02 < float(row["impliedVolatility"]) < 3.0:
        vol, vol_src = float(row["impliedVolatility"]), "contract IV"
    if vol is None:
        same = [(float(x["strike"]), float(x.get("impliedVolatility") or 0)) for x in rows if x.get("type") == pc]
        vol = interpolate_vol(same, strike)
        vol_src = "interpolated IV" if vol else None
    if vol is None:
        v = mkt.vix()
        vol, vol_src = (v, "VIX") if v else (DEFAULT_VOL, "default 20%")

    prev_bs = bs_price(S_prev, strike, T + 1 / 365, r, q, vol, pc) if S_prev else None
    inputs = {"spot": S, "vol": vol, "vol_source": vol_src, "rate": r, "div_yield": q, "T_years": T,
              "european": und in EUROPEAN}
    if bid > 0 and ask > 0:
        mid = (bid + ask) / 2
        # day change: apply the model's move (prev spot -> spot) to the quoted mid
        prev = None
        if S is not None and prev_bs is not None:
            prev = mid + (prev_bs - bs_price(S, strike, T, r, q, vol, pc))
        return {"price": mid, "prev": prev, "basis": "mid", "as_of": now.date(),
                "contract": row.get("contractSymbol"), "inputs": inputs}
    if S is None:
        return None
    return {"price": bs_price(S, strike, T, r, q, vol, pc), "prev": prev_bs,
            "basis": "black-scholes" + ("" if und in EUROPEAN else " (approx., American)"),
            "as_of": now.date(), "contract": row.get("contractSymbol") if row else contract, "inputs": inputs}
