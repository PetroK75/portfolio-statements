from __future__ import annotations

import pandas as pd
import streamlit as st

from core import automap, db, prices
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
opt_specs = []
for k in sorted(held):
    parts = automap.option_parts(k)
    if parts:
        und, exp, strike, pc = parts
        c = tick_of.get(k) if prices.is_option_symbol(tick_of.get(k)) else None
        opt_specs.append((k, und, exp.isoformat(), strike, pc, c))
marks = prices.option_marks(tuple(opt_specs)) if opt_specs else {}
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

st.markdown("#### By bank")
parts = []
if not vp.empty:
    parts.append(vp[["bank", "value", "day_change"]])
if not vc.empty:
    parts.append(vc[["bank", "value", "day_change"]])
by_bank = pd.concat(parts).groupby("bank", as_index=False).sum().sort_values("value", ascending=False)
by_bank["share"] = by_bank["value"] / total if total else 0
st.dataframe(_r(by_bank), hide_index=True, width="stretch", column_config={
    "value": st.column_config.NumberColumn(format="localized"),
    "day_change": st.column_config.NumberColumn("today", format="localized"),
    "share": st.column_config.NumberColumn(format="percent"),
})

if not vp.empty:
    live = vp[vp.price_source == "live"].dropna(subset=["day_pct"])
    if not live.empty:
        st.markdown("#### Top movers today")
        m = live.reindex(live["day_pct"].abs().sort_values(ascending=False).index).head(8)
        st.dataframe(_r(m)[["symbol", "description", "ticker", "day_pct", "day_change", "value"]],
                     hide_index=True, width="stretch", column_config={
                         "day_pct": st.column_config.NumberColumn("today %", format="percent"),
                         "day_change": st.column_config.NumberColumn("today", format="localized"),
                         "value": st.column_config.NumberColumn(format="localized"),
                     })

    st.markdown("#### Positions")
    banks = st.multiselect("Banks", sorted(vp.bank.unique()), default=sorted(vp.bank.unique()))
    show = vp[vp.bank.isin(banks)].sort_values("value", ascending=False)
    st.dataframe(_r(show)[["bank", "symbol", "description", "ticker", "price_source", "pricing", "price_as_of", "stale",
                       "quantity", "currency", "price", "value", "day_change", "mtd_change", "cost", "unrealised", "cost_overridden", "as_of"]],
                 hide_index=True, width="stretch", column_config={
                     c: st.column_config.NumberColumn(format="localized")
                     for c in ("value", "day_change", "mtd_change", "cost", "unrealised")
                 })

if not vc.empty:
    st.markdown("#### Cash and other holdings")
    st.dataframe(_r(vc)[["bank", "account", "label", "kind", "currency", "amount", "value", "as_of"]],
                 hide_index=True, width="stretch",
                 column_config={"value": st.column_config.NumberColumn(format="localized"),
                                "amount": st.column_config.NumberColumn(format="localized")})

tx = db.all_transactions(eng)
if not tx.empty:
    with st.expander("Realised P&L (from statement transactions)"):
        r = tx.dropna(subset=["realized_pnl"])
        r = r[r.realized_pnl != 0]
        if r.empty:
            st.caption("No realised P&L in imported transactions.")
        else:
            st.dataframe(r.groupby(["bank", "currency"], as_index=False)["realized_pnl"].sum(),
                         hide_index=True, width="stretch")
            st.caption("In each trade's currency, as reported by the bank.")
