"""Private funds with commitments: paid in from the statements, what's still to pay, and a mark
(a multiple of the commitment) you set here. The net value is what counts in net worth."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from core import funds, prices
from core.payments import illiquid_holdings, illiquid_payments, sync_private_funds
from core.portfolio import fx_points
from core.state import engine, reporting_currency
from core.ui import amount_editor, amt, table

rep = reporting_currency()
st.title("Private funds")
st.caption("Paid in comes from your statements (and manual entries for earlier years), converted to the fund's "
           "currency at the rate on each payment date. Enter the commitment once and the mark as a multiple of "
           "the commitment (e.g. 0.754). **Still to pay** = commitment − paid in, or the manager's figure if you "
           "enter it. **Net value** = commitment × mark − still to pay; it's what counts in net worth.")

eng = engine()
x, currency_of, convert = illiquid_payments(eng)
if x.empty:
    st.info("No fund payments yet. Label capital calls as 'illiquid investment' on the Payments page.")
    st.stop()
items = illiquid_holdings(x, currency_of, convert)
sets = funds.settings(eng)
f, pays = funds.figures(x, items, convert, sets, funds.gain_keys(eng))
if f.empty:
    st.info("No commitment funds found (fund names with 'Feeder' or 'SCSp', or any fund with a commitment).")
    st.stop()

# ---------- totals, in the funds' currency and the reporting currency ----------
ccys = set(f["currency"])
closes = prices.closes(prices.needed_fx(ccys, rep), (pd.Timestamp.today() - pd.Timedelta(days=10)).strftime("%Y-%m-%d"))
fx = {c: fx_points(c, rep, closes)[0] for c in ccys}
tot = lambda col: float((f[col].fillna(0) * f["currency"].map(fx)).sum())  # noqa: E731
one = f["currency"].iloc[0] if len(ccys) == 1 else None
c = st.columns(5)
for col_, (label, key) in zip(c, [("Commitment", "commitment"), ("Paid in", "paid_in"), ("Still to pay", "outstanding"),
                                  ("Net value", "net_value"), ("Gain / loss", "gain")]):
    native = amt(f"{one} {f[key].fillna(0).sum():,.0f}") if one else None
    col_.metric(label, native or amt(f"{rep} {tot(key):,.0f}"), amt(f"{rep} {tot(key):,.0f}") if native else None,
                delta_color="off")
unmarked = f[~f["marked"]]
if len(unmarked):
    st.caption(f"{len(unmarked)} fund(s) without a commitment and mark are valued at cost: "
               + ", ".join(unmarked["fund"]) + ".")

# ---------- the editable table ----------
st.markdown("#### Funds")
grid = f[["fund_key", "label", "fund", "currency", "commitment", "paid_in", "outstanding_statements", "outstanding",
          "mark", "mark_date", "value", "net_value", "cost", "gain", "capital_back", "gains_received"]].copy()
grid["unfunded_manager"] = grid["fund_key"].map(lambda k: sets.get(k, {}).get("unfunded_override"))
grid["mark_date"] = pd.to_datetime(grid["mark_date"]).dt.date
num = lambda label, fmt="%,.2f", **kw: st.column_config.NumberColumn(label, format=fmt, **kw)  # noqa: E731
ed = amount_editor(
    grid, ["commitment", "paid_in", "outstanding_statements", "unfunded_manager", "outstanding", "value", "net_value",
           "cost", "gain", "capital_back", "gains_received"], hide_index=True, width="stretch", key="funds_ed",
    disabled=["fund_key", "label", "currency", "paid_in", "outstanding_statements", "outstanding", "value",
              "net_value", "cost", "gain", "capital_back", "gains_received"],
    column_order=["label", "fund", "currency", "commitment", "paid_in", "outstanding_statements", "unfunded_manager",
                  "outstanding", "mark", "mark_date", "value", "net_value", "cost", "gain", "capital_back",
                  "gains_received"],
    column_config={
        "label": "Feeder / holding", "fund": st.column_config.TextColumn("Fund (your name)"), "currency": "Ccy",
        "commitment": num("Commitment", "%,.0f"), "paid_in": num("Paid in"),
        "outstanding_statements": num("Still to pay (statements)", help="Commitment − paid in from your statements"),
        "unfunded_manager": num("Still to pay (manager)", help="Optional: the unfunded amount the manager reports. "
                                "Used instead of the statements' figure; the difference is usually fees."),
        "outstanding": num("Still to pay (used)"),
        "mark": num("Mark (× commitment)", "%.3f", min_value=0.0, step=0.001),
        "mark_date": st.column_config.DateColumn("Mark date", format="DD MMM YYYY"),
        "value": num("Value (commitment × mark)"), "net_value": num("Net value"),
        "cost": num("Cost (paid in − capital back)"), "gain": num("Gain / loss"),
        "capital_back": num("Capital back"), "gains_received": num("Gains received"),
    })
if ed is not None and st.button("Save", type="primary"):
    n = 0
    clean = lambda v: None if v is None or (isinstance(v, float) and pd.isna(v)) else v  # noqa: E731
    for r in ed.to_dict("records"):
        before = sets.get(r["fund_key"], {})
        name = r["fund"] if isinstance(r["fund"], str) and r["fund"].strip() and r["fund"] != r["label"] else None
        vals = {"display_name": name, "commitment": clean(r["commitment"]),
                "unfunded_override": clean(r["unfunded_manager"]), "mark": clean(r["mark"]),
                "mark_date": clean(r["mark_date"]) if not pd.isna(r["mark_date"]) else None}
        if any((clean(before.get(k)) if k != "mark_date" else before.get(k)) != v for k, v in vals.items()):
            funds.save_settings(eng, r["fund_key"], **vals)
            n += 1
    sync_private_funds(eng)       # revalue the funds on Other holdings / net worth
    st.success(f"Saved {n} fund(s).")
    st.rerun()

st.caption("Gain / loss = net value − cost + gains received. Totals in the reporting currency use today's rate.")

# ---------- payments per fund, with distributions marked as gain or capital back ----------
with st.expander(f"Payments per fund ({len(pays)})"):
    st.caption("Tick **gain** for a distribution that was profit rather than capital back: it then doesn't reduce "
               "the cost (and is added to the gain).")
    pick = st.selectbox("Fund", list(f["fund_key"]), format_func=lambda k: f.set_index("fund_key").loc[k, "fund"])
    pv = pays[pays["fund_key"] == pick].copy()
    pv["gain"] = pv["kind"] == "gain"
    edp = amount_editor(
        pv[["date", "currency", "amount", "amount_fund_ccy", "kind", "source", "gain"]], ["amount", "amount_fund_ccy"],
        hide_index=True,
        width="stretch", key=f"pays_{pick}",
        disabled=["date", "currency", "amount", "amount_fund_ccy", "kind", "source"],
        column_config={"amount": num("Amount"), "amount_fund_ccy": num("In fund currency"),
                       "date": st.column_config.DateColumn(format="DD MMM YYYY"),
                       "gain": st.column_config.CheckboxColumn("Gain", help="Distributions only")})
    if st.button("Save gains"):
        for r, amount in zip(edp.to_dict("records"), pv["amount"]):      # amounts from the data, never the grid
            if amount > 0:
                funds.set_gain(eng, pick, r["date"], amount, bool(r["gain"]))
        sync_private_funds(eng)
        st.rerun()
    table(pv[["date", "kind", "amount_fund_ccy"]].groupby("kind", as_index=False)["amount_fund_ccy"].sum()
          .rename(columns={"amount_fund_ccy": "total (fund currency)"}))
