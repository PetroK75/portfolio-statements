"""Opening lots: the cost of holdings that came in from elsewhere (transferred in, rebased
5 April 2017 values, shares bought before the statements start). Used by the Tax page."""
from __future__ import annotations

import io

import pandas as pd
import streamlit as st

from core import db, prices
from core.state import engine
from core.ui import amount_editor, mask_note
from core.tax_report import build

st.title("Opening lots")
st.caption("One row per lot: the security, the date you acquired it (or 5 April 2017 when rebased), the quantity "
           "and the total cost in the lot's own currency (e.g. EUR for an inheritance valued in euros). The Tax page "
           "converts it to GBP at the rate on the lot date, unless you fix a GBP cost yourself. Add a row with ➕ at the bottom, edit any cell, delete with the row's "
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
    from core.lots import currencies as _lc
    ccys = tuple(sorted((set(tx["currency"].dropna()) | _lc(lots)) - {"GBP"}))
    first = pd.to_datetime(tx["trade_date"]).min()
    if not lots.empty:
        first = min(first, pd.to_datetime(lots["lot_date"]).min())
    rates = prices.gbp_rates(ccys, (first - pd.Timedelta(days=10)).strftime("%Y-%m-%d")) if ccys else {}
    rep = build(tx, pos, lots, db.account_wrappers(eng), rates)
    need = [n for n in rep.notes if "opening lot" in n]
    if need:
        with st.container(border=True):
            st.markdown(f"**Still needs a cost ({len(need)})**")
            st.markdown("\n".join(f"- {mask_note(n)}" for n in need))
    else:
        st.success("Every security the Tax page uses has a cost.")

cols = ["id", "instrument_key", "description", "lot_date", "quantity", "currency", "cost_ccy", "gbp_cost", "basis",
        "notes"]
view = lots.reindex(columns=cols) if not lots.empty else pd.DataFrame(columns=cols)
view["lot_date"] = pd.to_datetime(view["lot_date"]).dt.date
view = view.sort_values("lot_date") if len(view) else view
# the GBP cost the Tax page uses: the fixed GBP cost if you gave one, else the cost in the lot's own
# currency at the lot date's rate (the same rates as every other transaction)
from core.lots import currencies as lot_ccys, gbp_used  # noqa: E402
from core.tax import gbp_rate  # noqa: E402
lc = tuple(sorted(lot_ccys(view)))
lrates = prices.gbp_rates(lc, (pd.to_datetime(view["lot_date"]).min() - pd.Timedelta(days=10)).strftime("%Y-%m-%d")) \
    if lc and len(view) else {}
used = [gbp_used(r, lambda c, d: gbp_rate(c, d, lrates)) for _, r in view.iterrows()]
view["GBP used"] = [u[0] for u in used]
view["how"] = [u[1] for u in used]
q_ = pd.to_numeric(view["quantity"], errors="coerce")
view["per unit (ccy)"] = (pd.to_numeric(view["cost_ccy"], errors="coerce") / q_).round(6)
view["£ per unit"] = (pd.to_numeric(view["GBP used"], errors="coerce") / q_).round(6)
missing_links = view["instrument_key"].isna().sum() if len(view) else 0
if missing_links:
    st.warning(f"{missing_links} lot(s) aren't linked to a security yet: pick it in the 'security' column.")

ed = amount_editor(
    view, ["quantity", "cost_ccy", "per unit (ccy)", "gbp_cost", "GBP used", "£ per unit"],
    num_rows="dynamic", hide_index=True, width="stretch", key="lots_page_ed",
    column_order=["instrument_key", "description", "lot_date", "quantity", "currency", "cost_ccy", "per unit (ccy)",
                  "gbp_cost", "GBP used", "£ per unit", "how", "basis", "notes"],
    disabled=["£ per unit", "per unit (ccy)", "GBP used", "how"],
    column_config={
        "instrument_key": st.column_config.SelectboxColumn("security", options=sorted(known, key=lambda k: known[k].upper()),
                                                           format_func=lambda k: str(known.get(k, k)), width="large"),
        "description": st.column_config.TextColumn("description", help="Your own wording, e.g. the previous broker's name"),
        "lot_date": st.column_config.DateColumn("date", required=True, format="DD/MM/YYYY"),
        "quantity": st.column_config.NumberColumn("quantity", help="Blank = inferred", format="%.6g"),
        "gbp_cost": st.column_config.NumberColumn("fixed GBP (optional)", format="accounting",
                                                  help="Only to fix the GBP cost yourself (e.g. a GBP lot, or a figure agreed "
                                                       "with HMRC). Blank = the cost in the lot's currency converted at the "
                                                       "lot date's rate."),
        "GBP used": st.column_config.NumberColumn("GBP used", format="accounting", help="What the Tax page uses"),
        "how": st.column_config.TextColumn("how", help="fixed GBP, or the lot's currency and the rate on the lot date"),
        "currency": st.column_config.SelectboxColumn("currency", options=["GBP", "EUR", "USD", "CHF", "CAD", "JPY"],
                                                     help="The lot's own currency (e.g. the account's)"),
        "cost_ccy": st.column_config.NumberColumn("cost (ccy)", format="accounting",
                                                  help="Cost in the lot's own currency, kept alongside the GBP cost"),
        "per unit (ccy)": st.column_config.NumberColumn("per unit (ccy)", format="%.4f"),

        "basis": st.column_config.SelectboxColumn("basis", options=["purchased", "rebased", "inherited"],
                                                  default="purchased", help="inherited = probate value at the date of death",
                                                  required=True),
        "notes": st.column_config.TextColumn("notes"),
        "£ per unit": st.column_config.NumberColumn("£ per unit", format="%.4f",
                                                    help="Opening price: GBP cost ÷ quantity (updates when you save)"),
    })
c1, c2 = st.columns([1, 1])
if ed is None:
    st.stop()                      # amounts hidden: nothing to save or download
if c1.button("Save", type="primary"):
    e = ed.drop(columns=["£ per unit", "per unit (ccy)", "GBP used", "how"]).copy()
    bad = e["gbp_cost"].isna() & (e["cost_ccy"].isna() | e["currency"].isna())
    if bad.any():
        st.error("Each lot needs a cost in its own currency (with the currency), or a fixed GBP cost.")
        st.stop()
    e["description"] = [d if isinstance(d, str) and d.strip() else known.get(k, k) for d, k in zip(e["description"], e["instrument_key"])]
    db.replace_rows(eng, db.opening_lots, e)
    st.success(f"Saved {len(e)} lot(s).")
    st.rerun()
out = ed.drop(columns=["id", "£ per unit", "per unit (ccy)", "GBP used", "how"]).rename(columns={"lot_date": "date", "instrument_description": "description"})
csv = io.StringIO()
pd.DataFrame({"date": out["date"], "gbp_cost": out["gbp_cost"], "basis": out["basis"],
              "instrument_description": out["description"], "quantity": out["quantity"], "notes": out["notes"],
              "instrument_key": out["instrument_key"], "currency": out["currency"], "cost_ccy": out["cost_ccy"]}
             ).to_csv(csv, index=False)
c2.download_button("⬇  Download as CSV", csv.getvalue(), file_name="opening_lots.csv", mime="text/csv",
                   help="Same format as the lots file you can upload on the Import page")
