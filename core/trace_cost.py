"""Fill in the cost of holdings whose statement couldn't give one, by following the shares through all of
your accounts: moves between your own accounts, ticker changes and share exchanges keep the cost; shares
received for nothing (staking rewards, bonus shares, splits) add units at no cost. Average-cost method,
in the currency the shares were bought in. Holdings never bought for cash keep no cost."""
from __future__ import annotations

from collections import defaultdict

import pandas as pd

EPS = 1e-9


def _prepare(tx: pd.DataFrame) -> pd.DataFrame:
    """Share movements only, oldest first, with same-line corporate-action legs on one day netted."""
    t = tx[tx["instrument_key"].notna() & tx["quantity"].notna()
           & tx["tx_type"].isin(["buy", "sell", "transfer_in", "transfer_out", "corporate_action"])].copy()
    if t.empty:
        return t
    t["trade_date"] = pd.to_datetime(t["trade_date"])
    ca_rows = t["tx_type"] == "corporate_action"
    if ca_rows.any():                       # a ticker change shows as -N and +N of the same line: it cancels out
        ca_net = (t[ca_rows].groupby(["trade_date", "account_id", "instrument_key"], as_index=False)
                  .agg(quantity=("quantity", "sum"), currency=("currency", "first"), amount=("amount", "sum")))
        ca_net = ca_net[ca_net["quantity"].abs() > 1e-9].assign(tx_type="corporate_action")
        t = pd.concat([t[~ca_rows], ca_net], ignore_index=True)
    return t.sort_values(["trade_date", "quantity"], kind="stable").reset_index(drop=True)  # outflows first on a day


def _exchanges(t: pd.DataFrame) -> dict:
    """Same-day share exchanges in one account (old line out, new line in, same number of shares):
    {row of the inflow leg: old instrument, row of the outflow leg: None}."""
    ca = t[t["tx_type"] == "corporate_action"]
    exch = {}
    for (d, acc), g in ca.groupby(["trade_date", "account_id"]):
        outs = g[g["quantity"] < 0]
        ins = g[g["quantity"] > 0]
        for o in outs.itertuples():
            m = ins[(ins["instrument_key"] != o.instrument_key) & ((ins["quantity"] + o.quantity).abs() < 1e-6)]
            if len(m):
                exch[m.index[0]] = o.instrument_key
                exch[o.Index] = None                                      # handled by its inflow leg
    return exch


def renames(tx: pd.DataFrame) -> dict:
    """{old instrument: the instrument it was exchanged into}, following chains to the latest one."""
    if tx is None or tx.empty:
        return {}
    t = _prepare(tx)
    if t.empty:
        return {}
    out = {old: t.at[i, "instrument_key"] for i, old in _exchanges(t).items() if old is not None}
    for k in list(out):
        seen, n = {k}, out[k]
        while n in out and n not in seen:
            seen.add(n)
            n = out[n]
        out[k] = n
    return out


def _pools(tx: pd.DataFrame, target: dict = None, fx=None, external: dict = None):
    """Per instrument: (units, cost, currency, bought) after all transactions, across all accounts.
    target: {instrument: currency} to keep the cost in; fx(amount, from_ccy, to_ccy, date) → amount or None
    converts a buy made in another currency at that day's rate. external: a dict to fill with
    {instrument: units transferred in from outside your accounts} (no matching move out)."""
    target = target or {}
    t = _prepare(tx)
    if t.empty:
        return {}
    units, cost = defaultdict(float), defaultdict(float)
    held = defaultdict(float)                                             # (key, account) → units
    limbo = defaultdict(float)                                            # key → units sent out, not yet back in
    ccy, bought, mixed = {}, set(), set()

    exch = _exchanges(t)

    for r in t.itertuples():
        k, q, acc = r.instrument_key, float(r.quantity), r.account_id
        if r.tx_type == "buy" and q > 0:
            c = -float(r.amount or 0.0)
            if c > 0:
                want = ccy.setdefault(k, target.get(k) or r.currency)
                if r.currency != want:
                    c = fx(c, r.currency, want, r.trade_date.date()) if fx else None
                    if c is None:
                        mixed.add(k)
                        c = 0.0
                cost[k] += c
                bought.add(k)
            units[k] += q
            held[(k, acc)] += q
        elif r.tx_type == "sell" or (q < 0 and r.tx_type == "transfer_out"):
            q = abs(q)
            if units[k] > EPS:
                if r.tx_type == "sell":
                    cost[k] -= cost[k] * min(q, units[k]) / units[k]
                    units[k] = max(units[k] - q, 0.0)
                else:
                    limbo[k] += q
            held[(k, acc)] -= q
        elif r.Index in exch:
            old = exch[r.Index]
            if old is None:
                continue
            if units[old] > EPS:                                          # carry the old line's cost across
                part = min(q, units[old]) / units[old]
                moved = cost[old] * part
                cost[old] -= moved
                units[old] -= min(q, units[old])
                cost[k] += moved
                if old in ccy:
                    ccy.setdefault(k, ccy[old])
                if old in bought:
                    bought.add(k)
            units[k] += q
            held[(k, acc)] += q
        elif q > 0:                                                       # shares arrived without a cash cost
            elsewhere = limbo[k] + sum(v for (kk, a), v in held.items() if kk == k and a != acc and v > EPS)
            if elsewhere >= q - 1e-6:                                     # a move from another of your accounts
                take = min(limbo[k], q)
                limbo[k] -= take
                rest = q - take
                for (kk, a), v in list(held.items()):
                    if rest <= EPS:
                        break
                    if kk == k and a != acc and v > EPS:
                        d = min(v, rest)
                        held[(kk, a)] -= d
                        rest -= d
            else:                                                         # received for nothing
                units[k] += q
                if external is not None and r.tx_type == "transfer_in":
                    external[k] = external.get(k, 0.0) + q
            held[(k, acc)] += q
        elif q < 0:                                                       # unpaired corporate action out
            q = abs(q)
            if units[k] - q <= EPS:                                       # all gone (e.g. worthless)
                units[k], cost[k] = 0.0, 0.0
            else:                                                         # reverse split: cost stays
                units[k] -= q
            held[(k, acc)] -= q
    return {k: (units[k], cost[k], ccy.get(k), k in bought) for k in units if k not in mixed}


def fill_missing_costs(positions: pd.DataFrame, tx: pd.DataFrame, fx=None) -> pd.DataFrame:
    """Positions with cost_basis filled where it was empty and can be traced. Adds 'cost_traced' (True where filled)."""
    if positions is None or positions.empty or tx is None or tx.empty:
        return positions
    out = positions.copy()
    out["cost_traced"] = False
    need = out["cost_basis"].isna() & out["quantity"].fillna(0).gt(0) & out["instrument_key"].notna()
    if not need.any():
        return out
    target = {out.at[i, "instrument_key"]: out.at[i, "currency"] for i in out.index[need]
              if "currency" in out and pd.notna(out.at[i, "currency"])}
    pools = _pools(tx, target, fx)
    for i in out.index[need]:
        p = pools.get(out.at[i, "instrument_key"])
        if not p:
            continue
        units, cost, ccy, bought = p
        if not bought or units <= EPS or cost <= 0:
            continue
        if ccy and "currency" in out and pd.notna(out.at[i, "currency"]) and out.at[i, "currency"] != ccy:
            continue
        out.at[i, "cost_basis"] = cost / units * float(out.at[i, "quantity"])
        out.at[i, "cost_traced"] = True
    return out
