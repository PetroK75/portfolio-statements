"""UK tax-year view: capital gains (HMRC share matching) and income, in GBP."""
from __future__ import annotations

import io
from datetime import date

import pandas as pd
import streamlit as st

from core import db, prices
from core.state import engine
from core.tax_report import (build, disposals_table, matching_table, pool_table, proceeds_table, workbook,
                              year_end)

st.title("Tax (UK)")
st.caption("Working figures for Self Assessment, by UK tax year (6 April – 5 April), in GBP at each transaction "
           "date's exchange rate. Not tax advice — check them with your adviser.")
eng = engine()

# ------------------------------------------------------------------ settings
with st.expander("Accounts: taxable, ISA or SIPP"):
    w = db.account_wrappers(eng)
    if w.empty:
        st.caption("No accounts yet.")
    else:
        ed = st.data_editor(w, hide_index=True, width="stretch", key="wrap_ed", disabled=["account_id", "bank", "account_ref"],
                            column_config={"wrapper": st.column_config.SelectboxColumn(
                                options=["taxable", "ISA", "SIPP", "other-exempt"], required=True)})
        if st.button("Save account settings"):
            for r in ed.itertuples():
                db.set_wrapper(eng, int(r.account_id), r.wrapper)
            st.success("Saved.")

pos = db.current_positions(eng)
tx = db.all_transactions(eng)
known = {}
for df, name_col in ((pos, "description"), (tx, "symbol")):
    if not df.empty:
        for r in df.dropna(subset=["instrument_key"]).drop_duplicates("instrument_key").itertuples():
            known.setdefault(r.instrument_key, getattr(r, name_col) or r.instrument_key)

with st.expander("Opening lots (holdings brought in from elsewhere, e.g. rebased 5 April 2017 values)", expanded=False):
    st.caption("CSV columns: date, gbp_cost, basis (purchased | rebased), instrument_description, quantity, notes. "
               "Leave quantity blank to infer it from later sales plus what is still held. "
               "Then link each lot to a security below.")
    up = st.file_uploader("Import opening lots CSV", type=["csv"], key="lots_up")
    if up is not None and st.button("Add these lots"):
        df = pd.read_csv(io.BytesIO(up.getvalue()), comment="#")
        rows = pd.DataFrame({
            "lot_date": pd.to_datetime(df["date"]).dt.date, "gbp_cost": df["gbp_cost"].astype(float),
            "basis": df["basis"].str.lower(), "description": df["instrument_description"],
            "quantity": pd.to_numeric(df.get("quantity"), errors="coerce"), "notes": df.get("notes"),
            "instrument_key": None})
        existing = db.read_table(eng, db.opening_lots)
        db.replace_rows(eng, db.opening_lots, pd.concat([existing, rows], ignore_index=True))
        st.success(f"Added {len(rows)} lot(s). Link them to securities below.")
    lots = db.read_table(eng, db.opening_lots)
    if lots.empty:
        lots = pd.DataFrame(columns=[c.name for c in db.opening_lots.columns])
    options = sorted(known)
    st.caption("Securities: " + "; ".join(f"{k} = {v}" for k, v in sorted(known.items(), key=lambda kv: str(kv[1]))[:80]))
    lots_ed = st.data_editor(
        lots, num_rows="dynamic", hide_index=True, width="stretch", key="lots_ed", disabled=["id"],
        column_config={
            "instrument_key": st.column_config.SelectboxColumn("security", options=options),
            "basis": st.column_config.SelectboxColumn(options=["rebased", "purchased"], required=True),
            "lot_date": st.column_config.DateColumn(required=True),
            "gbp_cost": st.column_config.NumberColumn("GBP cost", format="%.2f", required=True),
        })
    if st.button("Save opening lots"):
        db.replace_rows(eng, db.opening_lots, lots_ed)
        st.success("Saved.")

# ------------------------------------------------------------------ compute
lots = db.read_table(eng, db.opening_lots)
wrappers = db.account_wrappers(eng)
if tx.empty and lots.empty:
    st.info("No transactions yet. Import statements first.")
    st.stop()
ccys = tuple(sorted(set(tx.get("currency", pd.Series(dtype=str)).dropna()) - {"GBP"}))
first = pd.to_datetime(tx["trade_date"]).min() if not tx.empty else pd.Timestamp("2017-01-01")
rates = prices.gbp_rates(ccys, (first - pd.Timedelta(days=10)).strftime("%Y-%m-%d")) if ccys else {}
rep = build(tx, pos, lots, wrappers, rates)

for n in rep.notes:
    st.warning(n)

years = sorted(set(rep.years) | set(rep.option_years) | set(rep.income["tax_year"].dropna()), reverse=True)
if not years:
    st.info("Nothing taxable found yet.")
    st.stop()
year = st.selectbox("Tax year", years)

# ------------------------------------------------------------------ summary
st.markdown(f"#### Capital gains and losses {year}")
y = rep.years.get(year)
o = rep.option_years.get(year, {})
t = rep.totals.get(year)
lc = rep.losses.get(year, {})
c1, c2, c3, c4 = st.columns(4)
c1.metric("Total gains £", f"{t.gains:,.0f}" if t else "0")
c2.metric("Total losses £", f"{t.losses:,.0f}" if t else "0")
c3.metric("Total net £", f"{t.net:,.0f}" if t else "0")
c4.metric("Share disposals", y.disposals if y else 0)
e1, e2, e3, e4 = st.columns(4)
e1.metric("Shares: net £", f"{y.net:,.0f}" if y else "0")
e2.metric("Options: gains £", f"{o.get('gains', 0):,.0f}")
e3.metric("Options: losses £", f"{o.get('losses', 0):,.0f}")
e4.metric("Options: net £", f"{o.get('net', 0):,.0f}")
d1, d2, d3 = st.columns(3)
d1.metric("Losses brought forward £", f"{lc.get('losses_bf', 0):,.0f}")
d2.metric("Net gain after losses £", f"{lc.get('net_after_losses', 0):,.0f}")
d3.metric("Losses carried forward £", f"{lc.get('losses_cf', 0):,.0f}")
st.caption("Gains and losses are shown separately; net losses carry forward and are set against later net gains "
           "(before the annual exempt amount). Losses must have been reported to HMRC to be usable.")
st.download_button("⬇ Download the full workings for this tax year (Excel)", workbook(rep, year),
                   file_name=f"tax_{year.replace('/', '-')}.xlsx",
                   mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", type="primary")

money = {c: st.column_config.NumberColumn(format="%.2f") for c in
         ("proceeds (ccy)", "proceeds £", "allowable cost £", "gain/loss £", "net proceeds (ccy)", "net proceeds £",
          "cost (ccy)", "cost £", "pool cost £", "amount_ccy", "gbp")}
rate = {c: st.column_config.NumberColumn(format="%.6f") for c in ("rate GBP/ccy", "fx", "average £/share")}

st.markdown("##### Disposals")
dt = disposals_table(rep, year)
if dt.empty:
    st.caption("No disposals in this tax year.")
else:
    st.dataframe(dt, hide_index=True, width="stretch", column_config={**money, **rate})
    st.markdown("##### Proceeds, sale by sale")
    st.caption("Net of dealing costs, converted at the GBP rate on the sale date.")
    st.dataframe(proceeds_table(rep, year), hide_index=True, width="stretch", column_config={**money, **rate})
    st.markdown("##### Allowable cost: how each sale was matched")
    st.caption("Same-day and 30-day matches show the acquisitions used (original currency, rate on the purchase "
               "date, GBP). Section 104 matches use the pool's average cost at the time of the sale.")
    st.dataframe(matching_table(rep, year), hide_index=True, width="stretch", column_config={**money, **rate})

    st.markdown("##### Section 104 pool history")
    sold = sorted({d.security for d in rep.disposals if d.tax_year == year}, key=lambda k: str(rep.names.get(k, k)))
    pick = st.selectbox("Security", sold, format_func=lambda k: str(rep.names.get(k, k)))
    st.dataframe(pool_table(rep, pick, year_end(year)), hide_index=True, width="stretch", column_config={**money, **rate})

# ------------------------------------------------------------------ options
st.markdown(f"##### Options {year}")
st.caption("Opening and closing trades are matched per contract (first in, first out). The gain or loss is the "
           "net cash for the matched quantity — premium received or paid at the open plus the cash at the close "
           "(buy-back, sale or settlement), including costs — recognised on the day the position is sold, bought "
           "back, settled or expires. Each cash flow uses the GBP rate on its own date. Confirm with your adviser.")
oc = rep.option_closes
oc_y = oc[oc["tax_year"] == year].drop(columns=["tax_year"]) if not oc.empty else pd.DataFrame()
if oc_y.empty:
    st.caption("No option positions closed in this tax year.")
else:
    st.dataframe(oc_y, hide_index=True, width="stretch", column_config={
        **{c: st.column_config.NumberColumn(format="%.2f") for c in
           ("open cash (ccy)", "open cash £", "close cash (ccy)", "close cash £", "gain/loss £")},
        **{c: st.column_config.NumberColumn(format="%.6f") for c in ("open rate", "close rate")}})
if not rep.options_open.empty:
    with st.expander(f"Option positions still open ({len(rep.options_open)}) — not taxed until closed"):
        st.dataframe(rep.options_open, hide_index=True, width="stretch",
                     column_config={"cash so far £": st.column_config.NumberColumn(format="%.2f")})
oy = rep.options[rep.options["tax_year"] == year].drop(columns=["tax_year"]) if not rep.options.empty else pd.DataFrame()
if not oy.empty:
    with st.expander("Option cash flows in this tax year (detail)"):
        st.dataframe(oy.sort_values("date"), hide_index=True, width="stretch",
                     column_config={"amount (ccy)": st.column_config.NumberColumn(format="%.2f"),
                                    "gbp": st.column_config.NumberColumn("£", format="%.2f"),
                                    "rate GBP/ccy": st.column_config.NumberColumn(format="%.6f")})

# ------------------------------------------------------------------ income
st.markdown(f"#### Income {year}")
inc = rep.income[rep.income["tax_year"] == year]
if inc.empty:
    st.caption("No dividends or interest in this tax year.")
else:
    summary = inc.groupby("kind", as_index=False)["gbp"].sum().rename(columns={"gbp": "GBP"})
    st.dataframe(summary.round(2), hide_index=True, width="stretch")
    st.markdown("##### Income, item by item")
    st.dataframe(inc.drop(columns=["tax_year"]).sort_values("date"), hide_index=True, width="stretch",
                 column_config={**money, **rate})

# ------------------------------------------------------------------ pools now
with st.expander("Section 104 pools now (all securities)"):
    pools = pd.DataFrame([{"security": rep.names.get(k, k), "quantity": q, "pool cost £": round(c, 2),
                           "average £/share": round(c / q, 6) if q else None}
                          for k, (q, c) in rep.pools.items() if abs(q) > 1e-9])
    st.dataframe(pools, hide_index=True, width="stretch") if not pools.empty else st.caption("No open pools.")
