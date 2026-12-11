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
        st.success(f"Saved {n_} holding(s).")
        st.rerun()
