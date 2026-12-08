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
    column_order=["holder", "label", "kind", "tax_scheme", "currency", "value", "cost_basis", "valued_on", "notes",
                  "active"],
    column_config={
        "holder": st.column_config.TextColumn(
            "account", help="Any name, used to group rows" + (f" — in use: {', '.join(buckets)}" if buckets else ""),
            max_chars=100),
        "kind": st.column_config.SelectboxColumn(options=["cash", "illiquid"], default="cash", required=True),
        "tax_scheme": st.column_config.TextColumn("tax", disabled=True,
                                                  help="From the holding's manual entries (EIS / SEIS / VCT / exempt)"),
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


# ------------------------------------------------------------- manual entries for illiquid holdings
st.divider()
st.markdown("#### Manual entries (illiquid holdings)")
st.caption("Money paid into, or received back from, an illiquid holding that isn't in any statement here: e.g. "
           "capital calls paid from another bank, a private investment, a shareholder loan and its repayment. Each "
           "holding's **cost** = everything paid in − everything received, from these entries and from payments "
           "categorised 'illiquid investment'. An **exit** entry (sale, final repayment) marks the holding as closed "
           "(value 0). Entries for the same holding name (any capitals or spacing) add up. Mark **tax** as EIS, SEIS, "
           "VCT or exempt where it applies: private holdings aren't in the Tax page's figures, and those marked are "
           "flagged as relieved.")
from core.payments import FLOW_KINDS, TAX_SCHEMES  # noqa: E402

flows = db.read_table(eng, db.manual_flows)
fcols = ["id", "flow_date", "holding", "holder", "kind", "currency", "amount", "quantity", "tax_scheme", "notes"]
fv = flows.reindex(columns=fcols) if not flows.empty else pd.DataFrame(columns=fcols)
fv["flow_date"] = pd.to_datetime(fv["flow_date"]).dt.date
fv = fv.sort_values(["holding", "flow_date"]) if len(fv) else fv
names = sorted({str(x) for x in list(df.get("label", [])) + list(fv["holding"].dropna()) if str(x).strip()})
fed = st.data_editor(
    fv, num_rows="dynamic", hide_index=True, width="stretch", key="flows_editor",
    column_order=["flow_date", "holding", "holder", "kind", "currency", "amount", "quantity", "tax_scheme", "notes"],
    column_config={
        "flow_date": st.column_config.DateColumn("date", required=True, format="DD/MM/YYYY"),
        "holding": st.column_config.TextColumn("holding", required=True,
                                               help="Same name as the holding" + (f" — e.g. {', '.join(names[:6])}" if names else "")),
        "holder": st.column_config.TextColumn("account", help="Bucket on this page, e.g. Private funds, Loans"),
        "kind": st.column_config.SelectboxColumn("type", options=FLOW_KINDS, required=True, default="paid in"),
        "currency": st.column_config.SelectboxColumn(options=["EUR", "USD", "GBP", "CHF"], required=True, default="EUR"),
        "amount": st.column_config.NumberColumn(required=True, format="accounting", min_value=0.0),
        "quantity": st.column_config.NumberColumn(format="%.6g"),
        "tax_scheme": st.column_config.SelectboxColumn("tax", options=TAX_SCHEMES,
                                                       help="EIS / SEIS / VCT / exempt: kept out of tax workings. "
                                                            "Blank = taxable"),
    })
c1, c2 = st.columns(2)
if c1.button("Save entries", type="primary"):
    e = fed.copy()
    e["kind"] = e["kind"].str.lower()
    db.replace_rows(eng, db.manual_flows, e)
    sync_private_funds(eng)
    st.cache_data.clear()
    st.success(f"Saved {len(e)} entr{'y' if len(e) == 1 else 'ies'}; holdings updated.")
    st.rerun()
with c2.popover("⬆  Upload entries (CSV)"):
    st.caption("Columns: date, holding, account, type (paid in / received / exit), currency, amount, quantity, notes, "
               "tax (optional: EIS / SEIS / VCT / exempt). "
               "Rows already saved (same date, holding, type, currency and amount) aren't added twice.")
    upf = st.file_uploader("Entries CSV", type=["csv"], key="flows_upload", label_visibility="collapsed")
    if upf is not None:
        u = pd.read_csv(upf)
        u.columns = [c.strip().lower() for c in u.columns]
        new = pd.DataFrame({"flow_date": pd.to_datetime(u["date"], dayfirst=False).dt.date, "holding": u["holding"],
                            "holder": u.get("account"), "kind": u["type"].str.lower().str.strip(),
                            "currency": u["currency"].str.upper(), "amount": pd.to_numeric(u["amount"]).abs(),
                            "quantity": pd.to_numeric(u.get("quantity"), errors="coerce"), "notes": u.get("notes"),
                            "tax_scheme": u.get("tax")})
        bad = ~new["kind"].isin(FLOW_KINDS)
        if bad.any():
            st.error(f"{int(bad.sum())} row(s) have a type other than {', '.join(FLOW_KINDS)}.")
        else:
            key = lambda d: d["flow_date"].astype(str) + "|" + d["holding"].astype(str).str.upper().str.split().str.join(" ") \
                + "|" + d["kind"] + "|" + d["currency"] + "|" + d["amount"].round(2).astype(str)
            have = set(key(flows)) if not flows.empty else set()
            add = new[~key(new).isin(have)]
            st.write(f"{len(new)} row(s) in the file, {len(add)} new.")
            st.dataframe(add, hide_index=True, width="stretch")
            if len(add) and st.button(f"Add {len(add)} entr{'y' if len(add) == 1 else 'ies'}", type="primary"):
                db.replace_rows(eng, db.manual_flows, pd.concat([flows, add], ignore_index=True))
                sync_private_funds(eng)
                st.cache_data.clear()
                st.success("Added; holdings updated.")
                st.rerun()
