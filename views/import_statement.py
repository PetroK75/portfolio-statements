"""Upload → check → confirm. The file is read in memory only; nothing is saved
until the confirm button is pressed, and the raw file is never stored."""
from __future__ import annotations

import hashlib
import io
import re

import pandas as pd
import streamlit as st

from core import batch, db
from core.parsers import SUPPORTED, detect
from core.state import engine
from core.ui import amount_editor, EDIT_MONEY, table

st.title("Import statement")
st.caption("Statements are parsed by local code in this app. Nothing is sent to an external service.")

ups = st.file_uploader("Statement files: pick one or many (plus, if you have them, your opening lots CSV and "
                       "manual entries CSV)",
                       type=["csv", "txt", "pdf", "xlsx", "xls"], accept_multiple_files=True)

def _is_lots_file(raw: bytes) -> bool:
    first = raw[:600].decode("utf-8-sig", errors="replace").splitlines()[:1]
    cols = {c.strip().lower() for c in (first[0].split(",") if first else [])}
    # the app's lots format: date, basis, a description and a cost (in GBP or in the lot's currency)
    return {"date", "basis", "instrument_description"} <= cols and bool(cols & {"gbp_cost", "cost_ccy"} or
                                                                      any(c.startswith(("cost_", "probate_value_")) for c in cols))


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

def lots_section(up):
    # opening cost lots for holdings brought in from elsewhere (e.g. rebased 5 April 2017 values)
    st.subheader("Opening cost lots")
    df = pd.read_csv(io.BytesIO(up.getvalue()), comment="#")
    tx_all = db.all_transactions(engine())
    pos_all = db.current_positions(engine())
    cands = {}
    if not tx_all.empty:
        x = tx_all[tx_all["tx_type"] == "transfer_in"].dropna(subset=["instrument_key"])
        cands.update({r.instrument_key: r.symbol or r.instrument_key for r in x.itertuples()})
        # holdings that left by a cash takeover without a purchase in the statements also need a cost
        t = tx_all[(tx_all["tx_type"] == "sell") & tx_all["description"].astype(str).str.startswith("Takeover")]
        cands.update({r.instrument_key: r.symbol or r.instrument_key for r in t.dropna(subset=["instrument_key"]).itertuples()})
    if not pos_all.empty and not cands:
        cands.update({r.instrument_key: r.description for r in pos_all.drop_duplicates("instrument_key").itertuples()})
    # a lots file can name the security exactly (instrument_key column, as the app's own CSV download does)
    exact = df["instrument_key"] if "instrument_key" in df.columns else pd.Series([None] * len(df))
    known_all = {}
    for d_, col in ((pos_all, "description"), (tx_all, "symbol")):
        if not d_.empty:
            for r in d_.dropna(subset=["instrument_key"]).drop_duplicates("instrument_key").itertuples():
                known_all.setdefault(r.instrument_key, getattr(r, col) or r.instrument_key)
    for k in exact.dropna():
        if k in known_all:
            cands.setdefault(k, known_all[k])
    if not cands:
        st.warning("Import the statement first, so the lots can be linked to securities.")
        return
    from core.lots import from_upload
    oc = from_upload(df)
    rows = pd.DataFrame({
        "lot_date": pd.to_datetime(df["date"]).dt.date,
        "gbp_cost": pd.to_numeric(df["gbp_cost"], errors="coerce") if "gbp_cost" in df.columns else None,
        "currency": oc["currency"], "cost_ccy": oc["cost_ccy"],
        "basis": df["basis"].str.lower(), "description": df["instrument_description"],
        "quantity": pd.to_numeric(df.get("quantity"), errors="coerce"), "notes": df.get("notes"),
    })
    # each lot needs a cost: a fixed GBP cost, or a cost in its own currency (converted on the Tax page)
    if (rows["gbp_cost"].isna() & rows["cost_ccy"].isna()).any():
        st.error("Some lots have neither a GBP cost nor a cost in their own currency.")
        return
    rows["instrument_key"] = [k if isinstance(k, str) and k in cands else _suggest(f"{d} {n}", cands)
                              for k, d, n in zip(exact, rows["description"], rows["notes"].fillna(""))]
    st.caption("Each lot is matched to a transferred-in security by name (and your notes). Check the matches, "
               "change any that are wrong, then save.")
    labels = {k: f"{v}" for k, v in cands.items()}
    ed = amount_editor(rows, ["gbp_cost", "cost_ccy", "quantity"], hide_index=True, width="stretch", key="lots_import",
                        column_config={"instrument_key": st.column_config.SelectboxColumn(
                            "security", options=list(labels), format_func=lambda k: str(labels.get(k, k)))},
                        disabled=["lot_date", "gbp_cost", "currency", "cost_ccy", "basis", "description"])
    if ed is not None and st.button("Save opening lots", type="primary"):
        existing = db.read_table(engine(), db.opening_lots)
        if not existing.empty:   # a re-imported file replaces lots with the same description
            existing = existing[~existing["description"].isin(set(ed["description"]))]
        db.replace_rows(engine(), db.opening_lots, pd.concat([existing, ed], ignore_index=True))
        st.success(f"Saved {len(ed)} opening lot(s). The Tax (UK) tab now uses them.")



from core import flows as manual_entries  # noqa: E402
entries = [u for u in (ups or []) if manual_entries.is_entries_file(u.getvalue())]
lots = [u for u in (ups or []) if _is_lots_file(u.getvalue()) and u not in entries]
stmts = [u for u in (ups or []) if u not in lots and u not in entries]
for u in entries:
    st.subheader(f"Manual entries for illiquid holdings · {u.name}")
    new = manual_entries.read(u.getvalue())
    add, bad = manual_entries.plan(engine(), new)
    if len(bad):
        st.error(f"{len(bad)} row(s) have a type other than paid in / received / exit and are left out.")
    st.caption(f"{len(new)} row(s) in the file, {len(add)} new (rows already saved are skipped). They're added to "
               "Manual entries on the Other holdings page, where you can edit them.")
    if len(add):
        table(add, plain=("quantity",))
        if st.button(f"Add {len(add)} manual entr{'y' if len(add) == 1 else 'ies'}", type="primary", key=f"add_{u.name}"):
            n = manual_entries.add(engine(), add)
            st.success(f"Added {n}; holdings on the Other holdings page updated.")
            st.rerun()
for u in lots:
    lots_section(u)

if not stmts:
    st.session_state.pop("batch", None)
else:
    key = tuple(sorted(hashlib.sha256(u.getvalue()).hexdigest() for u in stmts))
    cached = st.session_state.get("batch")
    if not cached or cached["key"] != key:
        with st.spinner(f"Reading {len(stmts)} file(s)…"):
            items, skipped = batch.analyse(engine(), [(u.name, u.getvalue()) for u in stmts])
        st.session_state["batch"] = cached = {"key": key, "items": items, "skipped": skipped}
    items, skipped = cached["items"], cached["skipped"]

    for name, why in skipped:
        (st.info if why.startswith(("already", "same file")) else st.error)(f"**{name}** — {why}")
    if items:
        st.markdown(f"#### {len(items)} statement(s) to import")
        summary = pd.DataFrame([{
            "file(s)": ", ".join(it["names"]) if len(it["names"]) <= 2 else f"{len(it['names'])} files ({it['st'].bank})",
            "bank": it["st"].bank, "account": it["st"].account_ref,
            "period": f"{it['st'].period_start} → {it['st'].period_end}",
            "new": it["pv"]["new"], "duplicates": it["pv"]["duplicates"],
            "checks": "ok" if it["st"].all_checks_ok else "MISMATCH",
            "comments → labels": it["pv"].get("notes_to_labels", 0),
            "overlaps": "; ".join(it["overlaps"]) or "–",
        } for it in items])
        table(summary, whole=("new", "duplicates", "comments → labels"), keep=("new", "duplicates", "comments → labels"))
        st.caption("Duplicates (rows already saved, or in an earlier file of this batch) are skipped. Overlapping "
                   "periods are fine: each transaction is matched on its content and saved once. Files of the same "
                   "HL account are merged into one.")

        include = {}
        for n, it in enumerate(items):
            ps = it["st"]
            with st.expander(f"{'✅' if ps.all_checks_ok else '⚠️'}  {ps.bank} · {ps.account_ref} · "
                             f"{ps.period_start} → {ps.period_end}  ·  {', '.join(it['names'])[:80]}"):
                checks = pd.DataFrame([{
                    "check": c.name, "statement": c.expected, "parsed": c.actual, "difference": c.difference,
                    "status": c.status if c.blocking else f"{c.status} (info only)", "how": c.note,
                } for c in ps.checks])
                if checks.empty:
                    st.warning("This statement has no totals to check against.")
                else:
                    table(checks)
                for w in ps.warnings:
                    st.warning(w)
                pv = it["pv"]
                if pv.get("notes"):
                    st.info(f"{pv['notes']} transaction(s) carry your comments: {pv['notes_to_labels']} become labels"
                            + (f", {pv['notes_differ']} differ from labels you've set (yours kept)" if pv["notes_differ"] else "")
                            + ".")
                tab_p, tab_c, tab_t = st.tabs(["Positions", "Cash", "Transactions"])
                with tab_p:
                    table(pd.DataFrame([p.__dict__ for p in ps.positions]), qty=("quantity", "multiplier"))
                with tab_c:
                    table(pd.DataFrame([c.__dict__ for c in ps.cash]))
                with tab_t:
                    tdf = pd.DataFrame([t.__dict__ for t in ps.transactions])
                    table(tdf.drop(columns=[c for c in ("external_id", "legacy_external_id") if c in tdf]), qty=("quantity",))
                include[n] = True if ps.all_checks_ok else st.checkbox(
                    "Import anyway despite mismatches", value=False, key=f"force_{n}_{cached['key'][0][:8]}")
        go = [it for n, it in enumerate(items) if include.get(n)]
        held = len(items) - len(go)
        label = f"Import {len(go)} statement(s)" + (f" ({held} held back: checks don't match)" if held else "")
        if st.button(label, type="primary", disabled=not go):
            done, msgs = 0, []
            for it in go:
                ps = it["st"]
                try:
                    res = db.save_statement(engine(), ps, ", ".join(it["names"])[:250], it["sha"], it["parser"].NAME)
                except db.DuplicateImport:
                    msgs.append(f"{', '.join(it['names'])[:60]}: already imported, nothing changed")
                    continue
                done += 1
                msgs.append(f"{ps.bank} {ps.account_ref} {ps.period_start} → {ps.period_end}: "
                            f"{res['transactions_new']} new, {res['transactions_skipped']} duplicates skipped"
                            + (f", {res['labels_from_comments']} labels from comments" if res.get("labels_from_comments") else ""))
            st.session_state.pop("batch", None)
            st.success(f"Imported {done} statement(s).\n\n" + "\n".join(f"- {m}" for m in msgs))
            # find Yahoo tickers for any new holdings so they're priced live straight away
            from core import automap, prices
            with st.spinner("Finding Yahoo tickers for new holdings…"):
                results = automap.plan(db.current_positions(engine()), db.read_table(engine(), db.ticker_map),
                                       automap.default_lookups())
                n_ok = automap.apply(engine(), results, prices.names)
            missing = [r for r in results if not r["ticker"]]
            if results:
                st.info(f"Auto-mapped {n_ok} of {len(results)} new holding(s) to Yahoo tickers."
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
            st.rerun()
