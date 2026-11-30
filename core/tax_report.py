"""Builds the UK tax-year report from stored data (pure; FX rates passed in)."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List

import pandas as pd

from core.automap import option_parts
from core.tax import Disposal, Trade, match_security, summarise, tax_year, to_gbp

INCOME_TYPES = {"dividend": "Dividends", "withholding_tax": "Foreign tax withheld", "interest": "Interest"}


@dataclass
class TaxReport:
    disposals: List[Disposal] = field(default_factory=list)
    pools: Dict[str, tuple] = field(default_factory=dict)          # security -> (qty, cost)
    years: dict = field(default_factory=dict)                       # tax year -> YearSummary
    income: pd.DataFrame = field(default_factory=pd.DataFrame)      # tax_year, kind, currency, amount_ccy, gbp
    notes: List[str] = field(default_factory=list)
    names: Dict[str, str] = field(default_factory=dict)
    transfers_needing_cost: List[str] = field(default_factory=list)


def _d(x) -> date:
    return pd.Timestamp(x).date()


def build(transactions: pd.DataFrame, positions: pd.DataFrame, lots: pd.DataFrame,
          wrappers: pd.DataFrame, rates: Dict[str, pd.Series]) -> TaxReport:
    rep = TaxReport()
    tx = transactions.copy() if not transactions.empty else pd.DataFrame(
        columns=["account_id", "trade_date", "tx_type", "instrument_key", "quantity", "amount", "currency", "symbol"])

    # leave out ISA / SIPP / exempt accounts
    if not wrappers.empty:
        exempt = set(wrappers.loc[wrappers["wrapper"] != "taxable", "account_id"])
        if exempt:
            rep.notes.append(f"{len(exempt)} account(s) marked ISA/SIPP/exempt are excluded.")
            tx = tx[~tx["account_id"].isin(exempt)]
            if not positions.empty:
                positions = positions[~positions["account_id"].isin(exempt)]

    missing_fx = set()

    def gbp(amount, ccy, on):
        v = to_gbp(amount, ccy, on, rates)
        if v is None:
            missing_fx.add(ccy)
        return v

    # ---- trades per security
    trades = tx[tx["tx_type"].isin(["buy", "sell"])]
    unlinked = trades[trades["instrument_key"].isna() | trades["quantity"].isna()]
    if len(unlinked):
        rep.notes.append(f"{len(unlinked)} trade(s) aren't linked to a security yet (e.g. from the Saxo PDF) and "
                         "are left out of gains — add the Saxo trades export to link them.")
    trades = trades.drop(unlinked.index)
    options = trades[trades["instrument_key"].map(lambda k: option_parts(k) is not None)]
    if len(options):
        rep.notes.append(f"{len(options)} option trade(s) are not included yet (options have their own rules).")
    trades = trades.drop(options.index)

    acq: Dict[str, List[Trade]] = defaultdict(list)
    disp: Dict[str, List[Trade]] = defaultdict(list)
    for r in trades.itertuples():
        d = _d(r.trade_date)
        v = gbp(abs(r.amount), r.currency, d)
        if v is None:
            continue
        ref = str(getattr(r, "description", "") or "")[:40]
        if r.quantity > 0:
            acq[r.instrument_key].append(Trade(d, abs(r.quantity), v, ref))
        else:
            disp[r.instrument_key].append(Trade(d, abs(r.quantity), v, ref))
        if isinstance(getattr(r, "symbol", None), str):
            rep.names.setdefault(r.instrument_key, r.symbol)

    # ---- transfers in (quantity known from the statement; cost comes from an opening lot)
    xfers = tx[(tx["tx_type"] == "transfer_in") & tx["instrument_key"].notna()]
    xfer_qty = xfers.groupby("instrument_key")["quantity"].sum().to_dict() if not xfers.empty else {}
    xfer_name = {r.instrument_key: (r.symbol or r.instrument_key) for r in xfers.itertuples()} if not xfers.empty else {}

    # ---- opening lots (e.g. rebased 5 Apr 2017 values of transferred holdings)
    held = positions.groupby("instrument_key")["quantity"].sum().to_dict() if not positions.empty else {}
    if not positions.empty:
        for r in positions.drop_duplicates("instrument_key").itertuples():
            rep.names.setdefault(r.instrument_key, r.description or r.symbol)
    if not lots.empty:
        for r in lots.itertuples():
            if not isinstance(r.instrument_key, str) or not r.instrument_key:
                rep.notes.append(f"Opening lot '{r.description}' isn't linked to a security yet.")
                continue
            q = r.quantity if pd.notna(r.quantity) and r.quantity else None
            if q is None and xfer_qty.get(r.instrument_key):   # quantity of the transfer in
                q = float(xfer_qty[r.instrument_key])
            if q is None:   # infer: later sales + still held - bought in the statements
                sold = sum(t.qty for t in disp.get(r.instrument_key, []))
                bought = sum(t.qty for t in acq.get(r.instrument_key, []))
                q = sold + (held.get(r.instrument_key) or 0) - bought
                if q <= 0:
                    rep.notes.append(f"Couldn't infer the quantity of opening lot '{r.description}'.")
                    continue
            label = f"opening lot ({'rebased ' if r.basis == 'rebased' else ''}{_d(r.lot_date):%d %b %Y})"
            acq[r.instrument_key].append(Trade(_d(r.lot_date), float(q), float(r.gbp_cost), label))
            rep.names.setdefault(r.instrument_key, r.description)

    lot_keys = set(lots["instrument_key"].dropna()) if not lots.empty else set()
    needed = [xfer_name[k] for k in xfer_qty if k not in lot_keys]
    if needed:
        rep.notes.append(f"{len(needed)} transfer(s) in have no cost yet (add an opening lot): "
                         + ", ".join(str(n) for n in sorted(needed)[:12]) + ("…" if len(needed) > 12 else ""))
    rep.transfers_needing_cost = needed

    for sec in sorted(set(acq) | set(disp)):
        res, pool = match_security(sec, acq.get(sec, []), disp.get(sec, []))
        rep.disposals.extend(res)
        rep.pools[sec] = (pool.qty, pool.cost)
        for d in res:
            if d.unmatched_qty:
                rep.notes.append(f"{rep.names.get(sec, sec)}: {d.unmatched_qty:g} sold on {d.date:%d %b %Y} with no "
                                 "known acquisition — cost missing (add an opening lot).")
    rep.disposals.sort(key=lambda d: (d.date, d.security))
    rep.years = summarise(rep.disposals)

    # ---- income
    inc = tx[tx["tx_type"].isin(INCOME_TYPES)]
    rows = []
    for r in inc.itertuples():
        d = _d(r.trade_date)
        v = gbp(r.amount, r.currency, d)
        rows.append({"tax_year": tax_year(d), "kind": INCOME_TYPES[r.tx_type], "currency": r.currency,
                     "amount_ccy": r.amount, "gbp": v})
    rep.income = pd.DataFrame(rows, columns=["tax_year", "kind", "currency", "amount_ccy", "gbp"])
    if missing_fx:
        rep.notes.append(f"No GBP rate for {', '.join(sorted(missing_fx))} on some dates; those rows are left out.")
    return rep
