"""Return over a period (year to date, last 12 months) for the liquid holdings, and for net worth.

Holdings at the start of the period are rebuilt from today's holdings and the trades since then:
units at the start = units today − units bought, sold or transferred in the period. Each is valued at
the close on the start date (in the reporting currency at that day's rate). Money you put into or took
out of a holding in the period (purchases, sales, transfers in or out) is taken out of the gain, and
dividends, coupons and interest count as gain. The return is the Modified Dietz return:

    gain / (value at the start + money put in, each weighted by the share of the period it was invested)

Cash counts at today's balance throughout: it moves only with exchange rates (plus interest received).
Illiquid holdings (net worth only) count at their current valuation throughout, so only exchange
rates move them. A holding with no price history keeps today's price throughout (only its currency moves)."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Callable, Dict, Optional

import numpy as np
import pandas as pd

MOVES = {"buy", "sell", "transfer_in", "transfer_out", "corporate_action"}
INCOME = {"dividend", "withholding_tax", "withholding", "tax", "interest", "coupon", "fee"}


@dataclass
class PeriodReturn:
    start: dt.date
    gain: float = 0.0                 # in the reporting currency
    start_value: float = 0.0
    flows: float = 0.0                # money put in (+) or taken out (−) over the period
    weighted_flows: float = 0.0
    end_value: float = 0.0
    no_history: list = field(default_factory=list)      # holdings valued without a price on the start date
    short_history: list = field(default_factory=list)   # accounts whose statements start after the start date

    @property
    def pct(self) -> Optional[float]:
        d = self.start_value + self.weighted_flows
        return self.gain / d if d > 0 else None


def period_starts(today: dt.date) -> Dict[str, dt.date]:
    """Last day of the previous year (YTD) and the same day a year earlier (LTM)."""
    try:
        ltm = today.replace(year=today.year - 1)
    except ValueError:                                  # 29 February
        ltm = today.replace(year=today.year - 1, day=28)
    return {"ytd": dt.date(today.year - 1, 12, 31), "ltm": ltm}


def _on(s: Optional[pd.Series], when) -> float:
    if s is None:
        return np.nan
    s = s.dropna()
    s = s[s.index <= pd.Timestamp(when)]
    return float(s.iloc[-1]) if not s.empty else np.nan


def liquid_return(lines: pd.DataFrame, tx: pd.DataFrame, start: dt.date, today: dt.date,
                  price_series: Callable[[str], tuple], fx_on: Callable[[str, object], float],
                  as_of: Dict[str, dt.date] = None, history_from: Dict[str, dt.date] = None) -> PeriodReturn:
    """lines: the liquid holdings today — account, instrument_key (None for cash), asset_class, units,
    quote_ccy, market_value (reporting currency). tx: transactions of the same accounts (account_name,
    instrument_key, tx_type, trade_date, quantity, amount, currency).
    price_series(instrument_key) → (daily closes in quote currency, quote currency) or (None, None).
    fx_on(ccy, date) → rate to the reporting currency. as_of: statement date per account (trades after it
    are already in today's units only if a later statement says so: they're ignored).
    history_from: first statement date per account."""
    out = PeriodReturn(start=start)
    as_of, history_from = as_of or {}, history_from or {}
    t_end = (pd.Timestamp(today) - pd.Timestamp(start)).days or 1
    weight = lambda d: max(0.0, (pd.Timestamp(today) - pd.Timestamp(d)).days / t_end)  # noqa: E731

    lines = lines if lines is not None else pd.DataFrame()
    accounts = set(lines["account"].astype(str)) if not lines.empty else set()
    for a in sorted(accounts):
        h = history_from.get(a)
        if h is not None and pd.Timestamp(h) > pd.Timestamp(start):
            out.short_history.append(a)

    # cash: today's balance throughout, moved by exchange rates
    is_cash = lines["asset_class"].eq("Cash") if not lines.empty else pd.Series(dtype=bool)
    for r in lines[is_cash].itertuples() if not lines.empty else []:
        v1 = float(r.market_value or 0)
        f0 = fx_on(r.quote_ccy, start)
        amt = float(r.quantity) if r.quantity is not None and pd.notna(r.quantity) else np.nan
        v0 = amt * f0 if pd.notna(amt) and pd.notna(f0) else v1
        out.start_value += v0
        out.end_value += v1
        out.gain += v1 - v0

    # securities, per account and holding: today's, and any traded in the period
    w = pd.DataFrame()
    if tx is not None and not tx.empty:
        w = tx[tx["account_name"].astype(str).isin(accounts) & tx["instrument_key"].notna()].copy()
        w["trade_date"] = pd.to_datetime(w["trade_date"])
        w = w[w["trade_date"] > pd.Timestamp(start)]
        if not w.empty:
            cut = w["account_name"].astype(str).map(lambda a: pd.Timestamp(as_of.get(a) or today))
            w = w[w["trade_date"] <= cut]
    sec = lines[~is_cash] if not lines.empty else lines
    keys = set(zip(sec["account"].astype(str), sec["instrument_key"])) if not sec.empty else set()
    if not w.empty:
        keys |= set(zip(w["account_name"].astype(str), w["instrument_key"]))

    cache: dict = {}

    def series(k):
        if k not in cache:
            cache[k] = price_series(k)
        return cache[k]

    for acct, k in sorted(keys, key=lambda x: (x[0], str(x[1]))):
        now = sec[(sec["account"].astype(str) == acct) & (sec["instrument_key"] == k)] if not sec.empty else sec
        units_now = float(now["units"].fillna(0).sum()) if not now.empty else 0.0
        v1 = float(now["market_value"].fillna(0).sum()) if not now.empty else 0.0
        ccy = now["quote_ccy"].iloc[0] if not now.empty else None
        mine = w[(w["account_name"].astype(str) == acct) & (w["instrument_key"] == k)] if not w.empty else w
        moved = mine[mine["tx_type"].isin(MOVES)] if not mine.empty else mine
        mult = (units_now / float(now["quantity"].sum())) if (not now.empty and now["quantity"].notna().all()
                                                              and float(now["quantity"].sum())) else 1.0
        q_moved = float(moved["quantity"].fillna(0).sum()) * mult if not moved.empty else 0.0
        units0 = units_now - q_moved
        s, s_ccy = series(k)
        ccy = ccy or s_ccy or (mine["currency"].iloc[0] if not mine.empty else None)
        p0 = _on(s, start) if s is not None else np.nan

        def price_at(d):
            p = _on(s, d) if s is not None else np.nan
            if pd.isna(p) and units_now:                       # no history: today's price in its own currency
                f = fx_on(ccy, today)
                p = v1 / units_now / f if f else np.nan
            return p

        unpriced = not now.empty and now["asset_class"].isin(["Loan"]).all()   # e.g. a mortgage: no price
        if pd.isna(p0):
            p0 = price_at(start)
            if abs(units0) > 1e-9 and pd.notna(p0) and not unpriced:
                out.no_history.append(k)
        if abs(units0) <= 1e-9 * max(1.0, abs(units_now)):
            units0 = 0.0
        f0 = fx_on(ccy, start)
        v0 = units0 * p0 * f0 if units0 and pd.notna(p0) and pd.notna(f0) else 0.0
        if units0 and not v0:
            # sold out and no price history: the average price it was traded at in the period
            traded = moved[moved["amount"].fillna(0).ne(0) & moved["quantity"].fillna(0).ne(0)] \
                if not moved.empty else moved
            if not traded.empty:
                per = float(traded["amount"].abs().sum() / traded["quantity"].abs().sum())
                ft = fx_on(traded["currency"].iloc[0], start)
                v0 = units0 / mult * per * ft if pd.notna(ft) else 0.0
            if k not in out.no_history:
                out.no_history.append(k)

        flows = wflows = income = 0.0
        for r in mine.itertuples() if not mine.empty else []:
            d = r.trade_date
            amt = float(r.amount) if r.amount is not None and pd.notna(r.amount) else 0.0
            fx = fx_on(r.currency, d) if amt else 1.0
            if r.tx_type in MOVES:
                if amt:
                    f = -amt * fx                              # a purchase (negative amount) is money put in
                else:                                          # shares in or out with no money: at market value
                    q = float(r.quantity or 0) * mult
                    p, fq = price_at(d), fx_on(ccy, d)
                    f = q * p * fq if pd.notna(p) and pd.notna(fq) else 0.0
                flows += f
                wflows += f * weight(d)
            elif r.tx_type in INCOME and amt and pd.notna(fx):
                income += amt * fx
        out.start_value += v0
        out.end_value += v1
        out.flows += flows
        out.weighted_flows += wflows
        out.gain += v1 - v0 - flows + income
    return out


def with_illiquid(liquid: PeriodReturn, illiquid: pd.DataFrame, fx_on: Callable[[str, object], float]) -> PeriodReturn:
    """Net worth: the liquid return plus illiquid holdings at their current valuation, moved by exchange rates.
    illiquid: currency, net_local, net (reporting currency)."""
    out = PeriodReturn(start=liquid.start, gain=liquid.gain, start_value=liquid.start_value, flows=liquid.flows,
                       weighted_flows=liquid.weighted_flows, end_value=liquid.end_value,
                       no_history=list(liquid.no_history), short_history=list(liquid.short_history))
    for r in illiquid.itertuples() if illiquid is not None and not illiquid.empty else []:
        v1 = float(r.net or 0)
        f0 = fx_on(r.currency, liquid.start)
        v0 = float(r.net_local) * f0 if pd.notna(f0) and pd.notna(r.net_local) else v1
        out.start_value += v0
        out.end_value += v1
        out.gain += v1 - v0
    return out
