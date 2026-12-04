from __future__ import annotations

import pandas as pd
import streamlit as st

from core import automap, db, prices
from core.ui import table
from core.portfolio import value_cash, value_positions
from core.state import engine, reporting_currency

rep = reporting_currency()
st.title("Portfolio")

eng = engine()
pos = db.current_positions(eng)
# holdings that later moved to another of your accounts (e.g. out of a closed account) aren't counted twice
from core.transfers import drop_moved  # noqa: E402
pos = drop_moved(pos, db.all_transactions(eng))
cash = db.current_cash(eng)
# payments to illiquid funds (private-equity feeders) are kept as illiquid holdings
from core.payments import sync_private_funds  # noqa: E402
sync_private_funds(eng)
manual = db.read_table(eng, db.manual_items)
tmap = db.read_table(eng, db.ticker_map)
ovr = db.read_table(eng, db.overrides)

if pos.empty and cash.empty and manual.empty:
    st.info("No data yet. Import a statement or add manual items to get started.")
    st.stop()

held = set(pos["instrument_key"]) if not pos.empty else set()
tick_of = {k: t for k, t in zip(tmap.get("instrument_key", []), tmap.get("yahoo_ticker", []))
           if isinstance(t, str) and t}
# options are priced by the option pricer (Yahoo mid, else Black-Scholes), not by daily closes
# the statement's own price for each contract anchors the model's vol between statements
stmt_px = {}
if not pos.empty:
    for r in pos.itertuples():
        units = (r.quantity or 0) * (r.multiplier if pd.notna(r.multiplier) and r.multiplier else 1.0)
        if automap.option_parts(r.instrument_key) and units and pd.notna(r.market_value):
            stmt_px[r.instrument_key] = (abs(r.market_value / units), str(pd.Timestamp(r.as_of).date()))
opt_specs = []
for k in sorted(held):
    parts = automap.option_parts(k)
    if parts:
        und, exp, strike, pc = parts
        c = tick_of.get(k) if prices.is_option_symbol(tick_of.get(k)) else None
        px, d = stmt_px.get(k, (None, None))
        opt_specs.append((k, und, exp.isoformat(), strike, pc, c, px, d))
marks = prices.option_marks(tuple(opt_specs)) if opt_specs else {}
# UK gilts (not on Yahoo): HL's public gilt prices, matched by coupon and maturity, unless you mapped a ticker
from core import gilts  # noqa: E402
gilt_held = {}
if not pos.empty:
    for r in pos.drop_duplicates("instrument_key").itertuples():
        gid = gilts.gilt_id(f"{r.instrument_key} {r.symbol}")
        if gid and not tick_of.get(r.instrument_key):
            gilt_held[r.instrument_key] = gid
if gilt_held:
    gp = prices.gilt_prices()
    for k, gid in gilt_held.items():
        g = gp.get(gid)
        if g:
            marks[k] = {"price": g["price"] / 100.0, "prev": None, "basis": "HL gilt price (clean, 15-min delayed)",
                        "as_of": pd.Timestamp.today().date(), "source": "HL gilt price", "inputs": {}}
mapped = tuple(sorted({t for k, t in tick_of.items() if k in held and t != automap.NO_PRICE
                       and not prices.is_option_symbol(t) and not automap.option_parts(k)}))
qccy = prices.quote_currencies(mapped) if mapped else {}
ccys = set(pos.get("currency", [])) | set(cash.get("currency", [])) | set(manual.get("currency", []))
ccys |= set(ovr["currency"].dropna()) if not ovr.empty and "currency" in ovr else set()
ccys |= {("GBP" if c == "GBp" else c) for c in qccy.values() if c}
# history back to the oldest statement date (value-only holdings are repriced from it), at least ~3 months
oldest = pd.to_datetime(pos["as_of"]).min() if not pos.empty else pd.Timestamp.today()
start = min(oldest - pd.Timedelta(days=7), pd.Timestamp.today() - pd.Timedelta(days=95))
closes = prices.closes(mapped + prices.needed_fx(ccys, rep), start.strftime("%Y-%m-%d"))

vp = value_positions(pos, tmap, ovr, rep, closes, qccy, option_marks=marks)
vc = value_cash(cash, manual, rep, closes)


def _r(df, cols=("value", "day_change", "mtd_change", "cost", "unrealised")):
    """Round money columns to whole units for display."""
    out = df.copy()
    for c in cols:
        if c in out:
            out[c] = out[c].round(0)
    return out

total = (vp["value"].sum() if not vp.empty else 0) + (vc["value"].sum() if not vc.empty else 0)
day = (vp["day_change"].sum() if not vp.empty else 0) + (vc["day_change"].sum() if not vc.empty else 0)
mtd = (vp["mtd_change"].sum() if not vp.empty else 0) + (vc["mtd_change"].sum() if not vc.empty else 0)
unrl = vp["unrealised"].sum() if not vp.empty else 0

fmt = lambda x: f"{x:,.0f}"
c1, c2, c3, c4 = st.columns(4)
c1.metric(f"Net worth ({rep})", fmt(total))
c2.metric(f"Today ({rep})", fmt(day), f"{day / (total - day):+.2%}" if total - day else None)
c3.metric(f"Month to date ({rep})", fmt(mtd), f"{mtd / (total - mtd):+.2%}" if total - mtd else None)
c4.metric(f"Unrealised P&L ({rep})", fmt(unrl))

if not vp.empty:
    stale = vp[vp.price_source == "statement"]
    if len(stale):
        st.error(f"Not live: {len(stale)} holding(s) are valued at statement prices — "
                 f"{', '.join(stale['symbol'].astype(str))}. Use **Auto-map tickers** on the Mapping page.")
    else:
        n_model = int((vp.price_source == "model").sum())
        n_zero = int((vp.price_source == "none (value 0)").sum())
        st.success("All holdings marked to market"
                   + (f" ({n_model} option(s) by Black-Scholes where Yahoo had no bid/ask)" if n_model else "")
                   + (f"; {n_zero} with no market price valued at 0 (ticker '-')" if n_zero else "") + ".")
    stale_live = vp[vp["stale"]]
    if len(stale_live):
        st.warning(f"{len(stale_live)} live price(s) are more than a few business days old — check the ticker "
                   f"on the Mapping page: {', '.join(stale_live['symbol'].astype(str))}.")
    if len(stale):
        st.caption(f"Statement prices date from {pd.to_datetime(stale['price_as_of']).min():%d %b %Y}"
                   + (f" to {pd.to_datetime(stale['price_as_of']).max():%d %b %Y}."
                      if stale['price_as_of'].nunique() > 1 else "."))
    if vp["value"].isna().any():
        st.warning("Some values couldn't be converted (missing FX). Check the Positions table.")

st.markdown("#### By account")
parts = []
if not vp.empty:
    parts.append(vp[["bank", "account", "value", "day_change"]])
if not vc.empty:
    parts.append(vc[["bank", "account", "value", "day_change"]])
by_bank = (pd.concat(parts).assign(account=lambda d: d["account"].fillna(""))
           .groupby(["bank", "account"], as_index=False).sum().sort_values("value", ascending=False))
by_bank["share"] = by_bank["value"] / total if total else 0
# how up to date each account is: end date of the latest statement imported, and the last transaction in it
hist = db.list_imports(eng)
last_stmt = (pd.to_datetime(hist["period_end"]).groupby(hist["account_name"]).max().dt.date.to_dict()
             if not hist.empty else {})
_tx_all = db.all_transactions(eng)
last_tx = (pd.to_datetime(_tx_all["trade_date"]).groupby(_tx_all["account_name"]).max().dt.date.to_dict()
           if not _tx_all.empty else {})
if not vc.empty:      # other holdings: the latest valuation date you entered, per account
    oth = vc[vc["bank"] == "Other"]
    for a_, g in oth.groupby("account"):
        d_ = pd.to_datetime(g["as_of"], errors="coerce").max()
        if pd.notna(d_):
            last_stmt[a_] = d_.date()
by_bank["latest statement"] = by_bank["account"].map(last_stmt)
by_bank["last transaction"] = by_bank["account"].map(last_tx)
today_d = pd.Timestamp.today().normalize()
by_bank["days since"] = by_bank["latest statement"].map(
    lambda d: (today_d - pd.Timestamp(d)).days if isinstance(d, type(today_d.date())) else None)
table(by_bank.rename(columns={"day_change": "today"}), whole=("value", "today", "days since"), pct=("share",),
      pl=("today",),
      column_config={"latest statement": st.column_config.DateColumn(format="DD MMM YYYY"),
                     "last transaction": st.column_config.DateColumn(format="DD MMM YYYY")})
st.caption("Latest statement = end date of the newest statement imported for the account (for other holdings, the "
           "latest valuation date). Cash and anything after that date only appear once a newer statement is imported.")

if not vp.empty:
    live = vp[vp.price_source == "live"].dropna(subset=["day_pct"])
    if not live.empty:
        st.markdown("#### Top movers today")
        m = live.reindex(live["day_pct"].abs().sort_values(ascending=False).index).head(8)
        table(m[["symbol", "description", "ticker", "day_pct", "day_change", "value"]]
              .rename(columns={"day_pct": "today %", "day_change": "today"}),
              whole=("today", "value"), pct=("today %",), pl=("today %", "today"))

    st.markdown("#### Positions")
    accts = sorted(vp.account.astype(str).unique())
    picked = st.multiselect("Accounts", accts, default=accts)
    show = vp[vp.account.astype(str).isin(picked)].sort_values("value", ascending=False)
    table(show[["account", "symbol", "description", "ticker", "price_source", "pricing", "price_as_of", "stale",
                "quantity", "currency", "price", "value", "day_change", "mtd_change", "cost", "unrealised",
                "cost_overridden", "as_of"]],
          whole=("value", "day_change", "mtd_change", "cost", "unrealised"), qty=("quantity",),
          pl=("day_change", "mtd_change", "unrealised"))

if not vc.empty:
    st.markdown("#### Cash and other holdings")
    table(vc[["bank", "account", "label", "kind", "currency", "amount", "value", "as_of"]], whole=("value",))

tx = db.all_transactions(eng)
if not tx.empty:
    with st.expander("Realised P&L (from statement transactions)"):
        r = tx.dropna(subset=["realized_pnl"])
        r = r[r.realized_pnl != 0]
        if r.empty:
            st.caption("No realised P&L in imported transactions.")
        else:
            table(r.groupby(["bank", "currency"], as_index=False)["realized_pnl"].sum(), pl=("realized_pnl",))
            st.caption("In each trade's currency, as reported by the bank.")
