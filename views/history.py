"""Long-term history: the cash history of closed accounts (kept apart from the statements, so it doesn't
change net worth or returns), to trace money between your accounts and back to where it first came from."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from core import db, ledger
from core.state import engine
from core.ui import mask_frame

st.title("Long-term history")
st.caption("The cash history of accounts you've closed — e.g. the transaction list of your tax workbook (sheet "
           f"'{ledger.SHEET}': one row per cash movement with its bucket and counterpart). It's kept apart from the "
           "statements: it doesn't change net worth or returns. It's used to follow money between your accounts "
           "and back to where it first came from. Read on this server with local code; nothing is sent anywhere.")
eng = engine()

st.subheader("Closed accounts")
up = st.file_uploader("Transaction list (Excel)", type=["xlsx", "xlsm"], key="ledger_file")
if up is not None:
    raw = up.getvalue()
    if not ledger.is_ledger(raw, up.name):
        st.error(f"No sheet '{ledger.SHEET}' with the columns TR_ID, Date 1, Amount, CCY, Bank and Conto.")
    else:
        df = ledger.read(raw)
        st.write(f"{len(df):,} rows, {df['trade_date'].min()} → {df['trade_date'].max()}, "
                 f"{df.groupby(['bank', 'account', 'currency']).ngroups} accounts.")
        if st.button("Save the history", type="primary"):
            r = ledger.save(eng, df, up.name)
            st.success(f"Saved: {r['new']:,} new, {r['updated']:,} updated, {r['removed']:,} removed.")

saved = ledger.table(eng)
if saved.empty:
    st.info("No closed-account history saved yet.")
else:
    s = ledger.summary(saved)
    st.caption(f"{len(saved):,} movements saved, {saved['trade_date'].min()} → {saved['trade_date'].max()}.")
    st.dataframe(mask_frame(s, cols=["money_in", "money_out"]), hide_index=True, width="stretch",
                 column_config={"money_in": st.column_config.NumberColumn("money in", format="%,.0f"),
                                "money_out": st.column_config.NumberColumn("money out", format="%,.0f")})

st.subheader("Month-end reports")
st.caption("Your banks' monthly reports (for now Saxo's Portfolio Report, PDF): which options you held at each "
           "month-end and Saxo's price for them. The prices become the options' month-end marks (instead of the "
           "option model), and the holdings are checked against what your trades say was held.")
reps = st.file_uploader("Saxo monthly reports (PDF, several at once)", type=["pdf"], accept_multiple_files=True,
                        key="snap_files")
if reps and st.button("Save the reports"):
    from core import snapshots
    n = m = 0
    for f in reps:
        day, acct, rc, rows = snapshots.saxo_report(f.getvalue())
        if day is None:
            st.warning(f"{f.name}: not a Saxo Portfolio Report.")
            continue
        n += snapshots.save(eng, acct, day, rows, rc, f.name)
        m += 1
    st.cache_data.clear()
    st.success(f"Saved {m} report(s), {n} option holding(s).")
from core import snapshots as _snap
snap = _snap.table(eng)
if not snap.empty:
    chk = _snap.check_against_trades(snap, db.all_transactions(eng))
    st.caption(f"{snap['day'].nunique()} month-ends saved, {snap['day'].min()} → {snap['day'].max()}, "
               f"{snap['instrument_key'].nunique()} contracts. "
               + ("Every month-end matches your trades." if chk.empty else
                  f"{len(chk)} difference(s) with your trades:"))
    if not chk.empty:
        st.dataframe(chk, hide_index=True, width="stretch")

st.subheader("Options held")
from core import option_trades as _ot
_held = _ot.held_at_month_ends(db.all_transactions(eng))
if _held.empty:
    st.caption("No option trades in your statements.")
else:
    with st.expander(f"Contracts held at each month-end, from your trades ({len(_held)} contracts; short negative)"):
        st.dataframe(_held, width="stretch")

st.subheader("Option trades")
st.caption("Each opening trade is a leg; the legs opened on the same day are one trade. Closing trades and "
           "expiries are matched to the legs first in, first out. Result: the cash the legs brought in and paid out "
           "(premiums, closing trades, cash settlement at expiry, costs), plus anything still open at its latest "
           "mark. In the option's currency.")
from core import option_trades, own_marks
_legs = option_trades.legs(db.all_transactions(eng), own_marks.series(eng))
if _legs.empty:
    st.caption("No option trades in your statements.")
else:
    _tr = option_trades.trades(_legs)
    st.dataframe(mask_frame(_tr, cols=["premium", "result"]), hide_index=True, width="stretch",
                 column_config={"premium": st.column_config.NumberColumn("premium in (net)", format="%,.0f"),
                                "result": st.column_config.NumberColumn(format="%,.0f")})
    closed = _tr[_tr["ended"] != "open"]
    st.caption(f"{len(_tr)} trades, {len(closed)} finished. Finished: "
               + (f"{closed['result'].sum():,.0f}" if st.session_state.get("show_amounts") else "∗∗∗")
               + f" {_tr['currency'].iloc[0]}; still open, at the latest marks: "
               + (f"{_tr.loc[_tr['ended'] == 'open', 'result'].sum():,.0f}" if st.session_state.get("show_amounts")
                  else "∗∗∗") + ".")
    with st.expander("Legs"):
        cols = ["opened", "underlying", "expiry", "strike", "type", "side", "contracts", "open_price", "open_cash",
                "closed", "close_price", "closed_cash", "how", "mark", "result"]
        st.dataframe(mask_frame(_legs[cols], cols=["open_cash", "closed_cash", "result"]), hide_index=True,
                     width="stretch")

st.subheader("Data repairs")
st.caption("Fixes for data saved by older versions of the readers: holdings sent to another account that were "
           "stored as a cash movement of 0, and option contracts stored under an old key (e.g. an expiry on an "
           "exchange holiday). They also run whenever the app starts.")
plan = db.holding_withdrawal_plan(eng)
if plan:
    st.dataframe(pd.DataFrame([{"date": p["trade_date"], "holding": p["symbol"], "units": p["units"],
                                "can repair": "yes" if not p["reason"] else p["reason"]} for p in plan]),
                 hide_index=True, width="stretch")
else:
    st.caption("No holding withdrawals left stored as a cash movement of 0.")
if st.button("Run the repairs"):
    res = db.run_repairs(eng)
    st.cache_data.clear()
    st.success(" · ".join(f"{k.replace('fix_', '').replace('_', ' ')}: {v}" for k, v in res.items()))
