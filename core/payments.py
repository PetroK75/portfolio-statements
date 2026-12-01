"""Payments in/out: suggest pairs that look like transfers between your own accounts."""
from __future__ import annotations

from typing import Callable, List, Optional

import pandas as pd

CATEGORIES = ["own transfer", "income", "spending", "tax", "gift", "other"]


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
    free = p[p["label"].isna() | (p["label"].astype(str).str.strip() == "")]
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
                    "out_account": f"{o.bank} {o.account_ref}", "in_account": f"{i.bank} {i.account_ref}",
                    "out_account_id": o.account_id, "in_account_id": i.account_id,
                    "out_fp": o.fingerprint, "in_fp": i.fingerprint, "amount_diff": diff, "days_apart": gap})
    return out
