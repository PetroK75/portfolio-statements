"""Shared table formatting: thousands separators everywhere, independent of the
browser's locale (Streamlit's 'localized' format follows the browser)."""
from __future__ import annotations

from typing import Iterable

import pandas as pd
import streamlit as st

GREEN, RED = "#2da44e", "#e5534b"
EDIT_MONEY = "accounting"        # editable tables: Streamlit's accounting format shows 1,234.00


def _qty(v):
    if not isinstance(v, (int, float)) or pd.isna(v):
        return ""
    return f"{v:,.6f}".rstrip("0").rstrip(".")


def table(df: pd.DataFrame, *, whole: Iterable[str] = (), pct: Iterable[str] = (), qty: Iterable[str] = (),
          rate: Iterable[str] = (), pl: Iterable[str] = (), plain: Iterable[str] = (), height: int = None, **kw):
    """st.dataframe with every number formatted with thousands separators.

    Numeric columns default to 1,234.56; `whole` -> 1,235; `pct` -> 12.34%; `qty` -> trimmed
    (1,000 / 0.5); `rate` -> 6 decimals; `plain` -> left as is (e.g. ids). `pl` columns are
    coloured green (positive) / red (negative)."""
    if df is None:
        return
    whole, pct, qty, rate, pl, plain = map(set, (whole, pct, qty, rate, pl, plain))
    fmts = {}
    for c in df.columns:
        if c in plain or not pd.api.types.is_numeric_dtype(df[c]) or pd.api.types.is_bool_dtype(df[c]):
            continue
        if c in pct:
            fmts[c] = "{:.2%}"
        elif c in qty:
            fmts[c] = _qty
        elif c in rate:
            fmts[c] = "{:.6f}"
        elif c in whole:
            fmts[c] = "{:,.0f}"
        else:
            fmts[c] = "{:,.2f}"
    sty = df.style.format(fmts, na_rep="")
    cols = [c for c in pl if c in df.columns]
    if cols:
        sty = sty.map(lambda v: f"color: {GREEN}" if isinstance(v, (int, float)) and v > 0
                      else (f"color: {RED}" if isinstance(v, (int, float)) and v < 0 else ""), subset=cols)
    if height:
        kw["height"] = height
    kw.setdefault("hide_index", True)
    kw.setdefault("width", "stretch")
    st.dataframe(sty, **kw)
