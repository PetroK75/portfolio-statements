"""Payments in/out: suggest pairs that look like transfers between your own accounts."""
from __future__ import annotations

from typing import List

import pandas as pd

CATEGORIES = ["own transfer", "income", "spending", "tax", "gift", "other"]


def suggest_pairs(p: pd.DataFrame, days: int = 5, tolerance: float = 0.01) -> List[dict]:
    """A withdrawal in one account and a deposit in another, same currency, amounts within
    `tolerance` (1%) and dates within `days`. Each payment is used at most once; the closest
    match (amount, then date) wins. Only payments without a label are considered."""
    if p.empty:
        return []
    free = p[p["label"].isna() | (p["label"].astype(str).str.strip() == "")]
    outs = free[free["amount"] < 0]
    ins = free[free["amount"] > 0]
    cands = []
    for o in outs.itertuples():
        for i in ins.itertuples():
            if i.account_id == o.account_id or i.currency != o.currency:
                continue
            gap = abs((pd.Timestamp(i.trade_date) - pd.Timestamp(o.trade_date)).days)
            diff = abs(abs(o.amount) - i.amount) / max(abs(o.amount), 1e-9)
            if gap <= days and diff <= tolerance:
                cands.append((diff, gap, o, i))
    used, out = set(), []
    for diff, gap, o, i in sorted(cands, key=lambda c: (c[0], c[1])):
        if o.id in used or i.id in used:
            continue
        used |= {o.id, i.id}
        out.append({"out_id": o.id, "in_id": i.id, "currency": o.currency, "amount": i.amount,
                    "out_date": o.trade_date, "in_date": i.trade_date,
                    "out_account": f"{o.bank} {o.account_ref}", "in_account": f"{i.bank} {i.account_ref}",
                    "out_account_id": o.account_id, "in_account_id": i.account_id,
                    "out_fp": o.fingerprint, "in_fp": i.fingerprint, "amount_diff": diff, "days_apart": gap})
    return out
