"""Ticker mapping, cost-basis overrides and notes/tags — all keyed by
instrument_key (ISIN, or BANK:symbol when the statement has no ISIN)."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from core import db, prices
from core.parsers.saxo import suggest_yahoo
from core.state import engine
from core.ui import amount_editor

st.title("Mapping, overrides & notes")
eng = engine()

pos = db.current_positions(eng)
tmap = db.read_table(eng, db.ticker_map)
nts = db.read_table(eng, db.notes)

# ---------------------------------------------------------------- tickers
st.markdown("#### Yahoo tickers")
from core import automap  # noqa: E402
ca, cb = st.columns([1, 3])
with ca:
    redo = st.checkbox("Re-check already mapped", value=False,
                       help="Also look up holdings that already have a ticker (e.g. to fix wrong ones).")
if st.button("Auto-map tickers", type="primary"):
    with st.spinner("Looking up tickers on Yahoo (symbols, ISINs and option contracts only)…"):
        results = automap.plan(pos, tmap, automap.default_lookups(), only_missing=not redo)
        n = automap.apply(eng, results, prices.names)
    st.cache_data.clear()
    st.session_state["automap_results"] = results
    st.success(f"Mapped {n} of {len(results)} holding(s).")
if st.session_state.get("automap_results"):
    st.dataframe(pd.DataFrame(st.session_state["automap_results"]), hide_index=True, width="stretch")
st.caption("e.g. EXIC.DE, SLXX.L, BTC-USD. London lines quoted in pence are converted automatically. "
           "Enter '-' for a holding with no market price (e.g. temporary rights): it is valued at 0. "
           "Unmapped positions are valued at their statement price.")
if pos.empty:
    instruments = pd.DataFrame(columns=["instrument_key", "description", "banks"])
else:
    instruments = (pos.groupby("instrument_key", as_index=False)
                   .agg(description=("description", "first"), symbol=("symbol", "first"),
                        banks=("bank", lambda s: ", ".join(sorted(set(s))))))
grid = instruments.merge(tmap[["instrument_key", "yahoo_ticker", "display_name"]].rename(
                             columns={"display_name": "name (Yahoo)"}) if not tmap.empty
                         else pd.DataFrame(columns=["instrument_key", "yahoo_ticker", "name (Yahoo)"]),
                         on="instrument_key", how="left")
grid["suggested"] = [suggest_yahoo(s) if isinstance(s, str) else None for s in grid.get("symbol", [])]
if grid["suggested"].notna().any():
    todo = grid[grid["yahoo_ticker"].isna() & grid["suggested"].notna()]
    if len(todo) and st.button(f"Fill {len(todo)} empty ticker(s) from suggestions"):
        found = prices.names(tuple(sorted(set(todo["suggested"]))))
        for r in todo.itertuples():
            db.upsert_ticker(eng, r.instrument_key, r.suggested, found.get(r.suggested), source="suggested")
        st.cache_data.clear()
        st.rerun()
    st.caption("Suggestions come from the exchange in the bank's symbol (e.g. EXS1:xetr → EXS1.DE). Check them.")
edited = st.data_editor(
    grid, hide_index=True, width="stretch", key="tick_editor",
    disabled=["instrument_key", "description", "symbol", "banks", "suggested", "name (Yahoo)"],
    column_config={"yahoo_ticker": st.column_config.TextColumn("Yahoo ticker")},
)
if st.button("Save tickers"):
    before = dict(zip(grid.instrument_key, grid.yahoo_ticker))
    n = 0
    for r in edited.itertuples():
        new = (r.yahoo_ticker or "").strip() if isinstance(r.yahoo_ticker, str) else ""
        old = before.get(r.instrument_key)
        old = old if isinstance(old, str) else ""
        if new != old:
            name = prices.names((new,)).get(new) if new else None
            db.upsert_ticker(eng, r.instrument_key, new or None, name)
            n += 1
    st.cache_data.clear()
    st.success(f"Saved {n} change(s).")

mapped_now = db.read_table(eng, db.ticker_map)
mapped_now = mapped_now[mapped_now["yahoo_ticker"].notna()] if not mapped_now.empty else mapped_now
if len(mapped_now) and st.button("Refresh company names from Yahoo"):
    prices.names.clear()
    found = prices.names(tuple(sorted(set(mapped_now["yahoo_ticker"]))))
    for r in mapped_now.itertuples():
        if found.get(r.yahoo_ticker):
            db.upsert_ticker(eng, r.instrument_key, r.yahoo_ticker, found[r.yahoo_ticker],
                             r.price_divisor or 1.0, r.source or "manual")
    st.cache_data.clear()
    st.success(f"Updated {sum(1 for t in mapped_now['yahoo_ticker'] if found.get(t))} name(s).")
st.caption("Names shown on the dashboard come from Yahoo for mapped tickers (only the ticker is sent); "
           "unmapped holdings keep the statement's description.")

# ---------------------------------------------------------------- overrides
st.markdown("#### Cost-basis overrides")
st.caption("Total cost, in the chosen currency (blank = the instrument's own). Use for positions the bank reports at zero or wrong cost "
           "(e.g. SPX option structures). Leave account_id empty to apply to all accounts.")
ovr = db.read_table(eng, db.overrides)
if ovr.empty:
    ovr = pd.DataFrame(columns=[c.name for c in db.overrides.columns])
keys = sorted(set(instruments.instrument_key)) or [""]
ovr_view = ovr[["id", "account_id", "instrument_key", "field", "value", "currency", "reason", "active"]].copy()
ovr_view["active"] = ovr_view["active"].astype(bool) if len(ovr_view) else ovr_view["active"]
ovr_edit = amount_editor(
    ovr_view, ["value"], num_rows="dynamic", hide_index=True, width="stretch", key="ovr_editor",
    disabled=["id"],
    column_config={
        "instrument_key": st.column_config.SelectboxColumn(options=keys, required=True),
        "field": st.column_config.SelectboxColumn(options=["cost_basis"], default="cost_basis", required=True),
        "value": st.column_config.NumberColumn(required=True, format="accounting"),
        "currency": st.column_config.SelectboxColumn(options=["", "GBP", "EUR", "USD", "CHF", "CAD"],
                                                     help="Currency of the value; blank = the holding's own currency"),
        "active": st.column_config.CheckboxColumn(default=True),
    },
)
if ovr_edit is not None and st.button("Save overrides"):
    df = ovr_edit.copy()
    df["field"] = df["field"].fillna("cost_basis")
    df["active"] = df["active"].fillna(True).astype(bool)
    db.replace_rows(eng, db.overrides, df)
    st.cache_data.clear()
    st.success("Overrides saved.")

# ---------------------------------------------------------------- notes
st.markdown("#### Notes & tags")
ngrid = instruments[["instrument_key", "description"]].merge(
    nts[["instrument_key", "note", "tags"]] if not nts.empty
    else pd.DataFrame(columns=["instrument_key", "note", "tags"]),
    on="instrument_key", how="left")
nedit = st.data_editor(ngrid, hide_index=True, width="stretch", key="notes_editor",
                       disabled=["instrument_key", "description"],
                       column_config={"tags": st.column_config.TextColumn(help="comma-separated")})
if st.button("Save notes"):
    for r in nedit.itertuples():
        note = r.note if isinstance(r.note, str) else ""
        tags = r.tags if isinstance(r.tags, str) else ""
        if note or tags or r.instrument_key in set(nts.get("instrument_key", [])):
            db.upsert_note(eng, r.instrument_key, note, tags)
    st.success("Notes saved.")
