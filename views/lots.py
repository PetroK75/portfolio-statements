"""Opening lots: the cost of holdings that came in from elsewhere (transferred in, rebased
5 April 2017 values, shares bought before the statements start). Used by the Tax page."""
from __future__ import annotations

import io

import pandas as pd
import streamlit as st

from core import db, prices
from core.state import engine
from core.tax_report import build

st.title("Opening lots")
st.caption("One row per lot: the security, the date you acquired it (or 5 April 2017 when rebased), the quantity "
           "and the total cost in GBP. Add a row with ➕ at the bottom, edit any cell, delete with the row's "
           "checkbox and 🗑, then **Save**. Leave quantity blank to have it inferred from later sales and what's "
           "still held. The Tax page uses these straight away.")
eng = engine()
pos = db.current_positions(eng)
tx = db.all_transactions(eng)
lots = db.read_table(eng, db.opening_lots)

# securities you can attach a lot to: everything held or traded, by name
known = {}
for df_, name_col in ((pos, "description"), (tx, "symbol")):
    if not df_.empty:
        for r in df_.dropna(subset=["instrument_key"]).drop_duplicates("instrument_key").itertuples():
            known.setdefault(r.instrument_key, str(getattr(r, name_col) or r.instrument_key))

# what still needs a cost (the Tax page's own checks)
if not tx.empty:
    ccys = tuple(sorted(set(tx["currency"].dropna()) - {"GBP"}))
    first = pd.to_datetime(tx["trade_date"]).min()
    rates = prices.gbp_rates(ccys, (first - pd.Timedelta(days=10)).strftime("%Y-%m-%d")) if ccys else {}
    rep = build(tx, pos, lots, db.account_wrappers(eng), rates)
    need = [n for n in rep.notes if "opening lot" in n]
    if need:
        with st.container(border=True):
            st.markdown(f"**Still needs a cost ({len(need)})**")
            st.markdown("\n".join(f"- {n}" for n in need))
    else:
        st.success("Every security the Tax page uses has a cost.")

cols = ["id", "instrument_key", "description", "lot_date", "quantity", "currency", "cost_ccy", "gbp_cost", "basis",
        "notes"]
view = lots.reindex(columns=cols) if not lots.empty else pd.DataFrame(columns=cols)
view["lot_date"] = pd.to_datetime(view["lot_date"]).dt.date
view = view.sort_values("lot_date") if len(view) else view
view["£ per unit"] = (pd.to_numeric(view["gbp_cost"], errors="coerce")
                      / pd.to_numeric(view["quantity"], errors="coerce")).round(6)
view["per unit (ccy)"] = (pd.to_numeric(view["cost_ccy"], errors="coerce")
                          / pd.to_numeric(view["quantity"], errors="coerce")).round(6)
view["rate £/ccy"] = (pd.to_numeric(view["gbp_cost"], errors="coerce")
                      / pd.to_numeric(view["cost_ccy"], errors="coerce")).round(6)
missing_links = view["instrument_key"].isna().sum() if len(view) else 0
if missing_links:
    st.warning(f"{missing_links} lot(s) aren't linked to a security yet: pick it in the 'security' column.")

ed = st.data_editor(
    view, num_rows="dynamic", hide_index=True, width="stretch", key="lots_page_ed",
    column_order=["instrument_key", "description", "lot_date", "quantity", "currency", "cost_ccy", "per unit (ccy)",
                  "gbp_cost", "£ per unit", "rate £/ccy", "basis", "notes"],
    disabled=["£ per unit", "per unit (ccy)", "rate £/ccy"],
    column_config={
        "instrument_key": st.column_config.SelectboxColumn("security", options=sorted(known, key=lambda k: known[k].upper()),
                                                           format_func=lambda k: str(known.get(k, k)), width="large"),
        "description": st.column_config.TextColumn("description", help="Your own wording, e.g. the previous broker's name"),
        "lot_date": st.column_config.DateColumn("date", required=True, format="DD/MM/YYYY"),
        "quantity": st.column_config.NumberColumn("quantity", help="Blank = inferred", format="%.6g"),
        "gbp_cost": st.column_config.NumberColumn("GBP cost", format="accounting",
                                                  help="Used by the Tax page. Leave blank to convert the cost in the lot's "
                                                       "currency at the lot date's rate when you save."),
        "currency": st.column_config.SelectboxColumn("currency", options=["GBP", "EUR", "USD", "CHF", "CAD", "JPY"],
                                                     help="The lot's own currency (e.g. the account's)"),
        "cost_ccy": st.column_config.NumberColumn("cost (ccy)", format="accounting",
                                                  help="Cost in the lot's own currency, kept alongside the GBP cost"),
        "per unit (ccy)": st.column_config.NumberColumn("per unit (ccy)", format="%.4f"),
        "rate £/ccy": st.column_config.NumberColumn("rate £/ccy", format="%.5f",
                                                    help="GBP per unit of the lot's currency implied by the two costs"),
        "basis": st.column_config.SelectboxColumn("basis", options=["purchased", "rebased", "inherited"],
                                                  default="purchased", help="inherited = probate value at the date of death",
                                                  required=True),
        "notes": st.column_config.TextColumn("notes"),
        "£ per unit": st.column_config.NumberColumn("£ per unit", format="%.4f",
                                                    help="Opening price: GBP cost ÷ quantity (updates when you save)"),
    })
c1, c2 = st.columns([1, 1])
if c1.button("Save", type="primary"):
    e = ed.drop(columns=["£ per unit", "per unit (ccy)", "rate £/ccy"]).copy()
    need = e["gbp_cost"].isna() & e["cost_ccy"].notna()
    if need.any():
        from core.lots import fill_gbp
        from core.tax import gbp_rate
        ccys = tuple(sorted({c for c in e.loc[need, "currency"].dropna() if c != "GBP"}))
        start = (pd.to_datetime(e["lot_date"]).min() - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
        rts = prices.gbp_rates(ccys, start) if ccys else {}
        e = fill_gbp(e, lambda c, d: gbp_rate(c, d, rts))
    if e["gbp_cost"].isna().any():
        st.error("Each lot needs a GBP cost, or a cost in its own currency to convert from.")
        st.stop()
    e["description"] = [d if isinstance(d, str) and d.strip() else known.get(k, k) for d, k in zip(e["description"], e["instrument_key"])]
    db.replace_rows(eng, db.opening_lots, e)
    st.cache_data.clear()
    st.success(f"Saved {len(e)} lot(s).")
    st.rerun()
out = ed.drop(columns=["id", "£ per unit", "per unit (ccy)", "rate £/ccy"]).rename(columns={"lot_date": "date", "instrument_description": "description"})
csv = io.StringIO()
pd.DataFrame({"date": out["date"], "gbp_cost": out["gbp_cost"], "basis": out["basis"],
              "instrument_description": out["description"], "quantity": out["quantity"], "notes": out["notes"],
              "instrument_key": out["instrument_key"], "currency": out["currency"], "cost_ccy": out["cost_ccy"]}
             ).to_csv(csv, index=False)
c2.download_button("⬇  Download as CSV", csv.getvalue(), file_name="opening_lots.csv", mime="text/csv",
                   help="Same format as the lots file you can upload on the Import page")
