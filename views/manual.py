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
# ------------------------------------------------------------- marks
from core import marks  # noqa: E402

st.markdown("#### Marks")
st.caption("Revalue any illiquid holding here: either type a **value**, or set a **mark** as a multiple of its cost "
           "(2 = worth twice what it cost, 0 = written off). A mark follows the cost when more is paid in; a typed "
           "value stays as entered. Change the **mark date** too, or it's set to today. Commitment funds (feeders) "
           "are marked on the **Private funds** page.")
mk = marks.table(eng)
if mk.empty:
    st.caption("No illiquid holdings yet.")
else:
    mk = mk.sort_values(["holder", "label"], na_position="last")
    mk["valued_on"] = pd.to_datetime(mk["valued_on"]).dt.date
    mk["mark_value"] = [marks.value(c, m_, v) for c, m_, v in zip(mk["cost_basis"], mk["mark"], mk["value"])]
    med = st.data_editor(
        mk[["id", "holder", "label", "tax_scheme", "currency", "cost_basis", "mark", "valued_on", "mark_value"]],
        hide_index=True, width="stretch", key="marks_ed",
        disabled=["id", "holder", "label", "tax_scheme", "currency", "cost_basis"],
        column_order=["holder", "label", "tax_scheme", "currency", "cost_basis", "mark", "valued_on", "mark_value"],
        column_config={"holder": "account", "label": "holding", "tax_scheme": "tax",
                       "cost_basis": st.column_config.NumberColumn("cost", format="accounting"),
                       "mark": st.column_config.NumberColumn("mark (× cost)", format="%.2f", min_value=0.0, step=0.05),
                       "valued_on": st.column_config.DateColumn("mark date", format="DD MMM YYYY"),
                       "mark_value": st.column_config.NumberColumn("value", format="accounting",
                                                                   help="Type a value, or leave it and set a mark")})
    if st.button("Save marks", type="primary"):
        before = mk.set_index("id")
        n_ = 0
        for r in med.to_dict("records"):
            old_m, old_d = before.loc[r["id"], "mark"], before.loc[r["id"], "valued_on"]
            new_m = None if r["mark"] is None or pd.isna(r["mark"]) else float(r["mark"])
            same_m = (new_m is None and pd.isna(old_m)) or (new_m is not None and not pd.isna(old_m)
                                                            and abs(new_m - float(old_m)) < 1e-9)
            old_v, new_v = before.loc[r["id"], "mark_value"], r["mark_value"]
            if same_m and new_v is not None and not pd.isna(new_v) and abs(float(new_v) - float(old_v)) > 0.005:
                # a value typed directly
                when = r["valued_on"] if r["valued_on"] != old_d else date.today()
                marks.set_value(eng, int(r["id"]), float(new_v), when)
                n_ += 1
                continue
            if not same_m or r["valued_on"] != old_d:
                # a new mark without a new date is dated today
                when = r["valued_on"] if r["valued_on"] != old_d else (date.today() if not same_m else old_d)
                marks.save(eng, int(r["id"]), new_m, when)
                n_ += 1
        st.cache_data.clear()
        st.success(f"Saved {n_} mark(s).")
        st.rerun()
st.divider()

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
    column_order=["holder", "label", "kind", "tax_scheme", "currency", "value", "cost_basis", "mark", "valued_on",
                  "notes", "intercompany", "active"],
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
        "mark": st.column_config.NumberColumn("mark (× cost)", format="%.2f", disabled=True,
                                              help="Set in the Marks table above"),
        "valued_on": st.column_config.DateColumn(default=date.today()),
        "active": st.column_config.CheckboxColumn(default=True),
        "intercompany": st.column_config.CheckboxColumn(
            "between you & company", default=False,
            help="A balance between you and a company you own (e.g. a loan to it, or what it owes you). Tick it "
                 "on both sides: it counts in each one's own view and cancels out when consolidated."),
    },
)
if st.button("Save", type="primary"):
    e = edited.copy()
    e["active"] = e["active"].fillna(True).astype(bool)
    e["intercompany"] = e["intercompany"].fillna(False).astype(bool)
    e["holder"] = e["holder"].map(lambda h: str(h).strip() if isinstance(h, str) and h.strip() else None)
    db.replace_rows(eng, db.manual_items, e)
    st.cache_data.clear()
    st.success("Saved.")
    st.rerun()

with st.expander("Add or update rows from a file"):
    st.caption("A CSV with columns **account, label, kind** (cash / illiquid)**, currency, value**, and optionally "
               "cost_basis, valued_on, notes, **intercompany** (yes for a balance between you and your company) and "
               "**owner** (who owns that account; blank = you). A label that matches an existing row updates it; "
               "anything else is added. Nothing is saved until you apply.")
    from core import items_file  # noqa: E402
    up_items = st.file_uploader("Holdings CSV", type=["csv"], key="items_up")
    if up_items is not None:
        raw_items = up_items.getvalue()
        if not items_file.is_items_file(raw_items):
            st.error("This file needs the columns account, label, kind, currency and value.")
        else:
            ip = items_file.plan(eng, items_file.read(raw_items))
            st.write(f"**{int((ip['action'] == 'add').sum())}** to add · **{int((ip['action'] == 'update').sum())}** "
                     f"to update · {int((ip['action'] == 'invalid').sum())} invalid")
            table(ip[["action", "holder", "label", "kind", "currency", "value", "intercompany", "owner", "was_account",
                      "was_value"]].rename(columns={"holder": "account"}))
            if (ip["action"] != "invalid").any() and st.button("Apply rows", type="primary"):
                n_ = items_file.apply(eng, ip)
                st.cache_data.clear()
                st.success(f"Applied {n_} row(s).")
                st.rerun()

# ------------------------------------------------------------- totals per account
act = df[df["active"].astype(bool)] if len(df) else df
if len(act):
    acc_ccy = db.read_table(eng, db.other_accounts)
    acc_own = {r.name: r.owner for r in acc_ccy.itertuples() if isinstance(getattr(r, "owner", None), str)}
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

    with st.expander("Base currency and owner per account"):
        cur = pd.DataFrame({"account": [n for n in names if n],
                            "base_currency": [acc_ccy.get(n, "") for n in names if n],
                            "owner": [acc_own.get(n, "") for n in names if n]})
        if cur.empty:
            st.caption("Give rows an account first.")
        else:
            ced = st.data_editor(cur, hide_index=True, width="stretch", key="acc_ccy_ed", disabled=["account"],
                                 column_config={"base_currency": st.column_config.SelectboxColumn(
                                     "base currency", options=["", "EUR", "USD", "GBP", "CHF"],
                                     help=f"Blank = your reporting currency ({rep})"),
                                     "owner": st.column_config.TextColumn(
                                         "owner", help="Blank = you personally; otherwise e.g. your company's name")})
            if st.button("Save"):
                for r in ced.itertuples():
                    db.set_other_account_currency(eng, r.account, r.base_currency)
                    db.set_other_account_owner(eng, r.account, r.owner)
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
        from core import flows as manual_entries
        add, bad = manual_entries.plan(eng, manual_entries.read(upf.getvalue()))
        if len(bad):
            st.error(f"{len(bad)} row(s) have a type other than {', '.join(FLOW_KINDS)} and are left out.")
        st.write(f"{len(add)} new row(s).")
        st.dataframe(add, hide_index=True, width="stretch")
        if len(add) and st.button(f"Add {len(add)} entr{'y' if len(add) == 1 else 'ies'}", type="primary"):
            manual_entries.add(eng, add)
            st.cache_data.clear()
            st.success("Added; holdings updated.")
            st.rerun()
