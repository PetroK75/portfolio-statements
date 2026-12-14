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

# ---------------------------------------------------------------- our own marks
st.markdown("#### Own marks (holdings without market history)")
st.caption("Options and UK gilts have no daily prices to look back on, so the Dashboard saves its own mark "
           "for them every day it runs; the history uses the last mark on or before each date. Prices are per "
           "unit in the holding's currency: an option's price per share, a gilt's price per £1 nominal "
           "(e.g. 0.2258 for 22.58). Earlier ones can be pasted below, or worked out for options with the "
           "option model.")
from core import own_marks  # noqa: E402
from core.period_return import month_ends  # noqa: E402
import datetime as _dt  # noqa: E402

_om = own_marks.table(eng)
_names = ({r.instrument_key: (r.description or r.symbol or r.instrument_key) for r in pos.itertuples()}
          if not pos.empty else {})
if not _om.empty:
    _om["day"] = pd.to_datetime(_om["day"]).dt.date
    summ = (_om.sort_values("day").groupby("instrument_key")
            .agg(marks=("day", "size"), first=("day", "min"), last=("day", "max"), latest=("price", "last"),
                 sources=("source", lambda s: ", ".join(sorted(set(map(str, s))))))
            .reset_index())
    summ.insert(1, "holding", summ["instrument_key"].map(lambda k: _names.get(k, k)))
    st.dataframe(summ.drop(columns=["instrument_key"]), hide_index=True, width="stretch")
else:
    st.caption("No marks saved yet: they start with the next Dashboard visit.")

_unpriced = sorted(k for k in (set(pos["instrument_key"]) if not pos.empty else set())
                   if automap.option_parts(k) or "GILT" in str(k).upper()
                   or not ({t for kk, t in zip(tmap.get("instrument_key", []), tmap.get("yahoo_ticker", []))
                            if kk == k and isinstance(t, str) and t} - {automap.NO_PRICE}))
with st.expander("Add past marks"):
    st.caption("One line each: date, holding, price per unit — e.g. `31/12/2025, TREASURY 0.5% 22/10/2061, "
               "0.2470`. The holding can be part of its name as long as it matches one holding only (holdings "
               "sold since count too, e.g. one taken over for cash). A mark you add replaces the saved one for "
               "that day.")
    txt = st.text_area("Marks", key="own_marks_text", height=160, label_visibility="collapsed")
    if st.button("Add marks", disabled=not txt.strip()):
        _tk = db.all_transactions(eng)          # holdings sold since (e.g. taken over) can take marks too
        _known = (set(pos["instrument_key"].dropna()) if not pos.empty else set()) | \
            (set(_tk["instrument_key"].dropna()) if not _tk.empty else set())
        rows, bad = own_marks.parse(txt, sorted(_known))
        n = own_marks.save(eng, ((k, d, p, own_marks.MANUAL) for k, d, p in rows))
        st.success(f"Added {n} mark(s).")
        if bad:
            st.warning("Couldn't read: " + " · ".join(bad[:10]) + (" …" if len(bad) > 10 else ""))

    _txo = db.all_transactions(eng)
    _txo = _txo[_txo["instrument_key"].map(lambda k: isinstance(k, str) and automap.option_parts(k) is not None)] \
        if not _txo.empty else _txo
    opts = sorted({k for k in _unpriced if automap.option_parts(k)} | set(_txo["instrument_key"]))
    if opts:
        st.markdown("**Options: fill past month-ends with the option model**")
        st.caption("For each option held at some point (from the statements' trades), its price at the month-ends "
                   "it was held: the underlying's close that day and the time left to expiry, with the volatility "
                   "implied by the latest statement price (or, for a closed one, by the price it was traded at). "
                   "Month-ends that already have a mark are left alone.")
        if st.button("Fill option month-ends"):
            today = _dt.date.today()
            ends = [d for d in month_ends(today, 36) if d < today]
            have = set(zip(_om["instrument_key"], _om["day"])) if not _om.empty else set()
            held_now = pos.set_index("instrument_key") if not pos.empty else pd.DataFrame()
            n, spots = 0, {}
            with st.spinner("Fetching the underlyings' closes…"):
                for k in opts:
                    und, exp, strike, pc = automap.option_parts(k)
                    ysym = prices.OPTION_UNDERLYING.get(und, "^" + und if und in ("SPX", "NDX", "RUT") else und)
                    if ysym not in spots:
                        c = prices.closes((ysym,), (ends[0] - _dt.timedelta(days=10)).isoformat())
                        spots[ysym] = c[ysym] if not c.empty and ysym in c.columns else None
                    if spots[ysym] is None:
                        continue
                    tr = _txo[_txo["instrument_key"] == k].sort_values("trade_date")
                    opened = pd.Timestamp(tr["trade_date"].iloc[0]).date() if len(tr) else None
                    if k in held_now.index:
                        p = held_now.loc[[k]].iloc[0]
                        units = (p["quantity"] or 0) * (p["multiplier"] if pd.notna(p["multiplier"]) and p["multiplier"] else 1.0)
                        if not units or pd.isna(p["market_value"]):
                            continue
                        anchor = (abs(float(p["market_value"]) / units), pd.Timestamp(p["as_of"]).date())
                        until = anchor[1]
                    else:
                        paid = tr[tr["amount"].abs() > 0]
                        if paid.empty:
                            continue
                        f = paid.iloc[0]
                        anchor = (abs(float(f["amount"])) / (abs(float(f["quantity"] or 1)) * 100.0),
                                  pd.Timestamp(f["trade_date"]).date())
                        until = pd.Timestamp(tr["trade_date"].iloc[-1]).date()
                    days = [d for d in ends if d < until and (opened is None or d >= opened) and (k, d) not in have]
                    rows = own_marks.model_marks(k, exp, float(strike), pc, days, spots[ysym], anchor)
                    n += own_marks.save(eng, ((k, d, px, own_marks.MODEL) for d, px in rows),
                                        keep_sources=(own_marks.MANUAL, own_marks.APP, own_marks.STATEMENT))
            st.success(f"Saved {n} model mark(s).")
