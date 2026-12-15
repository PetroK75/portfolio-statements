"""Return over a period (year to date, last 12 months) for the liquid holdings, and for net worth.

Holdings at the start of the period are rebuilt from today's holdings and the trades since then:
units at the start = units today − units bought, sold or transferred in the period. Each is valued at
the close on the start date (in the reporting currency at that day's rate). Money you put into or took
out of a holding in the period (purchases, sales, transfers in or out) is taken out of the gain, and
dividends, coupons and interest count as gain. The return is the Modified Dietz return:

    gain / (value at the start + money put in, each weighted by the share of the period it was invested)

Cash at the start is today's balance less everything booked since. What came into or left a cash
account is money put in or taken out (a purchase's cash side cancels the money put into the security),
except income — dividends, coupons, interest, and payments you labelled 'income' — which is gain.
Illiquid holdings (net worth only) count at their current valuation throughout, so only exchange
rates move them. A holding with no price history keeps today's price throughout (only its currency moves)."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Callable, Dict, Optional

import numpy as np
import pandas as pd

from core.automap import option_parts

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
    """The last value on or before `when`."""
    if s is None:
        return np.nan
    if s.hasnans:
        s = s.dropna()
    i = s.index.searchsorted(pd.Timestamp(when), side="right")
    return float(s.iloc[i - 1]) if i else np.nan


def memoized(price_series, fx_on):
    """The same lookups, each answered once (they are asked for every month and holding)."""
    ps, fx = {}, {}

    def p(k):
        if k not in ps:
            s, c = price_series(k)
            ps[k] = (s.dropna().sort_index() if s is not None else None, c)
        return ps[k]

    def f(c, d):
        key = (c, pd.Timestamp(d).normalize())
        if key not in fx:
            fx[key] = fx_on(c, d)
        return fx[key]
    return p, f


def _num(x) -> float:
    try:
        x = float(x)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if x != x else x


def _is_income(r) -> bool:
    """A dividend, coupon, interest, fee or tax booked on a holding, or a payment you labelled 'income'."""
    return r.get("tx_type") in INCOME or str(r.get("category") or "").strip().lower() == "income"


REWARD_MAX = 1000.0   # a crypto deposit worth less than this (reporting currency) is taken to be a staking reward


def _is_reward(r, value: float) -> bool:
    """A staking reward: crypto paid into the account with no money, small (the statements show each one as
    'Crypto Deposit: 0.0123 ETH'). Like income for tax, it's part of the return, not money put in. Larger
    crypto deposits (coins moved in from elsewhere) stay money put in."""
    return (r.get("tx_type") == "transfer_in" and not _num(r.get("amount"))
            and str(r.get("description") or "").lower().startswith("crypto deposit")
            and 0 < value < REWARD_MAX)


def _window(tx: pd.DataFrame, accounts: set, after, until: dict, today) -> pd.DataFrame:
    """Transactions of these accounts after `after` and up to each account's cut-off."""
    if tx is None or tx.empty:
        return pd.DataFrame(columns=["account_name", "instrument_key", "tx_type", "trade_date", "quantity",
                                     "amount", "currency"])
    w = tx[tx["account_name"].astype(str).isin(accounts)]
    d = pd.to_datetime(w["trade_date"])
    names = w["account_name"].astype(str)
    t_today = pd.Timestamp(today)
    cut_of = {a: min(pd.Timestamp(until.get(a) or today), t_today) for a in names.unique()}
    cut = pd.to_datetime(names.map(cut_of))
    w = w[(d > pd.Timestamp(after)) & (d <= cut)].copy()
    w["trade_date"] = pd.to_datetime(w["trade_date"])
    w["account_name"] = w["account_name"].astype(str)
    return w


def _by_holding(frame: pd.DataFrame, acct_col: str) -> dict:
    """{(account, instrument_key): [row dicts]}: looked up as plain Python, which is fast."""
    out: dict = {}
    if frame is None or frame.empty:
        return out
    for r in frame.to_dict("records"):
        out.setdefault((str(r[acct_col]), r["instrument_key"]), []).append(r)
    return out


def _holding_now(rows: list):
    """units, value, quote currency, multiplier (units per quantity), asset classes of today's rows."""
    units = sum(_num(r["units"]) for r in rows)
    value = sum(_num(r["market_value"]) for r in rows)
    ccy = rows[0]["quote_ccy"] if rows else None
    qs = [r["quantity"] for r in rows]
    qsum = sum(_num(q) for q in qs) if rows and all(q is not None and q == q for q in qs) else 0.0
    return units, value, ccy, (units / qsum if qsum else 1.0), {r["asset_class"] for r in rows}


def _mult(now: list, mult: float, key) -> float:
    """Units per quantity: today's, or for an option no longer held, a contract of 100."""
    return 100.0 if not now and isinstance(key, str) and option_parts(key) else mult


NIL_COST = ("spin off", "spin-off", "stock dividend")   # new shares for nothing: a gain, and prices aren't adjusted


def _nil_cost(r) -> bool:
    """A spin-off or stock dividend, or the reversal of one (a corporate action the bank took back)."""
    kind = str(r.get("description") or "").split(":")[0].strip().lower()
    return kind in NIL_COST or kind.startswith("reversal")


def _expired(r) -> bool:
    """An option's closing trade with no money on or after its expiry (the bank's 'expired' line)."""
    parts = option_parts(str(r.get("instrument_key") or ""))
    return bool(parts) and r.get("tx_type") in ("buy", "sell") and pd.Timestamp(r["trade_date"]).date() >= parts[1]


def _in_todays_terms(moved: list, units_now: float, mult: float) -> list:
    """Each share movement with its quantity in today's units, newest first, and whether it was a split.
    A corporate action with no money on the same holding that leaves shares both before and after it is a
    split, consolidation or bonus issue: prices from Yahoo are adjusted for those, so units are counted in
    today's terms throughout and the split itself is neither a trade nor money in or out."""
    out, units, factor = [], units_now, 1.0          # factor: today's units per unit at that time
    for r in sorted(moved, key=lambda r: r["trade_date"], reverse=True):
        q = _num(r["quantity"]) * mult
        if r["tx_type"] == "corporate_action" and not _num(r["amount"]) and q and not _nil_cost(r):
            after = units / factor
            before = after - q
            if after > 1e-9 and before > 1e-9:
                factor *= after / before
                out.append((r, 0.0, True))
                continue
        out.append((r, q * factor, False))
        units -= q * factor
    return out


def _traded_price(moved: list, mult: float):
    """Average price per unit the holding was traded at, and its currency (for one with no price history)."""
    t = [r for r in moved if _num(r["amount"]) and _num(r["quantity"])]
    if not t:
        return np.nan, None
    return sum(abs(_num(r["amount"])) for r in t) / sum(abs(_num(r["quantity"])) for r in t) / mult, t[0]["currency"]


def with_emptied_cash(lines: pd.DataFrame, tx: pd.DataFrame) -> pd.DataFrame:
    """Today's lines plus a zero cash line for each currency an account has moved money in but holds none
    of today (its latest statement lists no balance in it), so that currency's past balances are rebuilt
    from the transactions like the others. Only for accounts whose statements carry cash at all."""
    if lines is None or lines.empty or tx is None or tx.empty or "asset_class" not in lines:
        return lines
    cash = lines[lines["asset_class"].eq("Cash")]
    if cash.empty:
        return lines
    have = set(zip(cash["account"].astype(str), cash["quote_ccy"].astype(str)))
    accts = set(cash["account"].astype(str))
    t = tx[tx["account_name"].astype(str).isin(accts)]
    t = t[pd.to_numeric(t["amount"], errors="coerce").fillna(0) != 0]
    extra = [dict(account=a, instrument_key=None, asset_class="Cash", units=0.0, quantity=0.0, quote_ccy=c,
                  market_value=0.0)
             for a, c in sorted(set(zip(t["account_name"].astype(str), t["currency"].astype(str))) - have)]
    if not extra:
        return lines
    acct_of = {str(a): a for a in cash["account"]}
    for e in extra:
        e["account"] = acct_of.get(e["account"], e["account"])
    return pd.concat([lines, pd.DataFrame(extra)], ignore_index=True)


def liquid_return(lines: pd.DataFrame, tx: pd.DataFrame, start: dt.date, today: dt.date,
                  price_series: Callable[[str], tuple], fx_on: Callable[[str, object], float],
                  as_of: Dict[str, dt.date] = None, history_from: Dict[str, dt.date] = None) -> PeriodReturn:
    """lines: the liquid holdings today — account, instrument_key (None for cash), asset_class, units,
    quantity, quote_ccy, market_value (reporting currency). tx: transactions of the same accounts
    (account_name, instrument_key, tx_type, trade_date, quantity, amount, currency).
    price_series(instrument_key) → (daily closes in quote currency, quote currency) or (None, None).
    fx_on(ccy, date) → rate to the reporting currency. as_of: statement date per account (trades after it
    aren't in today's holdings: they're ignored). history_from: first statement date per account."""
    out = PeriodReturn(start=start)
    as_of, history_from = as_of or {}, history_from or {}
    t_end = (pd.Timestamp(today) - pd.Timestamp(start)).days or 1
    weight = lambda d: max(0.0, (pd.Timestamp(today) - pd.Timestamp(d)).days / t_end)  # noqa: E731

    lines = with_emptied_cash(lines if lines is not None else pd.DataFrame(), tx)
    accounts = set(lines["account"].astype(str)) if not lines.empty else set()
    for a in sorted(accounts):
        h = history_from.get(a)
        if h is not None and pd.Timestamp(h) > pd.Timestamp(start):
            out.short_history.append(a)

    # cash: the balance at the start is today's less everything booked since (as in lines_at). What came in
    # or went out is money put in or taken out, except income (dividends, interest, payments labelled
    # 'income'), which is gain. A purchase's or sale's cash side cancels the security's (below).
    w_all = _window(tx, accounts, start, as_of, today)
    by_cash = {}
    for r in w_all.to_dict("records"):
        if _num(r["amount"]):
            by_cash.setdefault((r["account_name"], r["currency"]), []).append(r)
    is_cash = lines["asset_class"].eq("Cash") if not lines.empty else pd.Series(dtype=bool)
    cash_keys = set()
    for r in lines[is_cash].to_dict("records") if not lines.empty else []:
        v1 = _num(r["market_value"])
        f0 = fx_on(r["quote_ccy"], start)
        q = r["quantity"]
        if q is None or q != q or pd.isna(f0):
            out.start_value += v1
            out.end_value += v1
            continue
        key = (str(r["account"]), r["quote_ccy"])
        cash_keys.add(key)
        moved = by_cash.get(key, [])
        v0 = (float(q) - sum(_num(m["amount"]) for m in moved)) * f0
        flows = wflows = 0.0
        for m in moved:
            if _is_income(m):
                continue
            fx = fx_on(m["currency"], m["trade_date"])
            if pd.notna(fx):
                flows += _num(m["amount"]) * fx
                wflows += _num(m["amount"]) * fx * weight(m["trade_date"])
        out.start_value += v0
        out.end_value += v1
        out.flows += flows
        out.weighted_flows += wflows
        out.gain += v1 - v0 - flows

    # securities, per account and holding: those held at the end, and any traded in the period
    w = w_all[w_all["instrument_key"].notna()]
    sec = lines[~is_cash] if not lines.empty else lines
    now_g, w_g = _by_holding(sec, "account"), _by_holding(w, "account_name")
    for acct, k in sorted(set(now_g) | set(w_g), key=lambda x: (x[0], str(x[1]))):
        now, mine = now_g.get((acct, k), []), w_g.get((acct, k), [])
        units_now, v1, ccy, mult, classes = _holding_now(now)
        mult = _mult(now, mult, k)
        moved = [r for r in mine if r["tx_type"] in MOVES]
        terms = _in_todays_terms(moved, units_now, mult)
        units0 = units_now - sum(q for _, q, _ in terms)
        today_q = {id(r): (q, split) for r, q, split in terms}
        s, s_ccy = price_series(k)
        ccy = ccy or s_ccy or (mine[0]["currency"] if mine else None)
        f_today = fx_on(ccy, today) if s is None or units_now else None

        def price_at(d):
            p = _on(s, d) if s is not None else np.nan
            if pd.isna(p) and units_now and f_today:          # no history: today's price in its own currency
                p = v1 / units_now / f_today
            return p

        p0 = _on(s, start) if s is not None else np.nan
        if pd.isna(p0):
            p0 = price_at(start)
            if abs(units0) > 1e-9 and pd.notna(p0) and not (classes and classes <= {"Loan"}):
                out.no_history.append(k)                       # a loan (e.g. a mortgage) has no price anyway
        if abs(units0) <= 1e-9 * max(1.0, abs(units_now)):
            units0 = 0.0
        f0 = fx_on(ccy, start)
        v0 = units0 * p0 * f0 if units0 and pd.notna(p0) and pd.notna(f0) else 0.0
        if units0 and not v0:                                 # sold out, no price history: its traded price
            per, t_ccy = _traded_price(moved, mult)
            ft = fx_on(t_ccy, start) if t_ccy else np.nan
            v0 = units0 * per * ft if pd.notna(per) and pd.notna(ft) else 0.0
            if k not in out.no_history:
                out.no_history.append(k)

        flows = wflows = income = 0.0
        for r in mine:
            d, amt = r["trade_date"], _num(r["amount"])
            fx = fx_on(r["currency"], d) if amt else 1.0
            if r["tx_type"] in MOVES:
                q_today, split = today_q.get(id(r), (0.0, False))
                if split:
                    continue
                if amt:
                    f = -amt * fx                              # a purchase (negative amount) is money put in
                elif r["tx_type"] == "corporate_action":       # spin-off, stock dividend, exchange: no money
                    continue                                   # changes hands, so it's part of the return
                elif _expired(r):                              # an option closed at expiry for nothing: its
                    continue                                   # end is gain or loss (any settlement is cash)
                else:                                          # shares in or out with no money: at market value
                    p, fq = price_at(d), fx_on(ccy, d)
                    f = q_today * p * fq if pd.notna(p) and pd.notna(fq) else 0.0
                    if _is_reward(r, f):                       # staking reward: part of the return, not money in
                        continue
                flows += f
                wflows += f * weight(d)
            elif r["tx_type"] in INCOME and amt and pd.notna(fx) and (acct, r["currency"]) not in cash_keys:
                income += amt * fx                             # paid to cash we don't see: count it here
        out.start_value += v0
        out.end_value += v1
        out.flows += flows
        out.weighted_flows += wflows
        out.gain += v1 - v0 - flows + income
    return out


def illiquid_value(item_id, current: float, history: dict, flows: dict, when) -> float:
    """An illiquid holding's value (own currency) at `when`: the latest valuation on or before it; before
    the first one, what was paid in less what came back so far (0 before the first payment); with neither,
    the first known valuation (or today's)."""
    w = pd.Timestamp(when).date()
    h = history.get(item_id) or []
    past = [v for d, v in h if d <= w]
    if past:
        return past[-1]
    f = flows.get(item_id) or []
    if f:
        return max(0.0, -sum(a for d, a in f if d <= w))
    return h[0][1] if h else current


def with_illiquid(liquid: PeriodReturn, illiquid: pd.DataFrame, fx_on: Callable[[str, object], float],
                  history: dict = None, flows: dict = None, end=None) -> PeriodReturn:
    """Net worth: the liquid return plus the illiquid holdings. illiquid: item_id, currency, net_local
    (today's value), net (reporting currency). history: {item_id: [(date, value)] oldest first};
    flows: {item_id: [(date, amount)]}, paid in negative, money back positive. Without a history a holding
    keeps today's valuation and moves only with exchange rates. Money paid in is not a gain, money back is
    not a loss. end: the period's last day (today if not given)."""
    history, flows = history or {}, flows or {}
    out = PeriodReturn(start=liquid.start, gain=liquid.gain, start_value=liquid.start_value, flows=liquid.flows,
                       weighted_flows=liquid.weighted_flows, end_value=liquid.end_value,
                       no_history=list(liquid.no_history), short_history=list(liquid.short_history))
    if illiquid is None or illiquid.empty:
        return out
    end = pd.Timestamp(end).date() if end is not None else dt.date.today()
    start = pd.Timestamp(liquid.start).date()
    t_end = (end - start).days or 1
    for r in illiquid.to_dict("records"):
        iid, ccy, cur = r.get("item_id"), r["currency"], _num(r.get("net_local"))
        f0, f1 = fx_on(ccy, start), fx_on(ccy, end)
        if pd.isna(f0) or pd.isna(f1):
            continue
        v0 = illiquid_value(iid, cur, history, flows, start) * f0
        v1 = illiquid_value(iid, cur, history, flows, end) * f1
        put = wput = 0.0
        for d, a in flows.get(iid) or []:
            if start < d <= end:
                fd = fx_on(ccy, d)
                if pd.notna(fd):
                    put += -a * fd                              # paid in (negative amount) is money put in
                    wput += -a * fd * (end - d).days / t_end
        out.start_value += v0
        out.end_value += v1
        out.flows += put
        out.weighted_flows += wput
        out.gain += v1 - v0 - put
    return out


def lines_at(lines: pd.DataFrame, tx: pd.DataFrame, when: dt.date, today: dt.date,
             price_series: Callable[[str], tuple], fx_on: Callable[[str, object], float],
             as_of: Dict[str, dt.date] = None) -> pd.DataFrame:
    """The liquid holdings as they were at the close of `when`, rebuilt from today's (lines, as in
    liquid_return) by undoing the trades since: units − units moved, cash − every amount booked since.
    Valued at that day's close and exchange rate; a holding without a price then keeps today's price in
    its own currency. Same columns as lines."""
    as_of = as_of or {}
    cols = ["account", "instrument_key", "asset_class", "units", "quantity", "quote_ccy", "market_value"]
    if lines is None or lines.empty:
        return pd.DataFrame(columns=cols)
    lines = with_emptied_cash(lines, tx)
    accounts = set(lines["account"].astype(str))
    w = _window(tx, accounts, when, as_of, today)
    rows = []
    is_cash = lines["asset_class"].eq("Cash")
    booked = w.groupby(["account_name", "currency"])["amount"].sum().to_dict() if not w.empty else {}
    for r in lines[is_cash].to_dict("records"):
        amt = _num(r["quantity"]) - _num(booked.get((str(r["account"]), r["quote_ccy"]), 0.0))
        f = fx_on(r["quote_ccy"], when)
        rows.append(dict(account=r["account"], instrument_key=None, asset_class="Cash", units=amt, quantity=amt,
                         quote_ccy=r["quote_ccy"], market_value=amt * f if pd.notna(f) else np.nan))
    ws = w[w["instrument_key"].notna() & w["tx_type"].isin(MOVES)] if not w.empty else w
    now_g, ws_g = _by_holding(lines[~is_cash], "account"), _by_holding(ws, "account_name")
    for acct, k in sorted(set(now_g) | set(ws_g), key=lambda x: (x[0], str(x[1]))):
        now, moved = now_g.get((acct, k), []), ws_g.get((acct, k), [])
        units_now, v_now, ccy, mult, classes = _holding_now(now)
        mult = _mult(now, mult, k)
        units = units_now - sum(q for _, q, _ in _in_todays_terms(moved, units_now, mult))
        if abs(units) <= 1e-9 * max(1.0, abs(units_now)):
            continue
        s, s_ccy = price_series(k)
        ccy = ccy or s_ccy or (moved[0]["currency"] if moved else None)
        p = _on(s, when) if s is not None else np.nan
        if pd.isna(p) and units_now:
            f_now = fx_on(ccy, today)
            p = v_now / units_now / f_now if f_now else np.nan
        if pd.isna(p) and moved:
            per, t_ccy = _traded_price(moved, mult)
            if pd.notna(per):
                p, ccy = per, t_ccy
        f = fx_on(ccy, when)
        rows.append(dict(account=acct, instrument_key=k, asset_class=now[0]["asset_class"] if now else "Sold since",
                         units=units, quantity=units / mult, quote_ccy=ccy,
                         market_value=units * p * f if pd.notna(p) and pd.notna(f) else np.nan))
    return pd.DataFrame(rows, columns=cols)


def month_ends(today: dt.date, months: int = 36) -> list:
    """The last `months` month-ends before today, oldest first, plus the one before them (the start)."""
    m = pd.Timestamp(today).to_period("M")
    return [(m - i).start_time.date() - dt.timedelta(days=1) for i in range(months, -1, -1)]


def monthly_history(lines: pd.DataFrame, tx: pd.DataFrame, illiquid: pd.DataFrame, today: dt.date,
                    price_series, fx_on, as_of=None, history_from=None, months: int = 36,
                    ill_history: dict = None, ill_flows: dict = None) -> pd.DataFrame:
    """One row per month-end (and today): liquid, illiquid and net worth values; each month's gain and
    return (money put in or taken out is not a gain) on the liquid holdings and on net worth; and the money
    that came in or went out (the change in value that isn't gain)."""
    ends = month_ends(today, months)
    points = ends + [today]
    price_series, fx_on = memoized(price_series, fx_on)
    ill_history, ill_flows = ill_history or {}, ill_flows or {}
    snaps = {d: (lines_at(lines, tx, d, today, price_series, fx_on, as_of) if d != today else lines)
             for d in points}
    rows = []
    for i, d in enumerate(points):
        liq = float(snaps[d]["market_value"].fillna(0).sum())
        ill = 0.0
        for r in illiquid.to_dict("records") if illiquid is not None and not illiquid.empty else []:
            f = fx_on(r["currency"], d)
            if pd.notna(f):
                ill += illiquid_value(r.get("item_id"), _num(r.get("net_local")), ill_history, ill_flows, d) * f
        row = dict(date=d, liquid=liq, illiquid=ill, net_worth=liq + ill, liquid_return=np.nan,
                   net_worth_return=np.nan, liquid_gain=np.nan, net_worth_gain=np.nan,
                   liquid_flows=np.nan, net_worth_flows=np.nan)
        if i:
            prev = rows[-1]
            r = liquid_return(snaps[d], tx, points[i - 1], d, price_series, fx_on, as_of, history_from)
            n = with_illiquid(r, illiquid, fx_on, ill_history, ill_flows, end=d)
            row.update(liquid_return=r.pct, liquid_gain=r.gain, net_worth_return=n.pct, net_worth_gain=n.gain,
                       liquid_flows=liq - prev["liquid"] - r.gain,
                       net_worth_flows=row["net_worth"] - prev["net_worth"] - n.gain)
        rows.append(row)
    return pd.DataFrame(rows)


def chained(returns) -> Optional[float]:
    """Compound a run of period returns; None if any is missing."""
    r = [x for x in returns]
    if not r or any(x is None or pd.isna(x) for x in r):
        return None
    return float(np.prod([1 + x for x in r]) - 1)
