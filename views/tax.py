"""UK tax-year view: capital gains (HMRC share matching) and income, in GBP."""
from __future__ import annotations

import io
from datetime import date

import pandas as pd
import streamlit as st

from core import db, prices
from core.state import engine
from core.tax_report import build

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

years = sorted(set(rep.years) | set(rep.income["tax_year"].dropna()), reverse=True)
if not years:
    st.info("Nothing taxable found yet.")
    st.stop()
year = st.selectbox("Tax year", years)

# ------------------------------------------------------------------ gains
st.markdown(f"#### Capital gains {year}")
y = rep.years.get(year)
c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("Disposals", y.disposals if y else 0)
c2.metric("Proceeds £", f"{y.proceeds:,.0f}" if y else "0")
c3.metric("Gains £", f"{y.gains:,.0f}" if y else "0")
c4.metric("Losses £", f"{y.losses:,.0f}" if y else "0")
c5.metric("Net £", f"{y.net:,.0f}" if y else "0")
ds = [d for d in rep.disposals if d.tax_year == year]
if ds:
    table = pd.DataFrame([{
        "date": d.date, "security": rep.names.get(d.security, d.security), "quantity": d.qty,
        "proceeds £": round(d.proceeds, 2), "cost £": round(d.cost, 2), "gain £": round(d.gain, 2),
        "matching": "; ".join(f"{p.qty:g} {p.ref} £{p.cost:,.2f}" for p in d.parts)
                    + (f"; {d.unmatched_qty:g} UNMATCHED" if d.unmatched_qty else ""),
    } for d in ds])
    st.dataframe(table, hide_index=True, width="stretch")
    st.download_button("Download disposals (CSV)", table.to_csv(index=False).encode(),
                       file_name=f"disposals_{year.replace('/', '-')}.csv", mime="text/csv")
else:
    st.caption("No disposals in this tax year.")

# ------------------------------------------------------------------ income
st.markdown(f"#### Income {year}")
inc = rep.income[rep.income["tax_year"] == year]
if inc.empty:
    st.caption("No dividends or interest in this tax year.")
else:
    summary = inc.groupby("kind", as_index=False)["gbp"].sum().rename(columns={"gbp": "GBP"})
    st.dataframe(summary.round(2), hide_index=True, width="stretch")
    with st.expander("By currency"):
        st.dataframe(inc.groupby(["kind", "currency"], as_index=False)[["amount_ccy", "gbp"]].sum().round(2),
                     hide_index=True, width="stretch")

# ------------------------------------------------------------------ pools
with st.expander("Section 104 pools now"):
    pools = pd.DataFrame([{"security": rep.names.get(k, k), "quantity": q, "pool cost £": round(c, 2),
                           "average £": round(c / q, 4) if q else None}
                          for k, (q, c) in rep.pools.items() if abs(q) > 1e-9])
    st.dataframe(pools, hide_index=True, width="stretch") if not pools.empty else st.caption("No open pools.")
