"""Option trades as you put them on: each opening trade is a leg, the legs opened on the same day form one
trade (e.g. a put spread financed by a short call), and closing trades or expiries are matched to the legs
first in, first out. The result of a leg is the cash it brought in and paid out (premiums, closing
trades, cash settlement, costs); a leg still open is valued at its latest mark."""
from __future__ import annotations

import datetime as dt
from typing import Dict, Optional

import pandas as pd

from core.automap import option_parts


def _num(x) -> float:
    try:
        f = float(x)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if f != f else f


def legs(tx: pd.DataFrame, marks: Optional[Dict[str, pd.Series]] = None, today: Optional[dt.date] = None,
         mult: float = 100.0) -> pd.DataFrame:
    """One row per opening trade of an option: contract, side, contracts, opened (date, price, cash),
    closed (date, price, cash — or 'open'), result (cash in − cash out, plus the open part at its mark)."""
    marks, today = marks or {}, today or dt.date.today()
    if tx is None or tx.empty:
        return pd.DataFrame()
    t = tx[tx["instrument_key"].map(lambda k: isinstance(k, str) and option_parts(k) is not None)].copy()
    if t.empty:
        return pd.DataFrame()
    t["trade_date"] = pd.to_datetime(t["trade_date"]).dt.date
    t = t.sort_values(["trade_date", "id"] if "id" in t else ["trade_date"])
    out = []
    for k, g in t.groupby("instrument_key", sort=False):
        und, exp, strike, pc = option_parts(k)
        open_legs = []                                   # [leg dict, contracts still open (signed)]
        for r in g.to_dict("records"):
            q, amt = _num(r["quantity"]), _num(r["amount"])
            if not q:
                continue
            # a trade that reduces what's open closes legs first in, first out; any rest opens a new leg
            while q and open_legs and (open_legs[0][1] > 0) != (q > 0):
                leg, left = open_legs[0]
                take = min(abs(q), abs(left)) * (1 if left > 0 else -1)      # contracts closed, leg's sign
                share = abs(take / q)
                leg["closed_cash"] += amt * share
                leg["closed"] = r["trade_date"]
                leg["close_price"] = _num(r["price"])
                leg["how"] = "at expiry" if r["trade_date"] >= exp else "closed"
                amt -= amt * share
                q += take
                left -= take
                if abs(left) < 1e-9:
                    open_legs.pop(0)
                else:
                    open_legs[0][1] = left
            if q:
                leg = dict(contract=k, underlying=und, expiry=exp, strike=strike, type="Put" if pc == "P" else "Call",
                           side="long" if q > 0 else "short", contracts=abs(q), opened=r["trade_date"],
                           open_price=_num(r["price"]), open_cash=amt, closed=None, close_price=None,
                           closed_cash=0.0, how="open", currency=r.get("currency"))
                out.append(leg)
                open_legs.append([leg, q])
        for leg, left in open_legs:                      # still open: value the rest at the latest mark
            s = marks.get(k)
            px = float(s[s.index <= pd.Timestamp(today)].iloc[-1]) if s is not None and len(s) else None
            leg["open_contracts"] = left
            leg["mark"] = px
            leg["open_value"] = left * px * mult if px is not None else None
            if exp < today and leg["how"] == "open":
                leg["how"] = "expired (no expiry trade)"
    df = pd.DataFrame(out)
    if df.empty:
        return df
    for c in ("open_contracts", "mark", "open_value"):
        if c not in df:
            df[c] = None
    df["result"] = df["open_cash"] + df["closed_cash"] + pd.to_numeric(df["open_value"], errors="coerce").fillna(0.0)
    return df.sort_values(["opened", "type", "strike"]).reset_index(drop=True)


def trades(lg: pd.DataFrame) -> pd.DataFrame:
    """The legs opened on the same day as one trade: the legs in short form, the premium (cash in at opening,
    net), when it ended, and the result."""
    if lg.empty:
        return lg
    rows = []
    for (day, und), g in lg.groupby(["opened", "underlying"]):
        desc = " · ".join(f"{'+' if r.side == 'long' else '−'}{r.contracts:g} {r.strike:g} {r.type}"
                          for r in g.sort_values(["type", "strike"], ascending=[False, True]).itertuples())
        still = (g["how"] == "open").any()
        rows.append(dict(opened=day, underlying=und, expiry=g["expiry"].max(), legs=desc,
                         premium=g["open_cash"].sum(), ended="open" if still else g["closed"].max(),
                         result=g["result"].sum(), currency=g["currency"].iloc[0]))
    return pd.DataFrame(rows).sort_values("opened").reset_index(drop=True)


def held_at_month_ends(tx: pd.DataFrame, today: Optional[dt.date] = None) -> pd.DataFrame:
    """Contracts held at each month-end (short negative), from the trades: bought less sold up to that day,
    for contracts not yet expired. Rows: contract; columns: month-ends from the first trade to today."""
    today = today or dt.date.today()
    if tx is None or tx.empty:
        return pd.DataFrame()
    t = tx[tx["instrument_key"].map(lambda k: isinstance(k, str) and option_parts(k) is not None)].copy()
    if t.empty:
        return pd.DataFrame()
    t["trade_date"] = pd.to_datetime(t["trade_date"]).dt.date
    t["quantity"] = pd.to_numeric(t["quantity"], errors="coerce").fillna(0.0)
    ends = [d.date() for d in pd.date_range(min(t["trade_date"]), today, freq="ME")]
    cols = {}
    for d in ends:
        h = t[t["trade_date"] <= d].groupby("instrument_key")["quantity"].sum()
        h = h[(h.abs() > 1e-9) & h.index.map(lambda k: option_parts(k)[1] >= d)]
        cols[f"{d:%b %y}"] = h
    out = pd.DataFrame(cols)
    if out.empty:
        return out
    out.index = [f"{p[0]} {p[1]:%d %b %Y} {p[2]:g} {'Put' if p[3] == 'P' else 'Call'}"
                 for p in map(option_parts, out.index)]
    return out.sort_index()
