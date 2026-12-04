"""Opening lots in two currencies: the lot's own (e.g. EUR) and GBP for the Tax page."""
from __future__ import annotations

import re
from typing import Optional

import pandas as pd

CCY_COL = re.compile(r"^(?:probate_value|cost|value)_([a-z]{3})$", re.I)


def from_upload(df: pd.DataFrame) -> pd.DataFrame:
    """currency / cost_ccy from an uploaded lots file: explicit 'currency' + 'cost_ccy'
    columns, or a column like 'probate_value_eur' / 'cost_usd'."""
    out = pd.DataFrame(index=df.index)
    if "currency" in df.columns and "cost_ccy" in df.columns:
        out["currency"] = df["currency"].astype(str).str.upper().where(df["currency"].notna())
        out["cost_ccy"] = pd.to_numeric(df["cost_ccy"], errors="coerce")
        return out
    for c in df.columns:
        m = CCY_COL.match(str(c))
        if m:
            out["currency"] = m.group(1).upper()
            out["cost_ccy"] = pd.to_numeric(df[c], errors="coerce")
            return out
    out["currency"], out["cost_ccy"] = None, None
    return out


def fill_gbp(lots: pd.DataFrame, gbp_per_unit) -> pd.DataFrame:
    """Lots with a cost in their own currency but no GBP cost get it at the lot date's rate.
    gbp_per_unit(ccy, date) -> GBP per 1 unit of ccy (None if unknown)."""
    lots = lots.copy()
    for i, r in lots.iterrows():
        g = r.get("gbp_cost")
        ccy, c = r.get("currency"), r.get("cost_ccy")
        if (g is None or pd.isna(g)) and isinstance(ccy, str) and ccy and c is not None and pd.notna(c):
            if ccy.upper() == "GBP":
                lots.at[i, "gbp_cost"] = float(c)
            else:
                rate = gbp_per_unit(ccy.upper(), pd.Timestamp(r["lot_date"]).date())
                if rate:
                    lots.at[i, "gbp_cost"] = round(float(c) * rate, 2)
    return lots


def implied_rate(r) -> Optional[float]:
    """GBP per 1 unit of the lot's currency implied by its two costs."""
    try:
        return float(r["gbp_cost"]) / float(r["cost_ccy"]) if r["cost_ccy"] else None
    except (TypeError, ValueError, KeyError):
        return None


def gbp_used(r, gbp_per_unit):
    """(GBP cost used by the Tax page, how): the fixed GBP cost if given, else the cost in the
    lot's currency at the lot date's rate. gbp_per_unit(ccy, date) -> GBP per unit."""
    g = r.get("gbp_cost") if hasattr(r, "get") else getattr(r, "gbp_cost", None)
    if g is not None and pd.notna(g):
        return float(g), "fixed GBP"
    ccy = (r.get("currency") if hasattr(r, "get") else getattr(r, "currency", None)) or ""
    c = r.get("cost_ccy") if hasattr(r, "get") else getattr(r, "cost_ccy", None)
    if c is None or pd.isna(c) or not ccy:
        return None, "no cost"
    if str(ccy).upper() == "GBP":
        return float(c), "GBP"
    d = r.get("lot_date") if hasattr(r, "get") else getattr(r, "lot_date")
    rate = gbp_per_unit(str(ccy).upper(), pd.Timestamp(d).date())
    if not rate:
        return None, f"no {ccy} rate"
    return round(float(c) * rate, 2), f"{ccy} at {rate:.5f}"


def currencies(lots: pd.DataFrame) -> set:
    if lots is None or lots.empty or "currency" not in lots:
        return set()
    return {str(c).upper() for c in lots["currency"].dropna() if str(c).strip()} - {"GBP"}
