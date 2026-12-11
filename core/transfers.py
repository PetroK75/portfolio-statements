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
    for i in xin.itertuples():
        for o in xout.itertuples():
            if o.Index in paired_out or o.instrument_key != i.instrument_key or o.account_id == i.account_id:
                continue
            if abs(abs(o.quantity or 0) - abs(i.quantity or 0)) < 1e-6 and \
                    abs((pd.Timestamp(o.trade_date) - pd.Timestamp(i.trade_date)).days) <= 7:
                paired_in.add(i.Index)
                paired_out.add(o.Index)
                break
    if positions is not None and not positions.empty:
        for i in xin.itertuples():
            if i.Index in paired_in:
                continue
            m = positions[(positions["instrument_key"] == i.instrument_key)
                          & (positions["account_id"] != i.account_id)
                          & ((positions["quantity"] - abs(i.quantity or 0)).abs() < 1e-6)
                          & (pd.to_datetime(positions["as_of"]) >= pd.Timestamp(i.trade_date))]
            m = m[[(a, k) not in moved for a, k in zip(m["account_id"], m["instrument_key"])]]
            if not m.empty:
                paired_in.add(i.Index)
                moved.add((int(m.iloc[0]["account_id"]), i.instrument_key))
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


def _historic_fx(tx, extra=()):
    """fx(amount, from, to, date) at that day's Yahoo rate (via GBP); rates are fetched only if needed.
    extra: more currencies to convert into (e.g. the reporting currency)."""
    rates = {}

    def fx(amount, f, t, on):
        from core import prices
        from core.tax import to_gbp
        if not rates:
            ccys = tuple(sorted((set(tx["currency"].dropna()) | set(extra)) - {"GBP"}))
            start = str(pd.to_datetime(tx["trade_date"]).min().date() - pd.Timedelta(days=10)) if len(tx) else "2017-01-01"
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
