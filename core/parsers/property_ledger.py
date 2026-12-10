"""A property ledger kept in your own workbook: a table (on any sheet, starting at any row) with
columns Date, Ledger (Actual / Budget), Account, Description, Type 1, Type 2, Amount and Balance.

What's imported:
- the account that is still in use (the one with the latest entry) as a cash account: its Actual
  entries become payments (labelled with Type 2) and its last running Balance is the cash;
- the mortgage as a negative holding: every 'Debt' entry in the ledger added up (draws positive,
  repayments negative), across all lenders over time.
Budget lines and entries dated after today are left out."""
from __future__ import annotations

import io
from datetime import date
from typing import List, Optional

import pandas as pd

from core.models import CashBalance, Check, ParsedStatement, Position, Transaction

BANK = "Property"
NAME = "property_ledger_xlsx"
REQUIRED = {"date", "ledger", "account", "description", "type 1", "type 2", "amount", "balance"}


def _find_table(raw: bytes) -> Optional[pd.DataFrame]:
    if raw[:2] != b"PK":
        return None
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception:
        return None
    for ws in wb.worksheets:
        for i, row in enumerate(ws.iter_rows(max_row=200, values_only=True)):
            labels = {str(c).strip().lower(): j for j, c in enumerate(row) if isinstance(c, str)}
            if REQUIRED <= set(labels):
                cols = sorted(labels.items(), key=lambda kv: kv[1])
                data = []
                for r in ws.iter_rows(min_row=i + 2, values_only=True):
                    data.append({k: (r[j] if j < len(r) else None) for k, j in cols})
                return pd.DataFrame(data)
    return None


def sniff(raw: bytes, file_name: str = "") -> bool:
    return _find_table(raw) is not None


def parse(raw: bytes, file_name: str = "", today: Optional[date] = None) -> ParsedStatement:
    d = _find_table(raw)
    if d is None:
        raise ValueError("No ledger table found (needs Date, Ledger, Account, Description, Type 1, Type 2, "
                         "Amount, Balance).")
    today = today or date.today()
    d["date"] = pd.to_datetime(d["date"], errors="coerce")
    d["amount"] = pd.to_numeric(d["amount"], errors="coerce")
    d["balance"] = pd.to_numeric(d["balance"], errors="coerce")
    d = d[d["date"].notna() & d["amount"].notna()]
    d = d[d["ledger"].astype(str).str.strip().str.lower().eq("actual") & (d["date"].dt.date <= today)].copy()
    d["account"] = d["account"].astype(str).str.strip()
    if d.empty:
        raise ValueError("The ledger has no actual entries up to today.")

    active = d.sort_values("date")["account"].iloc[-1]          # the account still in use
    a = d[d["account"] == active].sort_values("date", kind="stable")
    txs: List[Transaction] = []
    for r in a.itertuples():
        desc = " ".join(str(r.description).split()) if isinstance(r.description, str) else ""
        label = str(d.at[r.Index, "type 2"]).strip() if pd.notna(d.at[r.Index, "type 2"]) else None
        txs.append(Transaction(
            trade_date=r.date.date(), tx_type="deposit" if r.amount > 0 else "withdrawal", currency="GBP",
            amount=float(r.amount), description=desc,
            external_id=f"{r.date.date().isoformat()}|{r.amount:.2f}|{desc}|{label or ''}", note=label))

    bal = a.dropna(subset=["balance"])
    closing = float(bal["balance"].iloc[-1]) if not bal.empty else float(a["amount"].sum())
    checks = [Check("cash balance = sum of the account's entries", closing, float(a["amount"].sum()),
                    tolerance=1.0, note="running Balance column vs. the entries added up")]
    debt = d[d["type 1"].astype(str).str.strip().str.lower() == "debt"]
    mortgage = round(float(debt["amount"].sum()), 2)
    positions = []
    if not debt.empty and abs(mortgage) > 0.5:
        positions.append(Position(
            instrument_key=f"{BANK}:{active}:MORTGAGE", symbol="Mortgage",
            description="Mortgage outstanding (draws less repayments, from the ledger)", asset_class="Loan",
            currency="GBP", quantity=None, market_value=-mortgage))
    return ParsedStatement(bank=BANK, account_ref=active, base_currency="GBP",
                           period_start=a["date"].min().date(), period_end=a["date"].max().date(),
                           positions=positions, cash=[CashBalance("GBP", closing)], transactions=txs,
                           checks=checks)
