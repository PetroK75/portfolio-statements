"""Turn stored positions + cash + manual items into a valued portfolio in the
reporting currency. Pure functions over DataFrames so it is testable offline.

Price precedence per position: live Yahoo close (if mapped) → statement close.
Cost precedence: active override → statement cost basis.
Day / month-to-date change compare today's value with the previous close and
the last close of the previous month, using the same quantities (trades made
since are not adjusted for).
"""
from __future__ import annotations

from datetime import date
from typing import Dict, Optional

import numpy as np
import pandas as pd

from core.prices import fx_ticker


def _series_points(s: pd.Series, today: Optional[pd.Timestamp] = None):
    """(last, previous, last-of-previous-month) from a daily close series."""
    s = s.dropna()
    if s.empty:
        return (np.nan, np.nan, np.nan)
    today = today or s.index[-1]
    last = s.iloc[-1]
    prev = s.iloc[-2] if len(s) > 1 else last
    month_start = pd.Timestamp(today.year, today.month, 1)
    before = s[s.index < month_start]
    mstart = before.iloc[-1] if not before.empty else s.iloc[0]
    return (last, prev, mstart)


def fx_points(ccy: str, rep: str, closes: pd.DataFrame):
    if not ccy or ccy.upper() == rep:
        return (1.0, 1.0, 1.0)
    t = fx_ticker(ccy.upper(), rep)
    if t in closes.columns:
        return _series_points(closes[t])
    return (np.nan, np.nan, np.nan)


STALE_BUSINESS_DAYS = 3   # a live price older than this many business days is flagged


def fx_on(ccy: str, rep: str, closes: pd.DataFrame, when: pd.Timestamp) -> float:
    """FX rate (ccy -> rep) on or before `when`."""
    if not ccy or ccy.upper() == rep:
        return 1.0
    t = fx_ticker(ccy.upper(), rep)
    if t not in closes.columns:
        return np.nan
    s = closes[t].dropna()
    s = s[s.index <= when]
    return float(s.iloc[-1]) if not s.empty else np.nan


def value_positions(pos: pd.DataFrame, tmap: pd.DataFrame, ovr: pd.DataFrame, rep: str,
                    closes: pd.DataFrame, quote_ccy: Dict[str, str],
                    today: Optional[pd.Timestamp] = None,
                    option_marks: Optional[Dict[str, dict]] = None) -> pd.DataFrame:
    if pos.empty:
        return pos
    today_ts = pd.Timestamp(today or pd.Timestamp.today()).normalize()
    pos = pos.copy()
    tick = dict(zip(tmap.get("instrument_key", []), tmap.get("yahoo_ticker", [])))
    div = dict(zip(tmap.get("instrument_key", []), tmap.get("price_divisor", [])))
    shown_name = {k: n for k, n in zip(tmap.get("instrument_key", []), tmap.get("display_name", []))
                  if isinstance(n, str) and n.strip()}

    # Overrides: account-specific beats global; latest wins.
    cost_ovr = {}
    if not ovr.empty:
        o = ovr[ovr["active"].astype(bool) & (ovr["field"] == "cost_basis")].sort_values("id")
        for r in o.itertuples():
            ccy_o = r.currency if isinstance(getattr(r, "currency", None), str) and r.currency else None
            cost_ovr[(r.account_id if pd.notna(r.account_id) else None, r.instrument_key)] = (r.value, ccy_o)

    rows = []
    for r in pos.itertuples():
        t = tick.get(r.instrument_key) or None
        mult = r.multiplier if pd.notna(r.multiplier) and r.multiplier else 1.0
        has_qty = pd.notna(r.quantity) and r.quantity != 0
        mv = r.market_value if pd.notna(r.market_value) else np.nan
        src, ccy, units, shown_price, price_date = "statement", r.currency, None, None, None
        note = ""
        om = (option_marks or {}).get(r.instrument_key)
        if om and has_qty:
            # option: Yahoo mid when quoted, else Black-Scholes (see core/options.py)
            units, ccy = r.quantity * mult, r.currency
            p_last = om["price"]
            p_prev = om["prev"] if om.get("prev") is not None else p_last
            same_month = pd.Timestamp(r.as_of).to_period("M") == today_ts.to_period("M")
            stmt_px = (mv / units) if pd.notna(mv) and units else np.nan
            p_m = stmt_px if same_month else np.nan          # MTD only known from a statement this month
            src = om.get("source") or ("live" if om["basis"] == "mid" else "model")
            price_date = pd.Timestamp(om["as_of"])
            shown_price = p_last
            i = om.get("inputs", {})
            note = (f"{om['basis']}" + (f" · spot {i['spot']:,.2f}" if i.get("spot") else "")
                    + (f" · vol {i['vol']:.1%} ({i.get('vol_source')})" if i.get("vol") else "")
                    + (f" · r {i['rate']:.2%}" if i.get("rate") is not None else "")
                    + (f" · T {i['T_years']:.2f}y" if i.get("T_years") is not None else ""))

        if t == "-":
            # chosen "no market price": valued at 0 (e.g. temporary rights)
            src, units, p_last = "none (value 0)", 0.0, 0.0
            p_prev = p_m = 0.0
            price_date = pd.Timestamp(r.as_of)
            note = "no market price — valued at 0 (ticker '-')"
            shown_price = 0.0
        if src == "statement" and t and t in closes.columns and closes[t].notna().any():
            qc = quote_ccy.get(t) or r.currency
            d = float(div.get(r.instrument_key) or 1.0)
            if qc == "GBp":           # London pence quotes → GBP
                qc, d = "GBP", 100.0
            series = closes[t] / d
            p_last, p_prev, p_m = _series_points(series, today_ts)
            price_date = series.dropna().index[-1]
            if has_qty:
                units, ccy, src = r.quantity * mult, qc.upper(), "live"
            else:
                # Value-only holding (e.g. Saxo): move the statement value with
                # the price change since the statement date.
                s0 = series.dropna()
                s0 = s0[s0.index <= pd.Timestamp(r.as_of)]
                c0 = s0.iloc[-1] if not s0.empty else np.nan
                if pd.notna(c0) and c0 and pd.notna(mv) and qc.upper() == r.currency:
                    units, ccy, src = mv / c0, qc.upper(), "live"
            shown_price = p_last if src == "live" else None

        if src == "statement":
            if has_qty:
                units = r.quantity * mult
                # the statement's market value is authoritative; per-unit prices can be in
                # other units (e.g. pence), so derive the price from the value when we have it
                p = (mv / units) if pd.notna(mv) and units else (r.close_price if pd.notna(r.close_price) else 0.0)
                shown_price = p
            else:
                units, p = 1.0, (mv if pd.notna(mv) else 0.0)   # value carried as-is
            p_last = p_prev = p_m = p

        f_last, f_prev, f_m = fx_points(ccy, rep, closes)
        if om and has_qty and pd.notna(p_m):
            f_m = fx_on(ccy, rep, closes, pd.Timestamp(r.as_of))   # MTD base is the statement date
        v_now = units * p_last * f_last
        v_prev = units * p_prev * f_prev
        v_m = units * p_m * f_m

        ov = cost_ovr.get((r.account_id, r.instrument_key), cost_ovr.get((None, r.instrument_key)))
        cost_local, cost_ccy = (ov if ov else (r.cost_basis, None))
        cost_ccy = cost_ccy or r.currency            # an override may carry its own currency (e.g. GBP)
        cf = fx_points(cost_ccy, rep, closes)[0]     # cost at today's FX (simplification)
        cost = cost_local * cf if cost_local is not None and pd.notna(cost_local) else np.nan

        rows.append(dict(
            bank=r.bank, account=getattr(r, "account_name", None) or r.account_ref, instrument_key=r.instrument_key,
            symbol=r.symbol, description=shown_name.get(r.instrument_key) or r.description,
            asset_class=r.asset_class,
            ticker=t, price_source=src, currency=ccy, quantity=r.quantity,
            price=shown_price, value=v_now, day_change=v_now - v_prev,
            day_pct=(p_last / p_prev - 1) if src in ("live", "model") and p_prev else np.nan,
            mtd_change=v_now - v_m, cost=cost,
            unrealised=v_now - cost if pd.notna(cost) else np.nan,
            cost_overridden=(r.account_id, r.instrument_key) in cost_ovr or (None, r.instrument_key) in cost_ovr,
            as_of=r.as_of,
            price_as_of=(price_date if src in ("live", "model", "none (value 0)", "HL gilt price")
                         else pd.Timestamp(r.as_of)).date(),
            stale=bool(src == "live" and np.busday_count(price_date.date(), today_ts.date()) > STALE_BUSINESS_DAYS),
            pricing=note or ("Yahoo close" if src == "live" else "statement value"),
            # for the dashboard tabs: value one day / at month start, and the part of each change due to FX
            units=units, fx_now=f_last, value_prev=v_prev, value_m0=v_m,
            day_fx=units * p_prev * (f_last - f_prev), mtd_fx=units * p_m * (f_last - f_m),
            mtd_pct_local=(p_last / p_m - 1) if src in ("live", "model") and p_m else np.nan,
            price_m0=p_m,
        ))
    return pd.DataFrame(rows)


def value_cash(cash: pd.DataFrame, manual: pd.DataFrame, rep: str, closes: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for r in (cash.itertuples() if not cash.empty else []):
        f = fx_points(r.currency, rep, closes)
        rows.append(dict(bank=r.bank, account=getattr(r, "account_name", None) or r.account_ref,
                         label=f"Cash {r.currency}",
                         kind="cash", currency=r.currency, amount=r.amount,
                         value=r.amount * f[0], day_change=r.amount * (f[0] - f[1]),
                         mtd_change=r.amount * (f[0] - f[2]), cost=np.nan, as_of=r.as_of,
                         fx_now=f[0], value_prev=r.amount * f[1], value_m0=r.amount * f[2],
                         day_fx=r.amount * (f[0] - f[1]), mtd_fx=r.amount * (f[0] - f[2])))
    if not manual.empty:
        for r in manual[manual["active"].astype(bool)].itertuples():
            f = fx_points(r.currency, rep, closes)
            cost = r.cost_basis * f[0] if pd.notna(r.cost_basis) else np.nan
            holder = r.holder.strip() if isinstance(r.holder, str) and r.holder.strip() else ""
            rows.append(dict(bank="Other", account=holder, label=r.label,
                             kind=r.kind, currency=r.currency, amount=r.value,
                             value=r.value * f[0], day_change=r.value * (f[0] - f[1]),
                             mtd_change=r.value * (f[0] - f[2]), cost=cost, as_of=r.valued_on,
                             fx_now=f[0], value_prev=r.value * f[1], value_m0=r.value * f[2],
                             day_fx=r.value * (f[0] - f[1]), mtd_fx=r.value * (f[0] - f[2]),
                             tax_scheme=getattr(r, "tax_scheme", None), notes=getattr(r, "notes", None),
                             intercompany=bool(getattr(r, "intercompany", False) is True)))
    return pd.DataFrame(rows)
