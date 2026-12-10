"""Your accounts: a name of your own, base currency and tax treatment for each.

The bank's reference (account number, or for Swissquote the month its history starts)
is how imports find the right account, so it isn't editable; the name you give is
what the app shows everywhere."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from core import db
from core.state import engine

CURRENCIES = ["", "EUR", "USD", "GBP", "CHF", "CAD", "JPY", "AUD", "SEK", "NOK", "DKK", "HKD", "SGD"]
WRAPPERS = ["taxable", "ISA", "SIPP", "other-exempt", "company"]

st.title("Accounts")
st.caption("Give each account a name of your own; it's shown on every page. The bank's reference stays as it is, "
           "because that's how a new statement finds its account. Base currency: leave blank to use what the "
           "statement implies. ISA, SIPP and other exempt accounts are left out of the tax figures. **Owner**: blank = you; "
           "give your company's name for its accounts (and set tax treatment to *company*, so they stay out of your "
           "personal tax). The Dashboard can then show you, the company, or both consolidated.")
eng = engine()
acc = db.accounts_overview(eng)
if acc.empty:
    st.info("No accounts yet. Import a statement first.")
    st.stop()

grid = acc.copy()
grid["display_name"] = grid["display_name"].fillna("")
grid["base_currency"] = grid["base_currency"].fillna("")
grid["owner"] = grid["owner"].fillna("")
for c in ("history_from", "latest_statement"):
    grid[c] = pd.to_datetime(grid[c]).dt.date
ed = st.data_editor(
    grid, hide_index=True, width="stretch", key="acc_ed",
    disabled=["account_id", "bank", "account_ref", "statement_base_currency", "history_from", "latest_statement",
              "statements"],
    column_order=["bank", "account_ref", "display_name", "owner", "base_currency", "statement_base_currency", "wrapper",
                  "history_from", "latest_statement", "statements"],
    column_config={
        "account_ref": st.column_config.TextColumn("bank's reference", help="Matches new statements to this account"),
        "display_name": st.column_config.TextColumn("your name", help="e.g. 'SQ main', 'SQ cards'", max_chars=100),
        "base_currency": st.column_config.SelectboxColumn("base currency", options=CURRENCIES,
                                                          help="Blank = as the statement implies"),
        "statement_base_currency": st.column_config.TextColumn(
            "from statement", help="Saxo/IBKR state it; for Swissquote it's the currency its account fees are "
                                   "charged in"),
        "wrapper": st.column_config.SelectboxColumn("tax treatment", options=WRAPPERS, required=True,
                                                    help="company = owned by your company: left out of personal tax"),
        "owner": st.column_config.TextColumn("owner", help="Blank = you personally; otherwise e.g. your company's name",
                                             max_chars=100),
        "history_from": st.column_config.DateColumn("history from"),
        "latest_statement": st.column_config.DateColumn("latest statement"),
        "statements": st.column_config.NumberColumn("statements", format="%d"),
    })
names = [n.strip() for n in ed["display_name"] if isinstance(n, str) and n.strip()]
dupes = sorted({n for n in names if names.count(n) > 1})
if dupes:
    st.warning(f"Two accounts share a name: {', '.join(dupes)}. They'd be hard to tell apart.")
if st.button("Save", type="primary"):
    for r in ed.itertuples():
        db.save_account_settings(eng, int(r.account_id), r.display_name, r.base_currency, r.wrapper, r.owner)
    st.cache_data.clear()
    st.success("Saved.")
    st.rerun()
