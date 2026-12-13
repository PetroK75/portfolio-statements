"""Builds the UK tax-year report from stored data (pure; FX rates passed in)."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List

import pandas as pd

from core.automap import option_parts
from core.tax import (Disposal, MatchPart, OptionFlow, Trade, YearSummary, gbp_rate, losses_carried_forward,
                      match_options, match_security, summarise, tax_year, to_gbp)

GILT = __import__("re").compile(r"\bTREASURY\b.*\bGILT\b", __import__("re").I)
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
    pool_history: Dict[str, List[dict]] = field(default_factory=dict)   # security -> S104 events
    losses: Dict[str, dict] = field(default_factory=dict)               # tax year -> carry-forward working
    options: pd.DataFrame = field(default_factory=pd.DataFrame)         # every option cash flow
    option_closes: pd.DataFrame = field(default_factory=pd.DataFrame)   # matched results (recognised on close)
    options_open: pd.DataFrame = field(default_factory=pd.DataFrame)    # still-open option positions
    option_years: Dict[str, dict] = field(default_factory=dict)         # tax year -> gains/losses/net
    commissions: pd.DataFrame = field(default_factory=pd.DataFrame)     # payments labelled 'commission', in £
    commission_years: Dict[str, float] = field(default_factory=dict)    # tax year -> total (negative = cost)
    totals: dict = field(default_factory=dict)                          # tax year -> shares + options YearSummary
    company: pd.DataFrame = field(default_factory=pd.DataFrame)         # sales to a company you control
    company_years: Dict[str, dict] = field(default_factory=dict)        # tax year -> connected-sale working


def _d(x) -> date:
    return pd.Timestamp(x).date()


def build(transactions: pd.DataFrame, positions: pd.DataFrame, lots: pd.DataFrame,
          wrappers: pd.DataFrame, rates: Dict[str, pd.Series], commissions: pd.DataFrame = None,
          company_sales: pd.DataFrame = None, company_accounts: set = None) -> TaxReport:
    """commissions: payments you've categorised 'commission' (account_id, trade_date, currency,
    amount, label, account_name); set against capital gains in the tax year they were paid.
    company_sales: assets you sold to a company you control (see db.company_sales). They're connected-person
    disposals: a loss on one is only set against gains on sales to the same company.
    company_accounts: ids of accounts a company owns; left out (the company pays corporation tax)."""
    rep = TaxReport()
    tx = transactions.copy() if not transactions.empty else pd.DataFrame(
        columns=["account_id", "trade_date", "tx_type", "instrument_key", "quantity", "amount", "currency", "symbol"])
    if "description" not in tx.columns:
        tx["description"] = ""

    # leave out ISA / SIPP / exempt accounts
    if not wrappers.empty:
        exempt = set(wrappers.loc[wrappers["wrapper"] != "taxable", "account_id"])
        if exempt:
            rep.notes.append(f"{len(exempt)} account(s) marked ISA/SIPP/exempt are excluded.")
            tx = tx[~tx["account_id"].isin(exempt)]
            if commissions is not None and not commissions.empty:
                commissions = commissions[~commissions["account_id"].isin(exempt)]
            if not positions.empty:
                positions = positions[~positions["account_id"].isin(exempt)]

    # leave out accounts a company you own holds
    if company_accounts:
        own = set(company_accounts) & set(tx["account_id"]) | (set(company_accounts) & set(positions["account_id"])
                                                              if not positions.empty else set())
        if own:
            rep.notes.append(f"{len(own)} account(s) owned by your company are excluded (corporation tax, not yours).")
            tx = tx[~tx["account_id"].isin(own)]
            if commissions is not None and not commissions.empty:
                commissions = commissions[~commissions["account_id"].isin(own)]
            if not positions.empty:
                positions = positions[~positions["account_id"].isin(own)]

    # assets sold to your company: a security in your statements is disposed of on the sale date at the agreed
    # price, and what happens to it afterwards (e.g. a takeover paid into your account) is the company's
    linked, unlinked_sales = {}, []
    for r in (company_sales.itertuples() if company_sales is not None and not company_sales.empty else []):
        key = r.instrument_key if isinstance(r.instrument_key, str) and r.instrument_key.strip() else None
        if key:
            linked.setdefault(key, (_d(r.sold_on), float(r.proceeds_gbp), str(r.company), str(r.asset)))
        else:
            unlinked_sales.append(r)
    if linked and not tx.empty:
        later = [(k in linked and pd.notna(d) and _d(d) > linked[k][0])
                 for k, d in zip(tx["instrument_key"], tx["trade_date"])]
        later = pd.Series(later, index=tx.index, dtype=bool)
        if later.any():
            rep.notes.append(f"{int(later.sum())} transaction(s) after a sale to your company are the company's and "
                             "are left out (e.g. a takeover paid into your account).")
            tx = tx[~later]

    missing_fx = set()

    def gbp(amount, ccy, on):
        v = to_gbp(amount, ccy, on, rates)
        if v is None:
            missing_fx.add(ccy)
        return v

    # ---- trades per security
    trades = tx[tx["tx_type"].isin(["buy", "sell"])]
    is_opt = trades["instrument_key"].map(lambda k: isinstance(k, str) and (k.startswith("Saxo:OPTION")
                                                                           or option_parts(k) is not None))
    is_opt = is_opt.astype(bool).values if len(trades) else []
    options = trades.loc[is_opt] if len(trades) else trades
    trades = trades.loc[~is_opt] if len(trades) else trades
    # UK gilts are exempt from capital gains tax (their interest is income)
    gilt = trades["instrument_key"].map(lambda k: isinstance(k, str) and bool(GILT.search(k))).astype(bool).values \
        if len(trades) else []
    if len(trades) and gilt.any():
        rep.notes.append(f"{int(gilt.sum())} gilt trade(s) left out of capital gains: UK gilts are exempt from "
                         "capital gains tax (the interest they pay is shown under income).")
        trades = trades.loc[~gilt]
    # cash takeovers: the whole holding is disposed of; quantity filled in below once acquisitions are known
    tko = trades[(trades["tx_type"] == "sell") & trades["quantity"].isna()
                 & trades["description"].astype(str).str.startswith("Takeover")] if len(trades) else trades
    trades = trades.drop(tko.index) if len(tko) else trades
    unlinked = trades[trades["instrument_key"].isna() | trades["quantity"].isna()]
    if len(unlinked):
        rep.notes.append(f"{len(unlinked)} share trade(s) couldn't be linked to a security and are left out of "
                         "gains — tell Claude which securities are affected.")
    trades = trades.drop(unlinked.index)
    # options: matched open -> close per contract; result recognised on the closing date
    orows, flows = [], []
    for r in options.itertuples():
        d = _d(r.trade_date)
        v = gbp(r.amount or 0.0, r.currency, d) if r.amount else 0.0
        contract = (r.symbol if isinstance(getattr(r, "symbol", None), str) else "") or str(getattr(r, "description", ""))[:40]
        fx = gbp_rate(r.currency, d, rates)
        if r.amount and abs(r.amount) >= 0.005:
            orows.append({"tax_year": tax_year(d), "date": d, "contract": contract,
                          "description": str(getattr(r, "description", "") or "")[:90], "currency": r.currency,
                          "amount (ccy)": r.amount, "rate GBP/ccy": fx, "gbp": v})
        if pd.notna(r.quantity) and r.quantity:
            flows.append(OptionFlow(d, contract, float(r.quantity), v or 0.0, r.currency or "GBP",
                                    float(r.amount or 0.0), fx, str(getattr(r, "description", "") or "")[:40]))
    rep.options = pd.DataFrame(orows, columns=["tax_year", "date", "contract", "description", "currency",
                                               "amount (ccy)", "rate GBP/ccy", "gbp"])
    closes, still_open = match_options(flows)
    rep.option_closes = pd.DataFrame(closes)
    rep.options_open = pd.DataFrame(still_open)
    if not rep.option_closes.empty:
        for yr, g in rep.option_closes.groupby("tax_year"):
            gains = float(g.loc[g["gain/loss £"] > 0, "gain/loss £"].sum())
            losses = float(g.loc[g["gain/loss £"] < 0, "gain/loss £"].sum())
            rep.option_years[yr] = {"flows": len(g), "gains": gains, "losses": losses, "net": gains + losses}

    acq: Dict[str, List[Trade]] = defaultdict(list)
    disp: Dict[str, List[Trade]] = defaultdict(list)
    for r in trades.itertuples():
        d = _d(r.trade_date)
        v = gbp(abs(r.amount), r.currency, d)
        if v is None:
            continue
        ref = str(getattr(r, "description", "") or "")[:40]
        tr = Trade(d, abs(r.quantity), v, ref, ccy=r.currency or "GBP", amount_ccy=abs(r.amount),
                   fx=gbp_rate(r.currency, d, rates))
        (acq if r.quantity > 0 else disp)[r.instrument_key].append(tr)
        if isinstance(getattr(r, "symbol", None), str):
            rep.names.setdefault(r.instrument_key, r.symbol)

    # ---- moves between your own accounts (see core/transfers.py): no sale, no purchase;
    # the Section 104 pool covers all your accounts, so the original purchase cost carries over.
    from core.transfers import pair_transfers
    paired_in, paired_out, moved = pair_transfers(tx, positions)
    if paired_in:
        rep.notes.append(f"{len(paired_in)} move(s) between your own accounts recognised — no sale or purchase; "
                         "the original purchase cost carries over.")
    xin = tx[(tx["tx_type"] == "transfer_in") & tx["instrument_key"].notna()]
    xout = tx[(tx["tx_type"] == "transfer_out") & tx["instrument_key"].notna()]
    unpaired_out = xout.drop(index=[i for i in paired_out if i in xout.index])
    if not unpaired_out.empty:
        is_opt = unpaired_out["instrument_key"].map(lambda k: str(k).startswith("Saxo:OPTION")).astype(bool)
        # tiny crypto withdrawals (< 0.01 units) are staking/network dust adjustments, not transfers
        dust = (unpaired_out["description"].astype(str).str.startswith("Crypto Withdrawal")
                & (pd.to_numeric(unpaired_out["quantity"], errors="coerce").abs() < 0.01)).astype(bool)
        unpaired_out = unpaired_out.loc[~(is_opt | dust).values]
    if len(unpaired_out):
        rep.notes.append(f"{len(unpaired_out)} transfer(s) out with no matching transfer in — shares that left "
                         "the accounts in the app (not treated as a sale).")
    xin = xin.drop(index=[i for i in paired_in if i in xin.index])
    # staking: crypto credits that aren't a move are zero-cost acquisitions (your chosen treatment)
    staking = xin.loc[xin["description"].astype(str).str.startswith("Crypto Deposit").astype(bool).values] \
        if len(xin) else xin
    for r in staking.itertuples():
        acq[r.instrument_key].append(Trade(_d(r.trade_date), float(r.quantity), 0.0, "staking (zero cost, as chosen)",
                                           ccy=r.currency or "GBP", amount_ccy=0.0, fx=None))
        rep.names.setdefault(r.instrument_key, r.symbol)
    if len(staking):
        rep.notes.append(f"{len(staking)} crypto credit(s) treated as staking: acquired at zero cost, taxed on "
                         "disposal (your chosen treatment; HMRC usually treats staking as income when received).")
    xin = xin.drop(index=staking.index)

    # ---- corporate actions (renames, exchanges, splits, rights, stock dividends, spin-offs)
    _corporate_actions(tx, acq, disp, rep)

    # ---- transfers in (quantity known from the statement; cost comes from an opening lot)
    xfers = xin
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
            if q is None and ((len(tko) and r.instrument_key in set(tko["instrument_key"])) or r.instrument_key in linked):
                q = 1.0     # a cash takeover or a sale of the whole holding: the share count doesn't matter
            if q is None:   # infer: later sales + still held - bought in the statements
                sold = sum(t.qty for t in disp.get(r.instrument_key, []))
                bought = sum(t.qty for t in acq.get(r.instrument_key, []))
                q = sold + (held.get(r.instrument_key) or 0) - bought
                if q <= 0:
                    rep.notes.append(f"Couldn't infer the quantity of opening lot '{r.description}'.")
                    continue
            label = f"opening lot ({ {'rebased': 'rebased ', 'inherited': 'inherited '}.get(r.basis, '')}{_d(r.lot_date):%d %b %Y})"
            from core.lots import gbp_used
            gcost, how = gbp_used(r._asdict(), lambda c, d: gbp_rate(c, d, rates))
            if gcost is None:
                rep.notes.append(f"Opening lot '{r.description}' has no usable cost ({how}).")
                continue
            ccy_l = getattr(r, "currency", None) if isinstance(getattr(r, "currency", None), str) else None
            fixed = how == "fixed GBP" or not ccy_l or ccy_l.upper() == "GBP"
            amt_ccy = float(r.cost_ccy) if not fixed else gcost
            acq[r.instrument_key].append(Trade(_d(r.lot_date), float(q), gcost, label,
                                               ccy=(ccy_l.upper() if not fixed else "GBP"), amount_ccy=amt_ccy,
                                               fx=(gcost / amt_ccy if amt_ccy else None)))
            rep.names.setdefault(r.instrument_key, r.description)

    for r in tko.itertuples():
        d = _d(r.trade_date)
        q = sum(t.qty for t in acq.get(r.instrument_key, []) if t.date <= d) \
            - sum(t.qty for t in disp.get(r.instrument_key, []) if t.date <= d)
        v = gbp(abs(r.amount), r.currency, d)
        rep.names.setdefault(r.instrument_key, r.symbol)
        if q <= 1e-9 or v is None:
            rep.notes.append(f"{r.symbol}: takeover payment on {d:%d %b %Y} but no shares known before it — add an "
                             "opening lot (date, cost, quantity) for them.")
            continue
        disp[r.instrument_key].append(Trade(d, q, v, "takeover (whole holding)", ccy=r.currency or "GBP",
                                            amount_ccy=abs(r.amount), fx=gbp_rate(r.currency, d, rates)))

    for key, (d, proceeds, company, asset) in linked.items():
        q = sum(t.qty for t in acq.get(key, []) if t.date <= d) - sum(t.qty for t in disp.get(key, []) if t.date <= d)
        rep.names.setdefault(key, asset)
        if q <= 1e-9:
            rep.notes.append(f"{asset}: sold to {company} on {d:%d %b %Y} but no shares known before it — add an "
                             "opening lot (date, cost) for them.")
            continue
        disp[key].append(Trade(d, q, proceeds, f"sale to {company}", ccy="GBP", amount_ccy=proceeds, fx=1.0))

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
        rep.pool_history[sec] = pool.history
        for d in res:
            if d.unmatched_qty:
                rep.notes.append(f"{rep.names.get(sec, sec)}: {d.unmatched_qty:g} sold on {d.date:%d %b %Y} with no "
                                 "known acquisition — cost missing (add an opening lot).")
    rep.disposals.sort(key=lambda d: (d.date, d.security))

    # ---- sales to your company: kept apart (connected-person rule)
    conn = []
    for dsp in rep.disposals:
        if dsp.security in linked and dsp.date == linked[dsp.security][0]:
            first = min((t.date for t in acq.get(dsp.security, []) if t.date <= dsp.date), default=None)
            conn.append((dsp, linked[dsp.security][2], linked[dsp.security][3], first))
    rep.disposals = [x for x in rep.disposals if not any(x is c[0] for c in conn)]
    for r in unlinked_sales:
        d, proceeds = _d(r.sold_on), float(r.proceeds_gbp)
        cost = float(r.cost_gbp) if r.cost_gbp is not None and pd.notna(r.cost_gbp) else None
        acquired = _d(r.acquired_on) if r.acquired_on is not None and pd.notna(r.acquired_on) else None
        if cost is None:
            rep.notes.append(f"{r.asset}: sale to {r.company} has no cost entered — counted at nil cost.")
        key = f"company-sale:{r.id}"
        rep.names[key] = str(r.asset)
        conn.append((Disposal(key, d, 1.0, proceeds, cost or 0.0,
                              parts=[MatchPart("cost entered", 1.0, cost or 0.0, str(r.asset), acq_date=acquired)],
                              trades=[Trade(d, 1.0, proceeds, f"sale to {r.company}", ccy="GBP", amount_ccy=proceeds,
                                            fx=1.0)]),
                     str(r.company), str(r.asset), acquired))
    rows = []
    for dsp, company, asset, acquired in sorted(conn, key=lambda c: c[0].date):
        rows.append({"tax_year": dsp.tax_year, "date": dsp.date, "asset": asset, "company": company,
                     "acquired": acquired, "proceeds £": round(dsp.proceeds, 2), "allowable cost £": round(dsp.cost, 2),
                     "gain/loss £": round(dsp.gain, 2)})
    rep.company = pd.DataFrame(rows, columns=["tax_year", "date", "asset", "company", "acquired", "proceeds £",
                                              "allowable cost £", "gain/loss £"])
    # per company: its losses only reduce gains on sales to it (this year, then later years)
    bf = defaultdict(float)
    for yr in sorted(set(rep.company["tax_year"])):
        w = {"disposals": 0, "gains": 0.0, "losses": 0.0, "losses_bf": 0.0, "used": 0.0, "counted": 0.0,
             "losses_cf": 0.0}
        g_yr = rep.company[rep.company["tax_year"] == yr]
        for company, g in g_yr.groupby("company"):
            gains = float(g.loc[g["gain/loss £"] > 0, "gain/loss £"].sum())
            losses = float(g.loc[g["gain/loss £"] < 0, "gain/loss £"].sum())
            w["disposals"] += len(g)
            w["gains"] += gains
            w["losses"] += losses
            w["losses_bf"] += bf[company]
            net = gains + losses
            if net > 0:
                used = min(bf[company], net)
                bf[company] -= used
                w["used"] += used
                w["counted"] += net - used
            else:
                bf[company] += -net
        w["losses_cf"] = sum(bf.values())
        rep.company_years[yr] = w
    rep.years = summarise(rep.disposals)

    # ---- commissions you've labelled on the Payments page: allowable costs against gains
    crow = []
    for r in (commissions.itertuples() if commissions is not None and not commissions.empty else []):
        d = _d(r.trade_date)
        v = gbp(r.amount, r.currency, d)
        if v is None:
            continue
        crow.append({"tax_year": tax_year(d), "date": d, "paid to / what": str(getattr(r, "label", "") or ""),
                     "account": str(getattr(r, "account_name", "") or ""), "currency": r.currency,
                     "amount_ccy": r.amount, "fx": gbp_rate(r.currency, d, rates), "gbp": v})
    rep.commissions = pd.DataFrame(crow, columns=["tax_year", "date", "paid to / what", "account", "currency",
                                                  "amount_ccy", "fx", "gbp"])
    rep.commission_years = rep.commissions.groupby("tax_year")["gbp"].sum().to_dict() if crow else {}

    for yr in sorted(set(rep.years) | set(rep.option_years) | set(rep.commission_years) | set(rep.company_years)):
        sh, op, cy = rep.years.get(yr), rep.option_years.get(yr, {}), rep.company_years.get(yr, {})
        rep.totals[yr] = YearSummary(yr, disposals=(sh.disposals if sh else 0) + op.get("flows", 0)
                                     + cy.get("disposals", 0),
                                     proceeds=sh.proceeds if sh else 0.0, cost=sh.cost if sh else 0.0,
                                     gains=(sh.gains if sh else 0.0) + op.get("gains", 0.0) + cy.get("counted", 0.0),
                                     losses=(sh.losses if sh else 0.0) + op.get("losses", 0.0),
                                     commissions=rep.commission_years.get(yr, 0.0))
    rep.losses = losses_carried_forward(rep.totals)

    # ---- income
    inc = tx[tx["tx_type"].isin(INCOME_TYPES)]
    rows = []
    for r in inc.itertuples():
        d = _d(r.trade_date)
        v = gbp(r.amount, r.currency, d)
        kind = INCOME_TYPES[r.tx_type]
        if r.tx_type == "interest":
            kind = "Interest received" if (r.amount or 0) >= 0 else "Interest paid"
        rows.append({"tax_year": tax_year(d), "date": d, "kind": kind,
                     "security": (getattr(r, "symbol", None) or "") if isinstance(getattr(r, "symbol", None), str) else "",
                     "description": str(getattr(r, "description", "") or "")[:80],
                     "currency": r.currency, "amount_ccy": r.amount, "fx": gbp_rate(r.currency, d, rates), "gbp": v})
    rep.income = pd.DataFrame(rows, columns=["tax_year", "date", "kind", "security", "description", "currency",
                                             "amount_ccy", "fx", "gbp"])
    if missing_fx:
        rep.notes.append(f"No GBP rate for {', '.join(sorted(missing_fx))} on some dates; those rows are left out.")
    return rep


# --------------------------------------------------------------------------- #
# Detailed tables for one tax year (what the tab shows and the Excel contains)
# --------------------------------------------------------------------------- #
def disposals_table(rep: TaxReport, year: str) -> pd.DataFrame:
    rows = []
    for d in rep.disposals:
        if d.tax_year != year:
            continue
        ccys = {t.ccy for t in d.trades}
        one = len(ccys) == 1
        amt = sum(t.amount_ccy or 0 for t in d.trades) if one else None
        rows.append({
            "date": d.date, "security": rep.names.get(d.security, d.security), "quantity": d.qty,
            "currency": next(iter(ccys)) if one else "mixed",
            "proceeds (ccy)": round(amt, 2) if amt is not None else None,
            "rate GBP/ccy": round(d.proceeds / amt, 6) if amt else None,
            "proceeds £": round(d.proceeds, 2), "allowable cost £": round(d.cost, 2), "gain/loss £": round(d.gain, 2),
            "rules": " + ".join(dict.fromkeys(p.rule for p in d.parts)) + (" + UNMATCHED" if d.unmatched_qty else ""),
        })
    return pd.DataFrame(rows)


def matching_table(rep: TaxReport, year: str) -> pd.DataFrame:
    rows = []
    for d in rep.disposals:
        if d.tax_year != year:
            continue
        sec = rep.names.get(d.security, d.security)
        for p in d.parts:
            if p.rule == "S104 pool":
                rows.append({"disposal date": d.date, "security": sec, "rule": p.rule, "acquired": "S104 pool",
                             "quantity": p.qty, "currency": "GBP", "cost (ccy)": None, "rate GBP/ccy": None,
                             "average £/share": round(p.pool_avg, 6) if p.pool_avg else None, "cost £": round(p.cost, 2)})
                continue
            day_qty = sum(t.qty for t in p.acq_trades) or 1.0
            share = p.qty / day_qty
            for t in p.acq_trades:
                rows.append({"disposal date": d.date, "security": sec, "rule": p.rule, "acquired": t.date.isoformat(),
                             "quantity": round(t.qty * share, 6), "currency": t.ccy,
                             "cost (ccy)": round((t.amount_ccy or 0) * share, 2) if t.amount_ccy is not None else None,
                             "rate GBP/ccy": round(t.fx, 6) if t.fx else None,
                             "average £/share": round(t.gbp / t.qty, 6) if t.qty else None,
                             "cost £": round(t.gbp * share, 2)})
        if d.unmatched_qty:
            rows.append({"disposal date": d.date, "security": sec, "rule": "UNMATCHED (cost missing)", "acquired": "",
                         "quantity": d.unmatched_qty, "currency": None, "cost (ccy)": None, "rate GBP/ccy": None,
                         "average £/share": None, "cost £": 0.0})
    return pd.DataFrame(rows)


def proceeds_table(rep: TaxReport, year: str) -> pd.DataFrame:
    rows = []
    for d in rep.disposals:
        if d.tax_year != year:
            continue
        for t in d.trades:
            rows.append({"date": t.date, "security": rep.names.get(d.security, d.security), "quantity": t.qty,
                         "currency": t.ccy, "net proceeds (ccy)": round(t.amount_ccy, 2) if t.amount_ccy is not None else None,
                         "rate GBP/ccy": round(t.fx, 6) if t.fx else None, "net proceeds £": round(t.gbp, 2),
                         "reference": t.ref})
    return pd.DataFrame(rows)


def pool_table(rep: TaxReport, security: str, upto: date = None) -> pd.DataFrame:
    rows = []
    for e in rep.pool_history.get(security, []):
        if upto and e["date"] > upto:
            break
        rows.append({"date": e["date"], "event": e["event"], "quantity": round(e["qty"], 6),
                     "cost £": round(e["cost"], 2), "pool quantity": round(e["pool_qty"], 6),
                     "pool cost £": round(e["pool_cost"], 2),
                     "average £/share": round(e["pool_cost"] / e["pool_qty"], 6) if e["pool_qty"] else None,
                     "reference": e.get("ref", "")})
    return pd.DataFrame(rows)


def year_end(year: str) -> date:
    return date(int(year[:4]) + 1, 4, 5)


def workbook(rep: TaxReport, year: str) -> bytes:
    """Excel workbook for one tax year: summary, disposals, proceeds, matching,
    S104 pools (for securities sold that year) and income."""
    import io
    buf = io.BytesIO()
    y = rep.years.get(year)
    o = rep.option_years.get(year, {})
    t = rep.totals.get(year)
    lc = rep.losses.get(year, {})
    summary = pd.DataFrame([
        ("Tax year", year),
        ("Shares: disposals", y.disposals if y else 0), ("Shares: proceeds £", round(y.proceeds, 2) if y else 0),
        ("Shares: allowable costs £", round(y.cost, 2) if y else 0), ("Shares: gains £", round(y.gains, 2) if y else 0),
        ("Shares: losses £", round(y.losses, 2) if y else 0), ("Shares: net £", round(y.net, 2) if y else 0),
        ("Options: positions closed", o.get("flows", 0)), ("Options: gains £", round(o.get("gains", 0), 2)),
        ("Options: losses £", round(o.get("losses", 0), 2)), ("Options: net £", round(o.get("net", 0), 2)),
        ("Commissions (from Payments) £", round(rep.commission_years.get(year, 0.0), 2)),
        ("Sales to your company: gains £", round(rep.company_years.get(year, {}).get("gains", 0.0), 2)),
        ("Sales to your company: losses £", round(rep.company_years.get(year, {}).get("losses", 0.0), 2)),
        ("Sales to your company: net gain counted £", round(rep.company_years.get(year, {}).get("counted", 0.0), 2)),
        ("Sales to your company: losses carried forward £",
         round(rep.company_years.get(year, {}).get("losses_cf", 0.0), 2)),
        ("Total gains £", round(t.gains, 2) if t else 0), ("Total losses £", round(t.losses, 2) if t else 0),
        ("Total net gain/loss £", round(t.net, 2) if t else 0),
        ("Losses brought forward £", round(lc.get("losses_bf", 0), 2)),
        ("Losses used £", round(lc.get("used", 0), 2)),
        ("Net gain after losses £", round(lc.get("net_after_losses", 0), 2)),
        ("Losses carried forward £", round(lc.get("losses_cf", 0), 2)),
        ("Note", "Working figures, not tax advice. Before the annual exempt amount. Options: opening and closing "
                 "trades matched per contract (first in, first out); the net cash (premiums, costs, settlement) is "
                 "the gain or loss on the day the position is sold, bought back, settled or expires."),
    ], columns=["item", "value"])
    inc = rep.income[rep.income["tax_year"] == year].drop(columns=["tax_year"])
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        buckets_pivot(rep).round(2).to_excel(xw, sheet_name="All years")
        summary.to_excel(xw, sheet_name="Summary", index=False)
        disposals_table(rep, year).to_excel(xw, sheet_name="Disposals", index=False)
        proceeds_table(rep, year).to_excel(xw, sheet_name="Proceeds", index=False)
        matching_table(rep, year).to_excel(xw, sheet_name="Cost matching", index=False)
        sold = sorted({d.security for d in rep.disposals if d.tax_year == year})
        pools = []
        for sec in sold:
            t = pool_table(rep, sec, year_end(year))
            if not t.empty:
                t.insert(0, "security", rep.names.get(sec, sec))
                pools.append(t)
        (pd.concat(pools) if pools else pd.DataFrame()).to_excel(xw, sheet_name="S104 pools", index=False)
        oc = rep.option_closes
        (oc[oc["tax_year"] == year].drop(columns=["tax_year"]) if not oc.empty else pd.DataFrame()).to_excel(
            xw, sheet_name="Options (closed)", index=False)
        rep.options[rep.options["tax_year"] == year].drop(columns=["tax_year"]).to_excel(
            xw, sheet_name="Option cash flows", index=False)
        cm = rep.commissions
        (cm[cm["tax_year"] == year].drop(columns=["tax_year"]) if not cm.empty else pd.DataFrame()).to_excel(
            xw, sheet_name="Commissions", index=False)
        co = rep.company
        (co[co["tax_year"] == year].drop(columns=["tax_year"]) if not co.empty else pd.DataFrame()).to_excel(
            xw, sheet_name="Sales to your company", index=False)
        inc.to_excel(xw, sheet_name="Income", index=False)
        (inc.groupby("kind", as_index=False)["gbp"].sum() if not inc.empty else pd.DataFrame()).to_excel(
            xw, sheet_name="Income summary", index=False)
    return buf.getvalue()



def _corporate_actions(tx: pd.DataFrame, acq: Dict[str, List[Trade]], disp: Dict[str, List[Trade]],
                       rep: TaxReport) -> None:
    """Apply corporate actions to the per-security acquisitions/disposals, in place.

    Grouped per account and day:
      old security out + new security in  -> rename / exchange: one continuous holding,
                                               the old security's history moves to the new one
      same security out and in (split)     -> net extra shares at nil cost (total cost unchanged)
      new shares only (rights, stock dividend, spin-off) -> acquired at nil cost
      shares out only (rights removed, reversal)          -> disposed of for nil
    Spin-offs: HMRC normally splits the original cost between old and new shares by
    first-day market values; here the new shares start at nil cost (flagged)."""
    ca = tx[(tx["tx_type"] == "corporate_action") & tx["instrument_key"].notna() & tx["quantity"].notna()]
    if ca.empty:
        return
    # a reversal cancels the earlier credit it undoes (same account, security and quantity)
    drop = set()
    for r in ca[ca["description"].astype(str).str.startswith("Reversal")].itertuples():
        earlier = ca[(ca["account_id"] == r.account_id) & (ca["instrument_key"] == r.instrument_key)
                     & ((ca["quantity"] - abs(r.quantity)).abs() < 1e-9)
                     & (pd.to_datetime(ca["trade_date"]) <= pd.Timestamp(r.trade_date))
                     & ~ca.index.isin(list(drop | {r.Index}))]
        if not earlier.empty:
            drop |= {r.Index, earlier.index[-1]}
    ca = ca.drop(index=list(drop))
    alias: Dict[str, str] = {}
    spin_offs = set()
    for (acct, day), g in ca.groupby(["account_id", "trade_date"]):
        neg = [r for r in g.itertuples() if r.quantity < 0]
        pos = [r for r in g.itertuples() if r.quantity > 0]
        used_neg, used_pos = set(), set()
        # split: same security out and in
        for n in neg:
            for p_ in pos:
                if p_.Index not in used_pos and n.Index not in used_neg and p_.instrument_key == n.instrument_key:
                    extra = p_.quantity + n.quantity
                    if extra > 0:
                        acq[p_.instrument_key].append(Trade(_d(day), extra, 0.0, "split (nil cost, total cost unchanged)"))
                    elif extra < 0:
                        rep.notes.append(f"{rep.names.get(p_.instrument_key, p_.instrument_key)}: share consolidation "
                                         f"on {_d(day):%d %b %Y} — not adjusted automatically.")
                    used_neg.add(n.Index); used_pos.add(p_.Index)
        # rename / exchange: one old security out, one new in
        rest_neg = [n for n in neg if n.Index not in used_neg]
        rest_pos = [p_ for p_ in pos if p_.Index not in used_pos]
        if len(rest_neg) == 1 and len(rest_pos) == 1:
            alias[rest_neg[0].instrument_key] = rest_pos[0].instrument_key
            rep.names.setdefault(rest_pos[0].instrument_key, rest_pos[0].symbol)
            used_neg.add(rest_neg[0].Index); used_pos.add(rest_pos[0].Index)
        for p_ in pos:
            if p_.Index in used_pos:
                continue
            kind = str(p_.description).split(":")[0]
            acq[p_.instrument_key].append(Trade(_d(day), float(p_.quantity), 0.0, f"{kind.lower()} (nil cost)"))
            rep.names.setdefault(p_.instrument_key, p_.symbol)
            if kind.lower().startswith("spin"):
                spin_offs.add(rep.names.get(p_.instrument_key, p_.instrument_key))
        for n in neg:
            if n.Index in used_neg:
                continue
            disp[n.instrument_key].append(Trade(_d(day), abs(float(n.quantity)), 0.0,
                                                f"{str(n.description).split(':')[0].lower()} (nil proceeds)"))
    # move renamed/exchanged securities' history onto the new security
    def final(k):
        seen = set()
        while k in alias and k not in seen:
            seen.add(k); k = alias[k]
        return k
    for old in list(alias):
        new = final(old)
        if old == new:
            continue
        acq[new].extend(acq.pop(old, []))
        disp[new].extend(disp.pop(old, []))
        if old in rep.names and new not in rep.names:
            rep.names[new] = rep.names[old]
    if alias:
        rep.notes.append(f"{len(alias)} rename(s)/exchange(s) of securities applied — the original cost carries over.")
    if spin_offs:
        rep.notes.append("Spin-offs start at nil cost: " + ", ".join(sorted(map(str, spin_offs)))
                         + ". HMRC normally splits the original cost by first-day market values — adjust if needed.")



# --------------------------------------------------------------------------- #
# Tax buckets by tax year (the overview pivot)
# --------------------------------------------------------------------------- #
BUCKETS = [
    ("Income", "Dividends (gross)"),
    ("Income", "Foreign tax withheld"),
    ("Income", "Interest received"),
    ("Income", "Interest paid"),
    ("Capital gains", "Shares – gains"),
    ("Capital gains", "Shares – losses"),
    ("Capital gains", "Options – gains"),
    ("Capital gains", "Options – losses"),
    ("Capital gains", "Commissions (from Payments)"),
    ("Capital gains", "Sales to your company – gains"),
    ("Capital gains", "Sales to your company – losses"),
    ("Capital gains", "Sales to your company – earlier losses used"),
    ("Capital gains", "Sales to your company – net gain counted"),
    ("Capital gains", "Sales to your company – losses carried forward"),
    ("Capital gains", "Net gain / loss for the year"),
    ("Capital gains", "Losses brought forward"),
    ("Capital gains", "Losses used"),
    ("Capital gains", "Net chargeable gain (before annual exempt amount)"),
    ("Capital gains", "Losses carried forward"),
]


def year_buckets(rep: TaxReport, year: str) -> Dict[str, float]:
    inc = rep.income[rep.income["tax_year"] == year] if not rep.income.empty else rep.income
    k = inc.groupby("kind")["gbp"].sum() if not inc.empty else pd.Series(dtype=float)
    y = rep.years.get(year)
    o = rep.option_years.get(year, {})
    t = rep.totals.get(year)
    lc = rep.losses.get(year, {})
    cy = rep.company_years.get(year, {})
    if not cy and rep.company_years:                      # carried-forward company losses show in later years too
        earlier = [y_ for y_ in sorted(rep.company_years) if y_ < year]
        cy = {"losses_cf": rep.company_years[earlier[-1]]["losses_cf"]} if earlier else {}
    return {
        "Dividends (gross)": float(k.get("Dividends", 0.0)),
        "Foreign tax withheld": float(k.get("Foreign tax withheld", 0.0)),
        "Interest received": float(k.get("Interest received", 0.0)),
        "Interest paid": float(k.get("Interest paid", 0.0)),
        "Shares – gains": y.gains if y else 0.0,
        "Shares – losses": y.losses if y else 0.0,
        "Options – gains": o.get("gains", 0.0),
        "Options – losses": o.get("losses", 0.0),
        "Commissions (from Payments)": rep.commission_years.get(year, 0.0),
        "Sales to your company – gains": cy.get("gains", 0.0),
        "Sales to your company – losses": cy.get("losses", 0.0),
        "Sales to your company – earlier losses used": cy.get("used", 0.0),
        "Sales to your company – net gain counted": cy.get("counted", 0.0),
        "Sales to your company – losses carried forward": cy.get("losses_cf", 0.0),
        "Net gain / loss for the year": t.net if t else 0.0,
        "Losses brought forward": lc.get("losses_bf", 0.0),
        "Losses used": lc.get("used", 0.0),
        "Net chargeable gain (before annual exempt amount)": lc.get("net_after_losses", 0.0),
        "Losses carried forward": lc.get("losses_cf", 0.0),
    }


def tax_years(rep: TaxReport) -> List[str]:
    return sorted(set(rep.years) | set(rep.option_years) | set(rep.commission_years) | set(rep.company_years)
                  | set(rep.income["tax_year"].dropna()))


def buckets_pivot(rep: TaxReport) -> pd.DataFrame:
    """Rows: tax buckets (section, label); columns: tax years (oldest first); values in £."""
    years = tax_years(rep)
    data = {y: year_buckets(rep, y) for y in years}
    idx = pd.MultiIndex.from_tuples(BUCKETS, names=["", "bucket"])
    return pd.DataFrame({y: [data[y][label] for _, label in BUCKETS] for y in years}, index=idx)
