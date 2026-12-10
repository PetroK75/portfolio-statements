"""Wise multi-currency account statement (Excel or CSV) with columns
Date, Description, Value, Balance, Account Name, Currency — one row per movement, the
balance running per currency account. Extra category columns you add (e.g. 'Desc 3') are
kept as the payment's label."""
from __future__ import annotations

import io
import re
from datetime import date
from typing import List, Optional

import pandas as pd

from core.models import CashBalance, Check, ParsedStatement, Transaction

BANK = "Wise"
NAME = "wise_statement"
REQUIRED = {"date", "description", "value", "balance", "account name", "currency"}
LABEL_COLUMNS = ["desc 3", "category", "label", "comment", "note"]


def _frame(raw: bytes, file_name: str = "") -> Optional[pd.DataFrame]:
    try:
        if raw[:2] == b"PK":
            d = pd.read_excel(io.BytesIO(raw))
        else:
            d = pd.read_csv(io.BytesIO(raw))
    except Exception:
        return None
    d.columns = [str(c).strip().lower() for c in d.columns]
    return d if REQUIRED <= set(d.columns) else None


def sniff(raw: bytes, file_name: str = "") -> bool:
    return _frame(raw, file_name) is not None


def _account(name: str) -> str:
    """'ACME LTD GBP' -> 'ACME LTD' (one Wise account, several currency balances)."""
    return re.sub(r"\s+[A-Z]{3}$", "", str(name).strip())


def parse(raw: bytes, file_name: str = "") -> ParsedStatement:
    d = _frame(raw, file_name)
    if d is None:
        raise ValueError("Not a Wise statement (needs Date, Description, Value, Balance, Account Name, Currency).")
    d = d.copy()
    iso = d["date"].astype(str).str.match(r"^\d{4}-\d{2}-\d{2}")
    d["when"] = pd.to_datetime(d["date"].where(iso), errors="coerce")             # 2024-01-05 ...
    d.loc[~iso, "when"] = pd.to_datetime(d.loc[~iso, "date"], errors="coerce", dayfirst=True)  # 05/01/2024
    d = d[d["when"].notna() & pd.to_numeric(d["value"], errors="coerce").notna()].copy()
    d["value"] = pd.to_numeric(d["value"], errors="coerce")
    d["balance"] = pd.to_numeric(d["balance"], errors="coerce")
    d["currency"] = d["currency"].astype(str).str.strip().str.upper()
    names = sorted({_account(n) for n in d["account name"].dropna()})
    account_ref = names[0] if len(names) == 1 else " / ".join(names)
    label_col = next((c for c in LABEL_COLUMNS if c in d.columns), None)

    txs: List[Transaction] = []
    for r in d.sort_values("when").itertuples():
        desc = " ".join(str(r.description).split())
        note = None
        if label_col:
            v = getattr(r, label_col.replace(" ", "_"), None) if " " not in label_col else d.at[r.Index, label_col]
            if isinstance(v, str) and v.strip():
                note = v.strip().title()
        txs.append(Transaction(
            trade_date=r.when.date(), tx_type="deposit" if r.value > 0 else "withdrawal",
            currency=r.currency, amount=float(r.value), description=desc,
            external_id=f"{r.when.isoformat()}|{r.currency}|{r.value:.2f}|{desc}", note=note))

    cash, checks = [], []
    for ccy, g in d.sort_values("when").groupby("currency"):
        cash.append(CashBalance(ccy, float(g["balance"].iloc[-1])))
        # running balance: each balance = previous balance + this movement
        bad = int(((g["balance"] - g["balance"].shift(1) - g["value"]).abs() > 0.01).iloc[1:].sum())
        opening = float(g["balance"].iloc[0] - g["value"].iloc[0])
        checks.append(Check(f"{ccy} closing balance = opening + movements", float(g["balance"].iloc[-1]),
                            opening + float(g["value"].sum()), tolerance=0.01,
                            note=f"{len(g)} movements; {bad} row(s) where the running balance doesn't follow"))
    dates = [t.trade_date for t in txs]
    return ParsedStatement(bank=BANK, account_ref=account_ref, base_currency="GBP" if "GBP" in set(d["currency"]) else
                           d["currency"].iloc[0], period_start=min(dates) if dates else None,
                           period_end=max(dates) if dates else date.today(), cash=cash, transactions=txs,
                           checks=checks)
