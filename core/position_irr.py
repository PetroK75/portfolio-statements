"""Money-weighted return (IRR) of each holding, from its own cash flows: what you paid for it, what you got
back from sales, dividends and coupons (net of withholding tax and fees booked against it), and what it is
worth today. Shares are followed across your accounts, ticker changes and share exchanges, as for the traced
cost. Only the current holding period counts: if a holding was sold out completely and bought again later,
the IRR starts from the new purchase."""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from typing import Callable, Optional

import numpy as np
import pandas as pd

from core.trace_cost import _pools, _prepare, renames

CASH_TYPES = {"buy", "sell", "dividend", "withholding_tax", "withholding", "tax", "interest", "coupon", "fee",
              "corporate_action", "other"}
MIN_YEARS = 1.0           # shorter holdings get a total return, not an annualised one
TOLERANCE = 0.02          # share of today's units that may be unaccounted for before the history counts as incomplete
FREE_SHARE = 0.25         # units arriving from outside for nothing up to this share of today's are rewards / bonus
                          # shares (no cost); above it they look like a transfer from another broker (cost unknown)


def xirr(flows) -> Optional[float]:
    """Annual rate that makes the flows' value zero. flows: [(date, amount)], money out negative."""
    if not flows:
        return None
    d0 = min(d for d, _ in flows)
    t = np.array([(pd.Timestamp(d) - pd.Timestamp(d0)).days / 365.25 for d, _ in flows])
    a = np.array([float(x) for _, x in flows])
    if not (a < 0).any() or not (a > 0).any():
        return None

    def npv(r):
        return float(np.sum(a * np.exp(-np.log1p(r) * t)))
    lo, hi = -0.9999, 1.0
    f_lo, f_hi = npv(lo), npv(hi)
    while f_lo * f_hi > 0 and hi < 1e6:
        hi *= 10
        f_hi = npv(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        f_mid = npv(mid)
        if f_lo * f_mid <= 0:
            hi = mid
        else:
            lo, f_lo = mid, f_mid
        if hi - lo < 1e-9:
            break
    return (lo + hi) / 2


def _lot_flows(lots: pd.DataFrame, key: str, ccy: str, base: str, fx) -> list:
    """[(date, amount in ccy, amount in base, quantity)] for opening lots of this holding with a cost."""
    out = []
    if lots is None or lots.empty or "instrument_key" not in lots:
        return out
    for r in lots[lots["instrument_key"] == key].itertuples():
        on = pd.Timestamp(r.lot_date).date()
        lot_ccy = getattr(r, "currency", None)
        c = getattr(r, "cost_ccy", None)
        if not (isinstance(lot_ccy, str) and lot_ccy and c is not None and pd.notna(c)):
            lot_ccy, c = "GBP", getattr(r, "gbp_cost", None)
        if c is None or pd.isna(c) or float(c) <= 0:
            continue
        loc = _conv(float(c), lot_ccy, ccy, on, fx)
        bas = _conv(float(c), lot_ccy, base, on, fx)
        q = getattr(r, "quantity", None)
        out.append((on, -loc if loc is not None else None, -bas if bas is not None else None,
                    float(q) if q is not None and pd.notna(q) else None))
    return out


def _conv(amount, f, t, on, fx):
    if f == t or not f or not t:
        return amount
    return fx(amount, f, t, on) if fx else None


def holding_returns(tx: pd.DataFrame, holdings: pd.DataFrame, base: str, fx: Callable = None,
                    lots: pd.DataFrame = None, today: dt.date = None) -> pd.DataFrame:
    """One row per instrument in holdings with: since, years, total_return, irr_local, irr_base, note.
    holdings: instrument_key, currency, quantity (today's units across all accounts), value_local, value_base.
    fx(amount, from_ccy, to_ccy, date) → amount or None."""
    today = today or dt.date.today()
    cols = ["instrument_key", "since", "years", "total_return", "irr_local", "irr_base", "irr_note"]
    if holdings is None or holdings.empty:
        return pd.DataFrame(columns=cols)
    tx = tx if tx is not None else pd.DataFrame(columns=["instrument_key", "tx_type", "trade_date", "amount"])
    ren = renames(tx) if not tx.empty else {}
    if ren:
        tx = tx.assign(instrument_key=tx["instrument_key"].map(lambda k: ren.get(k, k)))
    ext: dict = {}
    pools = _pools(tx, fx=fx, external=ext) if not tx.empty else {}

    # the last day each holding was sold out completely: the current holding period starts after it
    restart = {}
    moves = _prepare(tx) if not tx.empty else pd.DataFrame()
    if not moves.empty:                          # moves between accounts don't count: they can be days apart
        moves = moves[moves["tx_type"].isin(["buy", "sell", "corporate_action"])]
    if not moves.empty:
        daily = moves.groupby(["instrument_key", "trade_date"])["quantity"].sum()
        for k, s in daily.groupby(level=0):
            run = s.cumsum()
            flat = run[run.abs() <= 1e-6 * max(run.abs().max(), 1.0)]
            if len(flat):
                restart[k] = flat.index[-1][1].date()

    cash = defaultdict(list)                     # key → [(date, amount, currency)]
    if not tx.empty:
        c = tx[tx["instrument_key"].notna() & tx["tx_type"].isin(CASH_TYPES) & tx["amount"].fillna(0).ne(0)]
        for r in c.itertuples():
            cash[r.instrument_key].append((pd.Timestamp(r.trade_date).date(), float(r.amount), r.currency))

    rows = []
    for h in holdings.itertuples():
        k, ccy = h.instrument_key, h.currency
        row = dict(instrument_key=k, since=None, years=None, total_return=None, irr_local=None, irr_base=None,
                   irr_note=None)
        rows.append(row)
        qty = float(h.quantity) if h.quantity is not None and pd.notna(h.quantity) else None
        if not qty or qty <= 0 or h.value_local is None or pd.isna(h.value_local):
            row["irr_note"] = "No units or value"
            continue
        start = restart.get(k)
        flows = [f for f in cash.get(k, []) if start is None or f[0] > start]
        units, _, _, _ = pools.get(k, (0.0, 0.0, None, False))
        free = ext.get(k, 0.0)
        is_transfer = free > FREE_SHARE * qty
        missing = qty - (units - free if is_transfer else units)
        loc, bas, used_lot = [], [], False
        if missing > TOLERANCE * qty:
            for on, lc, bc, q in _lot_flows(lots, k, ccy, base, fx):
                if start is not None and on <= start:
                    continue
                loc.append((on, lc))
                bas.append((on, bc))
                missing -= q if q is not None else missing
                used_lot = True
        if missing > TOLERANCE * qty:
            row["irr_note"] = ("Transferred in from another broker: add an opening lot with its cost and date"
                               if is_transfer
                               else "Held before the first statement: add an opening lot with its cost and date")
            continue
        for on, amt, fccy in flows:
            loc.append((on, _conv(amt, fccy, ccy, on, fx)))
            bas.append((on, _conv(amt, fccy, base, on, fx)))
        if not any(a is not None and a < 0 for _, a in loc):
            row["irr_note"] = "No purchase found"
            continue
        loc.append((today, float(h.value_local)))
        has_base = h.value_base is not None and pd.notna(h.value_base)
        bas.append((today, float(h.value_base) if has_base else None))
        since = min(d for d, _ in loc)
        years = (pd.Timestamp(today) - pd.Timestamp(since)).days / 365.25
        row.update(since=since, years=years)
        if any(a is None for _, a in loc[:-1]):
            row["irr_note"] = "An exchange rate was missing"
            continue
        paid = -sum(a for _, a in loc if a < 0)
        back = sum(a for _, a in loc if a > 0)
        row["total_return"] = back / paid - 1 if paid else None
        if years < MIN_YEARS:
            row["irr_note"] = "Held under a year: total return shown, not annualised"
        else:
            row["irr_local"] = xirr(loc)
            row["irr_base"] = xirr(bas) if all(a is not None for _, a in bas) else None
            if used_lot:
                row["irr_note"] = "Includes an opening lot"
        if free > TOLERANCE * qty and not is_transfer and not row["irr_note"]:
            row["irr_note"] = f"{free:,.4g} units received for nothing (rewards or bonus shares) count at no cost"
    return pd.DataFrame(rows, columns=cols)
