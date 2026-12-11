"""Recognise holdings moving between your own accounts.

1. A transfer out and a transfer in of the same security and quantity within
   7 days (different accounts) are the same shares moving.
2. A transfer in that matches what another account still showed at its last
   statement date (same security and quantity, that statement ending on or after
   the transfer) is a holding moving out of an account whose export doesn't show
   the transfer out (e.g. an account that was closed).
Neither is a sale or a purchase: for tax the original purchase cost carries over,
and the old account's holding should no longer be counted.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Set, Tuple

import pandas as pd


def pair_transfers(tx: pd.DataFrame, positions: pd.DataFrame) -> Tuple[Set, Set, Set]:
    """Returns (indices of paired transfer_in rows, indices of paired transfer_out rows,
    {(account_id, instrument_key)} of holdings that moved out of their account)."""
    if tx.empty:
        return set(), set(), set()
    xin = tx[(tx["tx_type"] == "transfer_in") & tx["instrument_key"].notna()]
    xout = tx[(tx["tx_type"] == "transfer_out") & tx["instrument_key"].notna()]
    paired_in, paired_out, moved = set(), set(), set()
    outs = defaultdict(list)                     # security → [(row, account, quantity, date)] in table order
    for idx, k, a, q, d in zip(xout.index, xout["instrument_key"], xout["account_id"], xout["quantity"],
                               pd.to_datetime(xout["trade_date"])):
        outs[k].append((idx, a, abs(q or 0), d))
    ins = list(zip(xin.index, xin["instrument_key"], xin["account_id"],
                   [abs(q or 0) for q in xin["quantity"]], pd.to_datetime(xin["trade_date"])))
    for idx, k, a, q, d in ins:
        for o_idx, o_acc, o_q, o_d in outs.get(k, ()):
            if o_idx in paired_out or o_acc == a:
                continue
            if abs(o_q - q) < 1e-6 and abs((o_d - d).days) <= 7:
                paired_in.add(idx)
                paired_out.add(o_idx)
                break
    if positions is not None and not positions.empty and any(idx not in paired_in for idx, *_ in ins):
        held = defaultdict(list)                 # security → [(account, quantity, statement date)] in table order
        for k, a, q, d in zip(positions["instrument_key"], positions["account_id"], positions["quantity"],
                              pd.to_datetime(positions["as_of"])):
            held[k].append((a, q, d))
        for idx, k, a, q, d in ins:
            if idx in paired_in:
                continue
            for p_acc, p_q, p_d in held.get(k, ()):
                if p_acc != a and p_q is not None and abs(p_q - q) < 1e-6 and p_d >= d \
                        and (p_acc, k) not in moved:
                    paired_in.add(idx)
                    moved.add((int(p_acc), k))
                    break
    return paired_in, paired_out, moved


def drop_moved(positions: pd.DataFrame, tx: pd.DataFrame) -> pd.DataFrame:
    """Current positions without holdings that have since moved to another of your accounts."""
    if positions.empty or tx.empty:
        return positions
    _, _, moved = pair_transfers(tx, positions)
    if not moved:
        return positions
    keep = [(a, k) not in moved for a, k in zip(positions["account_id"], positions["instrument_key"])]
    return positions[keep]


def _positions_net_of_moves(engine):
    """Current positions, without holdings that later moved to another of your accounts.
    Kept in memory until something is written (see db._cached): the pairing is slow."""
    from core import db
    from core.trace_cost import fill_missing_costs
    tx = db.all_transactions(engine)
    return fill_missing_costs(drop_moved(db.current_positions(engine), tx), tx, fx=_historic_fx(tx))


FX_START = "2010-01-01"


def fx_rate_args(tx, extra=()):
    """(currencies, start) for prices.gbp_rates: every currency traded plus the reporting currencies, from a
    fixed early date, so all callers share one download."""
    from core.state import REPORTING_CURRENCIES
    ccys = set(tx["currency"].dropna()) if tx is not None and len(tx) else set()
    start = FX_START
    if tx is not None and len(tx):
        first = pd.to_datetime(tx["trade_date"]).min() - pd.Timedelta(days=10)
        start = min(start, str(first.date()))
    return tuple(sorted((ccys | set(REPORTING_CURRENCIES) | set(extra)) - {"GBP"})), start


def warm_fx(engine) -> None:
    """Download the exchange rates the cost tracing and IRR need (cached), e.g. while other data loads."""
    from core import db, prices
    prices.gbp_rates(*fx_rate_args(db.all_transactions(engine)))


def _historic_fx(tx, extra=()):
    """fx(amount, from, to, date) at that day's Yahoo rate (via GBP); rates are fetched only if needed.
    extra: more currencies to convert into (e.g. the reporting currency)."""
    rates = {}

    def fx(amount, f, t, on):
        from core import prices
        from core.tax import to_gbp
        if not rates:
            ccys, start = fx_rate_args(tx, extra)
            try:
                rates.update(prices.gbp_rates(ccys, start) or {"_": None})
            except Exception:
                rates["_"] = None
        a, one = to_gbp(amount, f, on, rates), to_gbp(1.0, t, on, rates)
        return a / one if a is not None and one else None
    return fx


def positions_net_of_moves(engine):
    from core import db
    global _net_cached
    try:
        return _net_cached(engine)
    except NameError:
        _net_cached = db._cached(_positions_net_of_moves)
        return _net_cached(engine)
