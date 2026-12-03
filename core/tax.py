"""UK capital gains and income by tax year (working figures, not tax advice).

Share matching (TCGA 1992 s104-106A, HMRC Capital Gains Manual CG51500+),
applied per security to every disposal, in this order:
  1. same-day rule  — acquisitions on the same day as the disposal
                      (all same-day acquisitions/disposals are treated as one)
  2. 30-day rule    — acquisitions in the 30 days after the disposal, earliest first
  3. Section 104 pool — everything else, at the pool's average cost
Costs include dealing costs (commission, stamp duty); proceeds are net of them.
Everything is in GBP, converted at the rate on the transaction date.

Opening lots (holdings brought in from outside the statements) enter the pool on
their date. A rebased lot (e.g. 5 April 2017 market value under the 2017
deemed-domicile rebasing) carries that value as its cost.

Not covered here: options/derivatives, offshore funds' excess reportable income
and non-reporting fund gains (taxed as income), currency gains, corporate actions.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple


def tax_year(d: date) -> str:
    """UK tax year label, e.g. 2024-04-06..2025-04-05 -> '2024/25'."""
    start = d.year if (d.month, d.day) >= (4, 6) else d.year - 1
    return f"{start}/{str(start + 1)[-2:]}"


@dataclass
class Trade:
    date: date
    qty: float             # positive number of shares
    gbp: float             # acquisitions: total cost incl. costs; disposals: net proceeds
    ref: str = ""          # e.g. trade id or 'opening lot (rebased 5 Apr 2017)'
    ccy: str = "GBP"       # original currency
    amount_ccy: Optional[float] = None   # amount in the original currency
    fx: Optional[float] = None           # GBP per 1 unit of ccy used for the conversion


@dataclass
class MatchPart:
    rule: str              # 'same day' | '30 day' | 'S104 pool'
    qty: float
    cost: float
    ref: str
    acq_date: Optional[date] = None                    # same day / 30 day: the acquisition day
    acq_trades: List[Trade] = field(default_factory=list)   # those acquisitions (currency, rate, GBP)
    pool_avg: Optional[float] = None                   # S104: average cost per share applied


@dataclass
class Disposal:
    security: str
    date: date
    qty: float
    proceeds: float
    cost: float = 0.0
    parts: List[MatchPart] = field(default_factory=list)
    unmatched_qty: float = 0.0      # sold more than held/known -> cost missing
    trades: List[Trade] = field(default_factory=list)   # the sale(s) that day

    @property
    def gain(self) -> float:
        return self.proceeds - self.cost

    @property
    def tax_year(self) -> str:
        return tax_year(self.date)


@dataclass
class PoolState:
    qty: float = 0.0
    cost: float = 0.0
    history: List[dict] = field(default_factory=list)   # Section 104 pool, event by event


def match_security(security: str, acquisitions: List[Trade], disposals: List[Trade]) -> Tuple[List[Disposal], PoolState]:
    """Apply same-day, 30-day and Section 104 rules for one security."""
    # aggregate per day (same-day acquisitions / disposals are single transactions)
    acq_day: Dict[date, List[float]] = defaultdict(lambda: [0.0, 0.0])   # qty, cost
    acq_refs: Dict[date, List[str]] = defaultdict(list)
    acq_trades: Dict[date, List[Trade]] = defaultdict(list)
    for a in acquisitions:
        acq_day[a.date][0] += a.qty
        acq_day[a.date][1] += a.gbp
        acq_refs[a.date].append(a.ref)
        acq_trades[a.date].append(a)
    disp_day: Dict[date, List[float]] = defaultdict(lambda: [0.0, 0.0])  # qty, proceeds
    disp_trades: Dict[date, List[Trade]] = defaultdict(list)
    for d in disposals:
        disp_day[d.date][0] += d.qty
        disp_day[d.date][1] += d.gbp
        disp_trades[d.date].append(d)

    remaining = {d: [q, c] for d, (q, c) in acq_day.items()}   # unmatched acquisition qty/cost
    results: Dict[date, Disposal] = {
        d: Disposal(security, d, q, p, trades=disp_trades[d]) for d, (q, p) in disp_day.items()}
    left = {d: q for d, (q, _) in disp_day.items()}

    def take(day: date, qty: float, rule: str, disp: Disposal):
        q, c = remaining[day]
        unit = c / q if q else 0.0
        cost = unit * qty
        remaining[day] = [q - qty, c - cost]
        disp.cost += cost
        disp.parts.append(MatchPart(rule, qty, cost, f"{rule}: {day:%d %b %Y}"
                                    + (f" ({', '.join(r for r in acq_refs[day] if r)})" if any(acq_refs[day]) else ""),
                                    acq_date=day, acq_trades=acq_trades[day]))

    # 1) same day
    for d in sorted(results):
        if d in remaining and remaining[d][0] > 1e-12 and left[d] > 1e-12:
            q = min(left[d], remaining[d][0])
            take(d, q, "same day", results[d])
            left[d] -= q
    # 2) 30 days after, earliest acquisition first; earlier disposals take priority
    for d in sorted(results):
        for a_day in sorted(x for x in remaining if d < x <= d + timedelta(days=30)):
            if left[d] <= 1e-12:
                break
            if remaining[a_day][0] > 1e-12:
                q = min(left[d], remaining[a_day][0])
                take(a_day, q, "30 day", results[d])
                left[d] -= q
    # 3) Section 104 pool, chronological replay
    pool = PoolState()
    events = sorted(set(remaining) | set(results))
    for day in events:
        if day in remaining and remaining[day][0] > 1e-12:     # acquisitions join the pool first...
            pool.qty += remaining[day][0]
            pool.cost += remaining[day][1]
            pool.history.append({"date": day, "event": "acquisition", "qty": remaining[day][0],
                                 "cost": remaining[day][1], "ref": ", ".join(r for r in acq_refs[day] if r),
                                 "pool_qty": pool.qty, "pool_cost": pool.cost})
        if day in results and left[day] > 1e-12:              # ...then same-day disposals draw on it
            disp = results[day]
            q = min(left[day], pool.qty)
            if q > 1e-12:
                avg = pool.cost / pool.qty
                cost = avg * q
                pool.qty -= q
                pool.cost -= cost
                disp.cost += cost
                disp.parts.append(MatchPart("S104 pool", q, cost, "S104 pool (average cost)", pool_avg=avg))
                pool.history.append({"date": day, "event": "disposal", "qty": -q, "cost": -cost, "ref": "",
                                     "pool_qty": pool.qty, "pool_cost": pool.cost})
                left[day] -= q
            if left[day] > 1e-9:
                disp.unmatched_qty = left[day]
    return [results[d] for d in sorted(results)], pool


@dataclass
class YearSummary:
    tax_year: str
    disposals: int = 0
    proceeds: float = 0.0
    cost: float = 0.0
    gains: float = 0.0
    losses: float = 0.0
    commissions: float = 0.0     # costs you've labelled 'commission' on the Payments page (negative)

    @property
    def net(self) -> float:
        return self.gains + self.losses + self.commissions


def losses_carried_forward(years: Dict[str, "YearSummary"]) -> Dict[str, dict]:
    """Simple running position per year: net losses carry forward and are set
    against later net gains (before the annual exempt amount). Working figure only —
    e.g. losses must have been reported to HMRC to be usable."""
    out, bf = {}, 0.0
    for y in sorted(years):
        net = years[y].net
        used = min(bf, net) if net > 0 else 0.0
        cf = bf - used + (-net if net < 0 else 0.0)
        out[y] = {"losses_bf": bf, "used": used, "net_after_losses": net - used if net > 0 else 0.0, "losses_cf": cf}
        bf = cf
    return out


def summarise(disposals: List[Disposal]) -> Dict[str, YearSummary]:
    out: Dict[str, YearSummary] = {}
    for d in disposals:
        y = out.setdefault(d.tax_year, YearSummary(d.tax_year))
        y.disposals += 1
        y.proceeds += d.proceeds
        y.cost += d.cost
        if d.gain >= 0:
            y.gains += d.gain
        else:
            y.losses += d.gain
    return dict(sorted(out.items()))


# --------------------------------------------------------------------------- #
# FX
# --------------------------------------------------------------------------- #
def to_gbp(amount: float, ccy: str, on: date, rates: Dict[str, "pd.Series"]) -> Optional[float]:
    """Convert at the GBP rate on (or the last rate before) `on`. rates[ccy] is a
    daily Series of 'GBP per 1 ccy' indexed by Timestamp."""
    import pandas as pd
    if ccy in (None, "", "GBP"):
        return amount
    s = rates.get(ccy)
    if s is None or s.empty:
        return None
    s = s[s.index <= pd.Timestamp(on)]
    if s.empty:
        return None
    return amount * float(s.iloc[-1])


def gbp_rate(ccy: str, on: date, rates: Dict[str, "pd.Series"]) -> Optional[float]:
    """GBP per 1 unit of `ccy` on (or the last rate before) `on`."""
    import pandas as pd
    if ccy in (None, "", "GBP"):
        return 1.0
    s = rates.get(ccy)
    if s is None or s.empty:
        return None
    s = s[s.index <= pd.Timestamp(on)]
    return float(s.iloc[-1]) if not s.empty else None



# --------------------------------------------------------------------------- #
# Options: gains/losses recognised when the position closes
# --------------------------------------------------------------------------- #
@dataclass
class OptionFlow:
    date: date
    contract: str
    qty: float            # signed: + bought, - sold (writing an option = negative)
    gbp: float            # signed cash in GBP: + received, - paid (incl. costs); 0 for expiry
    ccy: str = "GBP"
    amount_ccy: float = 0.0
    fx: Optional[float] = None
    ref: str = ""


def match_options(flows: List[OptionFlow]):
    """Match opening and closing trades per contract, first in first out.

    A closing trade (opposite sign to the open position) closes the earliest open
    lots. The result for each matched quantity = its share of the opening cash +
    its share of the closing cash, recognised on the closing date (tax year of
    the close). Expiries are closing trades with no cash. A closing trade larger
    than the open position opens the remainder the other way.
    Returns (closed rows, still-open lots)."""
    closed, still_open = [], []
    by_contract: Dict[str, List[OptionFlow]] = defaultdict(list)
    for f in flows:
        by_contract[f.contract].append(f)
    for contract, fs in by_contract.items():
        queue: List[list] = []        # [OptionFlow, remaining signed qty]
        for f in sorted(fs, key=lambda x: (x.date, x.qty)):
            if not f.qty:
                continue
            rem = f.qty
            while rem and queue and (queue[0][1] > 0) != (rem > 0):
                lot = queue[0]
                q = min(abs(rem), abs(lot[1]))
                o_share, c_share = q / abs(lot[0].qty), q / abs(f.qty)
                closed.append({
                    "close date": f.date, "tax_year": tax_year(f.date), "contract": contract,
                    "position": "short (written)" if lot[1] < 0 else "long (bought)", "quantity": q,
                    "open date": lot[0].date, "open ccy": lot[0].ccy, "open cash (ccy)": lot[0].amount_ccy * o_share,
                    "open rate": lot[0].fx, "open cash £": lot[0].gbp * o_share,
                    "close ccy": f.ccy, "close cash (ccy)": f.amount_ccy * c_share, "close rate": f.fx,
                    "close cash £": f.gbp * c_share,
                    "gain/loss £": lot[0].gbp * o_share + f.gbp * c_share,
                    "close type": "expiry (no cash)" if abs(f.gbp) < 0.005 else ("bought back" if lot[1] < 0 else "sold / settled"),
                })
                lot[1] += q if lot[1] < 0 else -q
                rem += q if rem < 0 else -q
                if abs(lot[1]) < 1e-12:
                    queue.pop(0)
            if abs(rem) > 1e-12:
                part = OptionFlow(f.date, contract, rem, f.gbp * abs(rem) / abs(f.qty), f.ccy,
                                  f.amount_ccy * abs(rem) / abs(f.qty), f.fx, f.ref)
                queue.append([part, rem])
        for lot, rem in queue:
            still_open.append({"contract": contract, "open date": lot.date, "quantity": rem,
                               "cash so far £": lot.gbp * abs(rem) / abs(lot.qty)})
    closed.sort(key=lambda r: (r["close date"], r["contract"]))
    return closed, still_open
