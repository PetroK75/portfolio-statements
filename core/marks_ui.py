"""The marks editor (currency, mark x cost or a typed value, mark date) used on Other holdings
and on the Dashboard's Illiquid holdings tab."""
from __future__ import annotations

from datetime import date
from typing import Optional

import pandas as pd
import streamlit as st

from core import marks


def editor(engine, key: str, only_ids: Optional[set] = None) -> None:
    mk = marks.table(engine)
    if only_ids is not None and not mk.empty:
        mk = mk[mk["id"].isin(only_ids)]
    if mk.empty:
        st.caption("No illiquid holdings to mark here.")
        return
    mk = mk.sort_values(["holder", "label"], na_position="last").copy()
    mk["valued_on"] = pd.to_datetime(mk["valued_on"]).dt.date
    mk["mark_value"] = [marks.value(c, m_, v) for c, m_, v in zip(mk["cost_basis"], mk["mark"], mk["value"])]
    ccys = sorted(set(marks.CURRENCIES) | set(mk["currency"].dropna()))
    from core.ui import amount_editor
    med = amount_editor(
        mk[["id", "holder", "label", "tax_scheme", "currency", "cost_basis", "mark", "mark_value", "valued_on"]],
        ["cost_basis", "mark_value"], hide_index=True, width="stretch", key=key,
        disabled=["id", "holder", "label", "tax_scheme", "cost_basis"],
        column_order=["holder", "label", "tax_scheme", "currency", "cost_basis", "mark", "mark_value", "valued_on"],
        column_config={
            "holder": "account", "label": "holding", "tax_scheme": "tax",
            "currency": st.column_config.SelectboxColumn(
                "currency", options=ccys, required=True,
                help="The holding's own currency. Amounts are not converted: use this to correct it."),
            "cost_basis": st.column_config.NumberColumn("cost", format="accounting"),
            "mark": st.column_config.NumberColumn("mark (× cost)", format="%.2f", min_value=0.0, step=0.05,
                                                  help="2 = worth twice its cost, 0 = written off"),
            "mark_value": st.column_config.NumberColumn("value", format="accounting",
                                                        help="Type a value (e.g. a house or a painting), or set a mark"),
            "valued_on": st.column_config.DateColumn("mark date", format="DD MMM YYYY",
                                                     help="Left unchanged, a new mark or value is dated today"),
        })
    if med is not None and st.button("Save marks", type="primary", key=key + "_save"):
        before = mk.set_index("id")
        n_ = 0
        for r in med.to_dict("records"):
            rid = int(r["id"])
            b = before.loc[r["id"]]
            changed = False
            if r["currency"] and r["currency"] != b["currency"]:
                marks.set_currency(engine, rid, r["currency"])
                changed = True
            old_m, old_d = b["mark"], b["valued_on"]
            new_m = None if r["mark"] is None or pd.isna(r["mark"]) else float(r["mark"])
            same_m = (new_m is None and pd.isna(old_m)) or (new_m is not None and not pd.isna(old_m)
                                                            and abs(new_m - float(old_m)) < 1e-9)
            new_v = r["mark_value"]
            if same_m and new_v is not None and not pd.isna(new_v) and abs(float(new_v) - float(b["mark_value"])) > 0.005:
                marks.set_value(engine, rid, float(new_v), r["valued_on"] if r["valued_on"] != old_d else date.today())
                changed = True
            elif not same_m or r["valued_on"] != old_d:
                when = r["valued_on"] if r["valued_on"] != old_d else (date.today() if not same_m else old_d)
                marks.save(engine, rid, new_m, when)
                changed = True
            n_ += changed
        from core import db
        db.record_valuations(engine)                 # each new mark also goes into the valuation history
        st.success(f"Saved {n_} holding(s).")
        st.rerun()


def history(engine, key: str) -> None:
    """Pick an illiquid holding to see and edit its past values (used for the monthly history)."""
    from core import db
    from core.ui import mask_frame, shown
    mk = marks.table(engine, with_funds=True)      # commitment funds too: their value on past dates
    if mk.empty:
        return
    st.markdown("#### Valuation history")
    st.caption("Click a holding to open its past values: one row per date, in the holding's own currency. "
               "They value it month by month in the Dashboard's history; each new mark is added here "
               "automatically. You can paste rows from a spreadsheet into the table.")
    vh = db.read_table(engine, db.valuation_history)
    counts = vh.groupby("item_id").agg(entries=("id", "size"), since=("valued_on", "min")) if not vh.empty \
        else pd.DataFrame(columns=["entries", "since"])
    mk = mk.sort_values(["holder", "label"], na_position="last").reset_index(drop=True)
    view = pd.DataFrame({"account": mk["holder"], "holding": mk["label"], "currency": mk["currency"],
                         "value": mk["value"],
                         "entries": mk["id"].map(counts["entries"]).fillna(0).astype(int) if len(counts) else 0,
                         "since": mk["id"].map(counts["since"]) if len(counts) else None})
    if not shown():
        view = mask_frame(view, ["value"])
    ev = st.dataframe(view, hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row",
                      key=key, column_config={"value": st.column_config.NumberColumn("current value",
                                                                                     format="accounting"),
                                              "since": st.column_config.DateColumn("first value",
                                                                                   format="DD MMM YYYY")})
    sel = ev.selection.rows if ev is not None and hasattr(ev, "selection") else []
    if sel:
        it = mk.iloc[sel[0]]
        _history_dialog(engine, int(it["id"]), str(it["label"]), str(it["currency"]), key)


@st.dialog("Valuation history", width="large")
def _history_dialog(engine, item_id: int, label: str, ccy: str, key: str) -> None:
    from core import db
    from core.ui import amount_editor
    st.markdown(f"**{label}** · values in {ccy}")
    vh = db.read_table(engine, db.valuation_history)
    rows = vh[vh["item_id"] == item_id][["valued_on", "value", "notes"]] if not vh.empty else \
        pd.DataFrame(columns=["valued_on", "value", "notes"])
    rows = rows.assign(valued_on=pd.to_datetime(rows["valued_on"]).dt.date).sort_values("valued_on",
                                                                                         ascending=False)
    ed = amount_editor(rows.reset_index(drop=True), ["value"], num_rows="dynamic", hide_index=True,
                       width="stretch", key=f"{key}_{item_id}_ed",
                       column_config={
                           "valued_on": st.column_config.DateColumn("date", format="DD MMM YYYY", required=True),
                           "value": st.column_config.NumberColumn(f"value ({ccy})", format="accounting",
                                                                  required=True),
                           "notes": st.column_config.TextColumn("notes")})
    if ed is not None and st.button("Save history", type="primary", key=f"{key}_{item_id}_save"):
        _save(engine, item_id, ed)
    with st.expander("Paste rows"):
        txt = st.text_area("One row per line: date, value (optionally notes), separated by tab or ;",
                           key=f"{key}_{item_id}_paste", height=160,
                           placeholder="2026-03-31\t1000\n31/12/2025; 950")
        replace = st.checkbox("Replace the whole history with these rows", key=f"{key}_{item_id}_repl")
        if st.button("Add rows", key=f"{key}_{item_id}_add"):
            new, bad = marks.parse_history(txt)
            if bad:
                st.error("Couldn't read: " + " | ".join(bad[:5]))
            elif new:
                old = [] if replace else rows.to_dict("records")
                days = {r["valued_on"] for r in new}
                keep = [r for r in old if r["valued_on"] not in days]
                _save(engine, item_id, pd.DataFrame(keep + new))


def _save(engine, item_id: int, rows: pd.DataFrame) -> None:
    from core import db
    latest = db.save_valuation_history(engine, item_id, rows)
    cur = marks.table(engine, with_funds=True)
    cur = cur[cur["id"] == item_id]
    if latest and (cur.empty or pd.isna(cur["valued_on"].iloc[0])
                   or pd.Timestamp(cur["valued_on"].iloc[0]).date() <= latest[0]):
        marks.set_value(engine, item_id, latest[1], latest[0])   # the latest value is the current one
    st.success("Saved.")
    st.rerun()
