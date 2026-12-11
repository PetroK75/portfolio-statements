"""Label money in and out (who paid / who was paid), e.g. for Swissquote where the
statement doesn't say. Labels are stored against the transaction and survive re-imports."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from core import db, prices
from core.tax import to_gbp
from core.payments import (CATEGORIES, ILLIQUID, is_labels_file, mark_spot_fx, match_labels, read_labels,
                           suggest_pairs, sync_private_funds, payments_with_defaults)
from core.ui import amount_editor, table
from core.state import engine

st.title("Payments")
st.caption("Deposits, withdrawals and card spending from all accounts. Add who paid / who was paid and a category. "
           "Labels stay with the transaction even if you re-import the statement. Where the statement names the "
           "counterparty (or the merchant, for card spending) that name is used until you change it.")
eng = engine()
p_all = payments_with_defaults(eng)
if p_all.empty:
    st.info("No payments yet. Import a statement first.")
    st.stop()
# GBP rates (for spotting currency conversions and transfers that changed currency)
ccys = tuple(sorted(set(p_all["currency"].dropna()) - {"GBP"}))
start_d = (pd.to_datetime(p_all["trade_date"]).min() - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
rates = prices.gbp_rates(ccys, start_d) if ccys else {}
gbp_of = lambda a, c, d: to_gbp(a, c, d, rates)
# currency conversions booked as a withdrawal + deposit on the same day (e.g. Saxo) -> spot FX
p_all = mark_spot_fx(p_all, to_gbp=gbp_of)
# payments to illiquid funds (private-equity feeders) become holdings on the Other holdings page
ill = sync_private_funds(eng)
cards = p_all[p_all["tx_type"] == "expense"]
p = p_all[p_all["tx_type"] != "expense"]
n_fx = int(((p["category"] == "spot FX") & p["auto"]).sum())
if n_fx:
    st.caption(f"{n_fx // 2} currency conversion(s) booked as a withdrawal and a deposit on the same day are "
               "labelled **spot FX** automatically (change any on the list below if wrong).")

unlabelled = p["label"].isna() | (p["label"].astype(str).str.strip() == "")
c1, c2, c3, c4 = st.columns(4)
c1.metric("Payments in / out", len(p))
c2.metric("To do: not yet labelled", int(unlabelled.sum()))
c3.metric("Labelled", int((~unlabelled).sum()))
c4.metric("Card expenses", len(cards))

if ill:
    with st.expander(f"Illiquid investments from payments ({len(ill)})"):
        st.caption(f"Payments categorised '{ILLIQUID}', one holding per fund name: cost = paid in minus "
                   "distributions, in the fund's currency. Payments in another currency are converted at that "
                   "day's rate. Change a fund's currency on the Other holdings page.")
        fd = pd.DataFrame(ill)[["label", "currency", "cost", "payments", "payment_currencies", "converted",
                                "last_date"]]
        table(fd.rename(columns={"label": "fund", "currency": "fund currency", "cost": "net paid in",
                                 "payment_currencies": "paid in", "last_date": "last payment"}),
              whole=["payments", "converted"], keep=["payments", "converted"])
        if any(i["not_converted"] for i in ill):
            st.warning("Some payments couldn't be converted (no exchange rate) and are left out of the cost.")

# ------------------------------------------------------------- own-transfer suggestions
pairs = suggest_pairs(p, to_gbp=gbp_of)
if pairs:
    st.markdown("#### Looks like transfers between your own accounts")
    st.caption("Dates within 5 days. Same currency: amounts within 1%. Different currencies (converted on the "
               "way): amounts within 2% after converting both at that day's rate. Tick the right ones and accept.")
    sdf = pd.DataFrame([{"accept": True, "from": x["out_account"], "out date": x["out_date"],
                         "sent": round(-x["out_amount"], 2), "sent ccy": x["out_currency"],
                         "to": x["in_account"], "in date": x["in_date"],
                         "received": round(x["amount"], 2), "received ccy": x["in_currency"],
                         "conversion": x["conversion"] or "", "days apart": x["days_apart"]} for x in pairs])
    ed = amount_editor(sdf, ["sent", "received"], hide_index=True, width="stretch", key="pairs_ed",
                        disabled=[c for c in sdf.columns if c != "accept"],
                        column_config={"sent": st.column_config.NumberColumn(format="accounting"),
                                       "received": st.column_config.NumberColumn(format="accounting")})
    if st.button("Accept ticked pairs as own transfers", type="primary"):
        n = 0
        for row, x in zip(ed.itertuples(), pairs):
            if row.accept:
                conv = f" (converted {x['conversion']})" if x["conversion"] else ""
                db.save_label(eng, int(x["out_account_id"]), x["out_fp"], f"Transfer to {x['in_account']}{conv}",
                              "own transfer")
                db.save_label(eng, int(x["in_account_id"]), x["in_fp"], f"Transfer from {x['out_account']}{conv}",
                              "own transfer")
                n += 1
        st.success(f"Labelled {n} pair(s).")
        st.rerun()

# ------------------------------------------------------------- card spending
if not cards.empty:
    with st.expander(f"Card spending by month ({len(cards)} card payments, category: spending)"):
        m = cards.assign(month=pd.to_datetime(cards["trade_date"]).dt.to_period("M").astype(str))
        piv = m.pivot_table(index="month", columns="currency", values="amount", aggfunc="sum", fill_value=0)
        piv = (-piv).sort_index(ascending=False).reset_index()
        table(piv, whole=[c for c in piv.columns if c != "month"])

# ------------------------------------------------------------- labels from a file
with st.expander("Apply labels from a file"):
    st.caption("A CSV with columns **date, currency, amount, label** and optionally **account** and **category** "
               "(amount signed as on the statement: money out negative). Each row is matched to one payment with "
               "the same currency and amount within 2 days. Labels you saved yourself are never changed.")
    up = st.file_uploader("Labels CSV", type=["csv"], key="labels_up")
    if up is not None:
        raw = up.getvalue()
        if not is_labels_file(raw):
            st.error("This file doesn't have the columns date, currency, amount and label.")
        else:
            repl = st.checkbox("Replace labels already set", value=False,
                               help="Off: labels you (or the statement's own comments) set are kept.")
            m = match_labels(p_all, read_labels(raw), replace=repl)
            todo = m[m["status"] == "new"]
            counts = m["status"].value_counts()
            st.write(f"**{len(todo)}** to apply · {counts.get('same', 0)} already the same · "
                     f"{counts.get('kept yours', 0)} kept (your own label) · {counts.get('no match', 0)} not found")
            show = m[["status", "date", "payment account", "currency", "amount", "label", "category",
                      "new label", "new category"]].rename(columns={"label": "current label",
                                                                   "category": "current category"})
            table(show.sort_values(["status", "date"]))
            if not todo.empty and st.button(f"Apply {len(todo)} label(s)", type="primary"):
                for r in todo.to_dict("records"):
                    db.save_label(eng, int(r["account_id"]), r["fingerprint"], r["new label"], r["new category"])
                st.success(f"Applied {len(todo)} label(s).")
                st.rerun()

# ------------------------------------------------------------- all payments
st.markdown("#### To do: payments to label" )
t1, t2 = st.columns(2)
show_all = t1.toggle("Show labelled ones too", value=False)
show_cards = t2.toggle("Include card expenses", value=False)
base = p_all if show_cards else p
view = base if show_all else base[base["label"].isna() | (base["label"].astype(str).str.strip() == "")]
if view.empty:
    st.success("Everything is labelled.")
    st.stop()
known_labels = sorted({str(x) for x in p[~p["auto"]]["label"].dropna() if str(x).strip()})
if known_labels:
    st.caption("Labels used before: " + "; ".join(known_labels[:20]))
grid = view[["id", "account_id", "fingerprint", "trade_date", "account_name", "currency", "amount",
             "label", "category"]].copy()
ed = amount_editor(
    grid, ["amount"], hide_index=True, width="stretch", key="pay_ed",
    disabled=["id", "account_id", "fingerprint", "trade_date", "account_name", "currency", "amount"],
    column_order=["trade_date", "account_name", "currency", "amount", "label", "category"],
    column_config={
        "trade_date": st.column_config.DateColumn("date"),
        "account_name": st.column_config.TextColumn("account"),
        "amount": st.column_config.NumberColumn(format="accounting"),
        "label": st.column_config.TextColumn("who / what", help="e.g. 'from HSBC current account', 'school fees'"),
        "category": st.column_config.SelectboxColumn(options=CATEGORIES),
    })
if st.button("Save labels", type="primary"):
    before = grid.set_index("id")[["label", "category"]]
    n = 0
    for r in ed.itertuples():
        old = before.loc[r.id]
        lab = r.label if isinstance(r.label, str) and r.label.strip() else None
        cat = r.category if isinstance(r.category, str) and r.category else None
        if (lab or None) != (old["label"] if isinstance(old["label"], str) else None) or \
           (cat or None) != (old["category"] if isinstance(old["category"], str) else None):
            # (a changed row saves both fields, so a statement default you keep is stored with it)
            db.save_label(eng, int(r.account_id), r.fingerprint, lab, cat)
            n += 1
    st.success(f"Saved {n} label(s).")
    st.rerun()

