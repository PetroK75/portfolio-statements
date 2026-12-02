"""Payments in/out: suggest pairs that look like transfers between your own accounts."""
from __future__ import annotations

from typing import Callable, List, Optional

import re

import pandas as pd

CATEGORIES = ["own transfer", "income", "spending", "illiquid investment", "tax", "gift", "other"]
ILLIQUID = "illiquid investment"
# counterparties that are private-fund vehicles (capital calls / distributions): feeder funds and
# Luxembourg special limited partnerships (SCSp). Any other payment can be set to this category by hand.
ILLIQUID_NAMES = re.compile(r"\b(feeder|scsp)\b", re.I)
NO_NAME = "counterparty not given"


def _blank(v) -> bool:
    return v is None or (isinstance(v, float) and pd.isna(v)) or not str(v).strip()


def with_defaults(p: pd.DataFrame) -> pd.DataFrame:
    """Fill labels the statement already gives, without saving them:
    - card expenses: label = merchant, category = spending
    - payments where the bank names the counterparty (description 'Debit: <name>'):
      label = that name; private-fund vehicles (feeder / SCSp) -> illiquid investment
    Your own saved labels always win. Adds 'auto' (True where a default was used)."""
    if p.empty:
        out = p.copy()
        out["auto"] = pd.Series(dtype=bool)
        return out
    out = p.copy()
    auto = []
    labels, cats = list(out["label"]), list(out["category"])
    for i, r in enumerate(out.itertuples()):
        desc = str(r.description or "")
        lab, cat, used = labels[i], cats[i], False
        name = None
        if r.tx_type == "expense":
            name = desc.split(": ", 1)[1] if desc.startswith("Card: ") else desc
            if _blank(cat):
                cat, used = "spending", True
        elif ": " in desc and NO_NAME not in desc and getattr(r, "bank", None) == "SQ":
            name = desc.split(": ", 1)[1].strip()
        if name and ILLIQUID_NAMES.search(name) and _blank(cat):
            cat, used = ILLIQUID, True
        if name and _blank(lab):
            lab, used = name, True
        labels[i], cats[i] = lab, cat
        auto.append(used)
    out["label"], out["category"], out["auto"] = labels, cats, auto
    return out


def illiquid_holdings(p: pd.DataFrame) -> list:
    """One illiquid holding per fund (label, case-insensitive) and currency from payments
    categorised as illiquid investments: cost = paid in minus distributions received."""
    if p.empty:
        return []
    x = p[p["category"] == ILLIQUID]
    if x.empty:
        return []
    x = x.assign(key=x["label"].astype(str).str.strip().str.upper())
    out = []
    for (k, ccy), g in x.groupby(["key", "currency"]):
        g = g.sort_values("trade_date")
        out.append({"label": str(g["label"].iloc[0]).strip(), "currency": ccy, "cost": -float(g["amount"].sum()),
                    "last_date": pd.Timestamp(g["trade_date"].iloc[-1]).date(), "payments": len(g)})
    return out


def suggest_pairs(p: pd.DataFrame, days: int = 5, tolerance: float = 0.01, fx_tolerance: float = 0.02,
                  to_gbp: Optional[Callable] = None) -> List[dict]:
    """A withdrawal in one account and a deposit in another within `days`.

    Same currency: amounts within `tolerance` (1%).
    Different currencies (money converted on the way): both sides converted to GBP at the
    rate on their own date with `to_gbp(amount, ccy, date)`; within `fx_tolerance` (2%, to
    allow for the bank's FX margin).
    Each payment is used at most once; the closest match (amount, then date) wins. Only
    payments without a label are considered."""
    if p.empty:
        return []
    free = p[(p["label"].isna() | (p["label"].astype(str).str.strip() == ""))
             & (p["tx_type"] != "expense" if "tx_type" in p else True)]
    outs = free[free["amount"] < 0]
    ins = free[free["amount"] > 0]
    cands = []
    for o in outs.itertuples():
        for i in ins.itertuples():
            if i.account_id == o.account_id:
                continue
            gap = abs((pd.Timestamp(i.trade_date) - pd.Timestamp(o.trade_date)).days)
            if gap > days:
                continue
            if i.currency == o.currency:
                diff = abs(abs(o.amount) - i.amount) / max(abs(o.amount), 1e-9)
                if diff <= tolerance:
                    cands.append((diff, gap, o, i, None))
            elif to_gbp is not None:
                a = to_gbp(abs(o.amount), o.currency, pd.Timestamp(o.trade_date).date())
                b = to_gbp(i.amount, i.currency, pd.Timestamp(i.trade_date).date())
                if a and b:
                    diff = abs(a - b) / max(a, 1e-9)
                    if diff <= fx_tolerance:
                        cands.append((diff, gap, o, i, f"{o.currency} → {i.currency}"))
    used, out = set(), []
    for diff, gap, o, i, conv in sorted(cands, key=lambda c: (c[0], c[1])):
        if o.id in used or i.id in used:
            continue
        used |= {o.id, i.id}
        out.append({"out_id": o.id, "in_id": i.id, "currency": o.currency, "amount": i.amount,
                    "out_amount": o.amount, "out_currency": o.currency, "in_currency": i.currency,
                    "conversion": conv, "out_date": o.trade_date, "in_date": i.trade_date,
                    "out_account": getattr(o, "account_name", None) or f"{o.bank} {o.account_ref}",
                    "in_account": getattr(i, "account_name", None) or f"{i.bank} {i.account_ref}",
                    "out_account_id": o.account_id, "in_account_id": i.account_id,
                    "out_fp": o.fingerprint, "in_fp": i.fingerprint, "amount_diff": diff, "days_apart": gap})
    return out
