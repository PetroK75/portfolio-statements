"""'Other' bucket: cash outside the banks, and illiquid holdings, with manually
entered valuations. Each row has an account (any name you like) to group them."""
from __future__ import annotations

from datetime import date

import pandas as pd
import streamlit as st

from core import db, prices
from core.portfolio import value_cash
from core.state import engine, reporting_currency
from core.ui import table

st.title("Other cash & illiquid holdings")
st.caption("Use **account** to group rows into buckets (e.g. 'Private funds', 'Property', 'UK bank'). "
           "The Dashboard shows a total per account.")
eng = engine()
rep = reporting_currency()

# payments to illiquid funds (private-equity feeders) are kept as illiquid holdings
from core.payments import illiquid_holdings, with_defaults  # noqa: E402
db.sync_illiquid(eng, illiquid_holdings(with_defaults(db.payments(eng))))
df = db.read_table(eng, db.manual_items)
if df.empty:
    df = pd.DataFrame(columns=[c.name for c in db.manual_items.columns])
df["active"] = df["active"].astype(bool) if len(df) else df["active"]
df["valued_on"] = pd.to_datetime(df["valued_on"]).dt.date if len(df) else df["valued_on"]
df = df.sort_values(["holder", "label"], na_position="last") if len(df) else df

buckets = sorted({str(h).strip() for h in df["holder"].dropna() if str(h).strip()})
edited = st.data_editor(
    df, num_rows="dynamic", hide_index=True, width="stretch", key="manual_editor",
    disabled=["id"],
    column_order=["holder", "label", "kind", "currency", "value", "cost_basis", "valued_on", "notes", "active"],
    column_config={
        "holder": st.column_config.TextColumn(
            "account", help="Any name, used to group rows" + (f" — in use: {', '.join(buckets)}" if buckets else ""),
            max_chars=100),
        "kind": st.column_config.SelectboxColumn(options=["cash", "illiquid"], default="cash", required=True),
        "label": st.column_config.TextColumn(required=True),
        "currency": st.column_config.SelectboxColumn(options=["EUR", "USD", "GBP", "CHF"], default="EUR", required=True),
        "value": st.column_config.NumberColumn(required=True, format="accounting"),
        "cost_basis": st.column_config.NumberColumn(format="accounting"),
        "valued_on": st.column_config.DateColumn(default=date.today()),
        "active": st.column_config.CheckboxColumn(default=True),
    },
)
if st.button("Save", type="primary"):
    e = edited.copy()
    e["active"] = e["active"].fillna(True).astype(bool)
    e["holder"] = e["holder"].map(lambda h: str(h).strip() if isinstance(h, str) and h.strip() else None)
    db.replace_rows(eng, db.manual_items, e)
    st.cache_data.clear()
    st.success("Saved.")
    st.rerun()

# ------------------------------------------------------------- totals per account
act = df[df["active"].astype(bool)] if len(df) else df
if len(act):
    start = (pd.Timestamp.today() - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
    closes = prices.closes(prices.needed_fx(set(act["currency"]), rep), start)
    vc = value_cash(pd.DataFrame(), act, rep, closes)
    vc["account"] = vc["account"].replace("", "(no account)")
    tot = (vc.groupby("account", as_index=False)
             .agg(items=("label", "count"), value=("value", "sum"), cost=("cost", lambda s: s.sum(min_count=1)))
             .sort_values("value", ascending=False))
    st.markdown(f"#### By account ({rep})")
    table(tot.rename(columns={"value": f"value {rep}", "cost": f"cost {rep}"}),
          whole=(f"value {rep}", f"cost {rep}", "items"))
