"""Label money in and out (who paid / who was paid), e.g. for Swissquote where the
statement doesn't say. Labels are stored against the transaction and survive re-imports."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from core import db
from core.payments import CATEGORIES, suggest_pairs
from core.state import engine

st.title("Payments")
st.caption("Deposits and withdrawals from all accounts. Add who paid / who was paid and a category. "
           "Labels stay with the transaction even if you re-import the statement.")
eng = engine()
p = db.payments(eng)
if p.empty:
    st.info("No payments yet. Import a statement first.")
    st.stop()

unlabelled = p["label"].isna() | (p["label"].astype(str).str.strip() == "")
c1, c2, c3 = st.columns(3)
c1.metric("Payments", len(p))
c2.metric("Not yet labelled", int(unlabelled.sum()))
c3.metric("Labelled", int((~unlabelled).sum()))

# ------------------------------------------------------------- own-transfer suggestions
pairs = suggest_pairs(p)
if pairs:
    st.markdown("#### Looks like transfers between your own accounts")
    st.caption("Same currency, amounts within 1%, dates within 5 days. Tick the ones that are right and accept.")
    sdf = pd.DataFrame([{"accept": True, "from": x["out_account"], "out date": x["out_date"],
                         "to": x["in_account"], "in date": x["in_date"], "currency": x["currency"],
                         "amount": round(x["amount"], 2), "days apart": x["days_apart"]} for x in pairs])
    ed = st.data_editor(sdf, hide_index=True, width="stretch", key="pairs_ed",
                        disabled=[c for c in sdf.columns if c != "accept"],
                        column_config={"amount": st.column_config.NumberColumn(format="accounting")})
    if st.button("Accept ticked pairs as own transfers", type="primary"):
        n = 0
        for row, x in zip(ed.itertuples(), pairs):
            if row.accept:
                db.save_label(eng, int(x["out_account_id"]), x["out_fp"], f"Transfer to {x['in_account']}", "own transfer")
                db.save_label(eng, int(x["in_account_id"]), x["in_fp"], f"Transfer from {x['out_account']}", "own transfer")
                n += 1
        st.success(f"Labelled {n} pair(s).")
        st.rerun()

# ------------------------------------------------------------- all payments
st.markdown("#### All payments")
show_all = st.toggle("Show labelled ones too", value=False)
view = p if show_all else p[unlabelled]
if view.empty:
    st.success("Everything is labelled.")
    st.stop()
known_labels = sorted({str(x) for x in p["label"].dropna() if str(x).strip()})
if known_labels:
    st.caption("Labels used before: " + "; ".join(known_labels[:20]))
grid = view[["id", "account_id", "fingerprint", "trade_date", "bank", "account_ref", "currency", "amount",
             "label", "category"]].copy()
ed = st.data_editor(
    grid, hide_index=True, width="stretch", key="pay_ed",
    disabled=["id", "account_id", "fingerprint", "trade_date", "bank", "account_ref", "currency", "amount"],
    column_order=["trade_date", "bank", "account_ref", "currency", "amount", "label", "category"],
    column_config={
        "trade_date": st.column_config.DateColumn("date"),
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
            db.save_label(eng, int(r.account_id), r.fingerprint, lab, cat)
            n += 1
    st.success(f"Saved {n} label(s).")
    st.rerun()
