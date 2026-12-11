"""Shared table formatting: thousands separators everywhere, independent of the
browser's locale (Streamlit's 'localized' format follows the browser)."""
from __future__ import annotations

from typing import Iterable

import pandas as pd
import streamlit as st

GREEN, RED = "#2da44e", "#e5534b"
MASK = "∗∗∗"                     # not plain asterisks: Streamlit would read those as markdown


# ---------- amounts are hidden until you choose to show them (Show amounts, in the sidebar) ----------
def shown() -> bool:
    return bool(st.session_state.get("show_amounts", False))


def amt(text: str) -> str:
    """A formatted amount, or the mask while amounts are hidden."""
    return text if shown() else MASK


def mask_note(text: str) -> str:
    """A check message with the share quantity it mentions ("12.5 sold on …") masked while amounts are hidden."""
    import re
    return text if shown() else re.sub(r"[-\d.,]+(?= sold on)", MASK, text)


def _is_num(s: pd.Series) -> bool:
    return pd.api.types.is_numeric_dtype(s) and not pd.api.types.is_bool_dtype(s)


def mask_frame(df: pd.DataFrame, cols: Iterable[str] = None, keep: Iterable[str] = ()) -> pd.DataFrame:
    """df with the amount columns masked while amounts are hidden. cols: the amount columns
    (default: every numeric column); keep: numeric columns that aren't amounts (counts, rates, %)."""
    if shown() or df is None:
        return df
    keep = set(keep)
    cols = [c for c in (df.columns if cols is None else cols) if c in df.columns and c not in keep
            and (cols is not None or _is_num(df[c]))]
    out = df.copy()
    for c in cols:
        out[c] = out[c].map(lambda v: "" if v is None or (isinstance(v, float) and pd.isna(v)) else MASK).astype(object)
    return out


def mask_config(config: dict, cols: Iterable[str]) -> dict:
    """column_config with the masked columns shown as plain text (number formats don't apply to the mask)."""
    if shown():
        return config
    out = dict(config or {})
    for c in cols:
        v = out.get(c)
        label = v.get("label") if isinstance(v, dict) else (v if isinstance(v, str) else c)
        out[c] = st.column_config.TextColumn(label or c)
    return out


def amount_editor(df: pd.DataFrame, money: Iterable[str], **kw):
    """st.data_editor that hides the amount columns while amounts are hidden.
    Amount columns that can be edited make the grid read-only while hidden and return None, so the caller
    skips saving; when they're all read-only the grid stays usable, but its amount columns come back masked
    (take amounts from the original rows, never from the result)."""
    if shown():
        return st.data_editor(df, **kw)
    money = [c for c in money if c in df.columns]
    disabled = kw.get("disabled")
    editable = [c for c in money if not (disabled is True or (disabled and c in disabled))]
    kw["column_config"] = mask_config(kw.get("column_config") or {}, money)
    if "key" in kw:
        kw["key"] = f"{kw['key']}__hidden"   # separate state, so edits never mix with the real figures
    if editable:                       # shown read-only instead
        view_kw = {k: v for k, v in kw.items() if k in ("hide_index", "width", "height", "column_order", "column_config")}
        st.dataframe(mask_frame(df, money), **view_kw)
        st.caption("Amounts are hidden: press **Show amounts** in the sidebar to see or edit them.")
        return None
    return st.data_editor(mask_frame(df, money), **kw)

EDIT_MONEY = "accounting"        # editable tables: Streamlit's accounting format shows 1,234.00


def _qty(v):
    if not isinstance(v, (int, float)) or pd.isna(v):
        return ""
    return f"{v:,.6f}".rstrip("0").rstrip(".")


def table(df: pd.DataFrame, *, whole: Iterable[str] = (), pct: Iterable[str] = (), qty: Iterable[str] = (),
          rate: Iterable[str] = (), pl: Iterable[str] = (), plain: Iterable[str] = (), height: int = None,
          keep: Iterable[str] = (), **kw):
    """st.dataframe with every number formatted with thousands separators.

    Numeric columns default to 1,234.56; `whole` -> 1,235; `pct` -> 12.34%; `qty` -> trimmed
    (1,000 / 0.5); `rate` -> 6 decimals; `plain` -> left as is (e.g. ids). `pl` columns are
    coloured green (positive) / red (negative). While amounts are hidden every numeric column is masked
    except `pct`, `rate`, `plain` and `keep` (numbers that aren't amounts, e.g. counts)."""
    if df is None:
        return
    whole, pct, qty, rate, pl, plain, keep = map(set, (whole, pct, qty, rate, pl, plain, keep))
    if not shown():
        df = mask_frame(df, keep=pct | rate | plain | keep)
        pl = set()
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
