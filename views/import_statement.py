"""Upload → check → confirm. The file is read in memory only; nothing is saved
until the confirm button is pressed, and the raw file is never stored."""
from __future__ import annotations

import hashlib
import io
import re

import pandas as pd
import streamlit as st

from core import db
from core.parsers import SUPPORTED, detect
from core.state import engine
from core.ui import EDIT_MONEY, table

st.title("Import statement")
st.caption("Statements are parsed by local code in this app. Nothing is sent to an external service.")

up = st.file_uploader("Statement file (or your opening cost lots CSV)", type=["csv", "txt", "pdf", "xlsx", "xls"])

def _is_lots_file(raw: bytes) -> bool:
    head = raw[:300].decode("utf-8-sig", errors="replace").lower()
    return head.startswith("date,gbp_cost,basis")


def _suggest(lot_text: str, candidates: dict) -> str:
    """Best security for a lot: shared words (4+ letters) between the lot's text and the name."""
    words = {w for w in re.findall(r"[A-Z]{4,}", lot_text.upper()) if w not in STOP}
    best, score = None, 0
    for key, name in candidates.items():
        n = re.sub(r"[^A-Z]", "", str(name).upper())
        sc = sum(len(w) for w in words if w in n)
        if sc > score:
            best, score = key, sc
    return best


STOP = {"FUND", "CORP", "PLC", "INC", "HOLDING", "HOLDINGS", "VALUE", "MARKET", "PURCHASE", "ORIGINAL",
        "REBASED", "APRIL", "QUANTITY", "LATER", "SOLD", "COST", "CURRENT", "BOND", "EQUITY", "CLASS", "SHARES"}

if up is not None and _is_lots_file(up.getvalue()):
    # opening cost lots for holdings brought in from elsewhere (e.g. rebased 5 April 2017 values)
    st.subheader("Opening cost lots")
    df = pd.read_csv(io.BytesIO(up.getvalue()), comment="#")
    tx_all = db.all_transactions(engine())
    pos_all = db.current_positions(engine())
    cands = {}
    if not tx_all.empty:
        x = tx_all[tx_all["tx_type"] == "transfer_in"].dropna(subset=["instrument_key"])
        cands.update({r.instrument_key: r.symbol or r.instrument_key for r in x.itertuples()})
    if not pos_all.empty and not cands:
        cands.update({r.instrument_key: r.description for r in pos_all.drop_duplicates("instrument_key").itertuples()})
    if not cands:
        st.warning("Import the statement first, so the lots can be linked to securities.")
        st.stop()
    rows = pd.DataFrame({
        "lot_date": pd.to_datetime(df["date"]).dt.date, "gbp_cost": df["gbp_cost"].astype(float),
        "basis": df["basis"].str.lower(), "description": df["instrument_description"],
        "quantity": pd.to_numeric(df.get("quantity"), errors="coerce"), "notes": df.get("notes"),
    })
    rows["instrument_key"] = [_suggest(f"{d} {n}", cands) for d, n in zip(rows["description"], rows["notes"].fillna(""))]
    st.caption("Each lot is matched to a transferred-in security by name (and your notes). Check the matches, "
               "change any that are wrong, then save.")
    labels = {k: f"{v}" for k, v in cands.items()}
    ed = st.data_editor(rows, hide_index=True, width="stretch", key="lots_import",
                        column_config={"instrument_key": st.column_config.SelectboxColumn(
                            "security", options=list(labels), format_func=lambda k: str(labels.get(k, k)))},
                        disabled=["lot_date", "gbp_cost", "basis", "description"])
    if st.button("Save opening lots", type="primary"):
        existing = db.read_table(engine(), db.opening_lots)
        if not existing.empty:   # a re-imported file replaces lots with the same description
            existing = existing[~existing["description"].isin(set(ed["description"]))]
        db.replace_rows(engine(), db.opening_lots, pd.concat([existing, ed], ignore_index=True))
        st.success(f"Saved {len(ed)} opening lot(s). The Tax (UK) tab now uses them.")
    st.stop()

if up is None:
    st.session_state.pop("parsed", None)
else:
    raw = up.getvalue()
    sha = hashlib.sha256(raw).hexdigest()
    cached = st.session_state.get("parsed")
    if not cached or cached["sha"] != sha:
        parser = detect(raw, up.name)
        if parser is None:
            st.error(f"Couldn't recognise this file. Supported so far: {SUPPORTED}.")
            st.stop()
        try:
            with st.spinner(f"Reading {parser.BANK} statement…"):
                parsed = parser.parse(raw, up.name)
        except Exception as e:  # show, don't crash; never echo file contents
            st.error(f"Parser {parser.NAME} failed: {type(e).__name__}: {e}")
            st.stop()
        st.session_state["parsed"] = {"sha": sha, "name": up.name, "parser": parser.NAME, "st": parsed}
        cached = st.session_state["parsed"]

    ps = cached["st"]
    st.subheader(f"{ps.bank} · {ps.account_ref} · {ps.period_start} → {ps.period_end}")
    pv = db.preview_transactions(engine(), ps)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Positions", len(ps.positions))
    c2.metric("Cash currencies", len(ps.cash))
    c3.metric("New transactions", pv["new"])
    c4.metric("Duplicates (skipped)", pv["duplicates"])
    if pv["duplicates"]:
        st.info(f"{pv['duplicates']} of {pv['total']} transactions were already imported from an earlier "
                "statement. They will be skipped, not saved twice.")
    if pv.get("notes"):
        msg = (f"{pv['notes']} transaction(s) carry your own comments. {pv['notes_to_labels']} will become labels "
               "(shown on the Payments page for money in and out).")
        if pv["notes_same"]:
            msg += f" {pv['notes_same']} already match the label you have."
        if pv["notes_differ"]:
            msg += (f" {pv['notes_differ']} differ from a label you've set in the app — the app's label is kept "
                    "(change it on the Payments page if the comment is better).")
        st.info(msg)

    st.markdown("#### Checks against statement totals")
    checks = pd.DataFrame([{
        "check": c.name, "statement": c.expected, "parsed": c.actual,
        "difference": c.difference,
        "status": c.status if c.blocking else f"{c.status} (info only)", "how": c.note,
    } for c in ps.checks])
    if checks.empty:
        st.warning("This statement has no totals to check against.")
    else:
        table(checks)
    for w in ps.warnings:
        st.warning(w)

    tab_p, tab_c, tab_t = st.tabs(["Positions", "Cash", "Transactions"])
    with tab_p:
        pdf = pd.DataFrame([p.__dict__ for p in ps.positions])
        if not pdf.empty and pdf["quantity"].isna().all():
            st.caption("This statement gives values, not quantities. Map Yahoo tickers to have values "
                       "follow live prices; cost is derived from net cash invested.")
        table(pdf, qty=("quantity", "multiplier"))
    with tab_c:
        table(pd.DataFrame([c.__dict__ for c in ps.cash]))
    with tab_t:
        table(pd.DataFrame([t.__dict__ for t in ps.transactions]), qty=("quantity",))

    st.divider()
    ok = ps.all_checks_ok
    if not ok:
        st.error("Some checks don't match the statement. Review before saving.")
    force = st.checkbox("Save anyway despite mismatches", value=False) if not ok else True
    if st.button("Confirm and save", type="primary", disabled=not force):
        try:
            res = db.save_statement(engine(), ps, cached["name"], cached["sha"], cached["parser"])
        except db.DuplicateImport:
            st.info("This exact file was already imported. Nothing changed.")
        else:
            st.success(
                f"Saved: {res['positions']} positions, {res['cash']} cash balances, "
                f"{res['transactions_new']} new transactions "
                f"({res['transactions_skipped']} duplicates skipped)"
                + (f", {res['labels_from_comments']} labels from your comments" if res.get("labels_from_comments") else "")
                + "."
            )
            st.session_state.pop("parsed", None)
            st.cache_data.clear()
            # find Yahoo tickers for any new holdings so they're priced live straight away
            from core import automap, prices
            with st.spinner("Finding Yahoo tickers for new holdings…"):
                results = automap.plan(db.current_positions(engine()), db.read_table(engine(), db.ticker_map),
                                       automap.default_lookups())
                n = automap.apply(engine(), results, prices.names)
            missing = [r for r in results if not r["ticker"]]
            if results:
                st.info(f"Auto-mapped {n} of {len(results)} new holding(s) to Yahoo tickers."
                        + (f" Not found: {', '.join(str(r['symbol']) for r in missing)} — set them on the Mapping page."
                           if missing else ""))

st.divider()
st.markdown("#### Find duplicate transactions")
st.caption("Looks for the same transaction (account, date, type, currency, amount, instrument) saved from "
           "different imports, e.g. two differently shaped exports of the same period. Repeats within one "
           "statement are treated as real and left alone.")
if st.button("Scan for duplicates"):
    st.session_state["dups"] = db.find_duplicate_transactions(engine())
dups = st.session_state.get("dups")
if dups is not None:
    if dups.empty:
        st.success("No duplicates found.")
    else:
        extra = dups[~dups["keep"]]
        st.warning(f"{len(extra)} extra cop{'y' if len(extra) == 1 else 'ies'} found. "
                   "Rows marked keep = True stay; the others would be removed.")
        table(dups[["id", "bank", "trade_date", "tx_type", "currency", "amount", "symbol",
                           "description", "import_id", "keep"]], plain=("id", "import_id"))
        if st.button(f"Remove {len(extra)} extra copies", type="primary"):
            n = db.remove_transactions(engine(), extra["id"])
            st.session_state.pop("dups", None)
            st.success(f"Removed {n} duplicate transactions.")

st.divider()
st.markdown("#### Import history")
hist = db.list_imports(engine())
if hist.empty:
    st.caption("Nothing imported yet.")
else:
    table(hist.rename(columns={"account_name": "account"}).drop(columns=["account_ref"]), plain=("id",))
    with st.expander("Undo an import"):
        iid = st.selectbox("Import id", hist["id"].tolist())
        if st.button("Delete this import and its positions/transactions"):
            db.delete_import(engine(), int(iid))
            st.cache_data.clear()
            st.rerun()
