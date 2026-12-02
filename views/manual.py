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
from core.payments import sync_private_funds  # noqa: E402
sync_private_funds(eng)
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
    acc_ccy = db.read_table(eng, db.other_accounts)
    acc_ccy = {r.name: r.base_currency for r in acc_ccy.itertuples() if isinstance(r.base_currency, str)}
    names = sorted({(h.strip() if isinstance(h, str) and h.strip() else "") for h in act["holder"]})
    targets = {acc_ccy.get(n) or rep for n in names} | {rep}
    start = (pd.Timestamp.today() - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
    fx = set()
    for t in targets:
        fx |= set(prices.needed_fx(set(act["currency"]), t))
    closes = prices.closes(tuple(sorted(fx)), start)
    rows = []
    for n in names:
        part = act[act["holder"].map(lambda h: (h.strip() if isinstance(h, str) and h.strip() else "")) == n]
        base = acc_ccy.get(n) or rep
        vb = value_cash(pd.DataFrame(), part, base, closes)
        vr = value_cash(pd.DataFrame(), part, rep, closes)
        rows.append({"account": n or "(no account)", "base currency": base, "items": len(part),
                     "value": vb["value"].sum(), "cost": vb["cost"].sum(min_count=1),
                     f"value {rep}": vr["value"].sum()})
    st.markdown("#### By account")
    st.caption("Each account's value and cost in its base currency (set below), and in your reporting currency. "
               "Items in other currencies are converted at today's rate.")
    tot = pd.DataFrame(rows).sort_values(f"value {rep}", ascending=False)
    table(tot, whole=("value", "cost", f"value {rep}", "items"))

    with st.expander("Base currency per account"):
        cur = pd.DataFrame({"account": [n for n in names if n],
                            "base_currency": [acc_ccy.get(n, "") for n in names if n]})
        if cur.empty:
            st.caption("Give rows an account first.")
        else:
            ced = st.data_editor(cur, hide_index=True, width="stretch", key="acc_ccy_ed", disabled=["account"],
                                 column_config={"base_currency": st.column_config.SelectboxColumn(
                                     "base currency", options=["", "EUR", "USD", "GBP", "CHF"],
                                     help=f"Blank = your reporting currency ({rep})")})
            if st.button("Save base currencies"):
                for r in ced.itertuples():
                    db.set_other_account_currency(eng, r.account, r.base_currency)
                st.success("Saved.")
                st.rerun()
