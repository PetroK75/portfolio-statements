import io
from datetime import date, datetime

import openpyxl

from core.parsers import detect, property_ledger


def _xlsx():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Master"
    ws.append(["Some notes above the table"])
    ws.append([])
    ws.append(["Date", "Ledger", "Account", "Description", "Type 1", "Type 2", "Amount", "Balance"])
    rows = [
        (datetime(2020, 1, 5), "Actual", "Old Bank", "Loan drawn", "Debt", "Mortgage", 300000, None),
        (datetime(2020, 1, 5), "Actual", "Old Bank", "Purchase", "Purchase", "Price", -300000, None),
        (datetime(2021, 3, 1), "Actual", "Offset Acct", "Cash in", "Funding", "Cash", 50000, 50000),
        (datetime(2021, 4, 1), "Actual", "Offset Acct", "Repayment", "Debt", "Mortgage Repayment", -2000, 48000),
        (datetime(2021, 4, 1), "Actual", "Offset Acct", "Interest", "Running PL", "Mortgage Interest", -500, 47500),
        (datetime(2021, 5, 1), "Budget", "Offset Acct", "Budget line", "Running PL", "Service Charge", -999, None),
        (datetime(2099, 1, 1), "Actual", "Offset Acct", "Future", "Running PL", "Rent", 100, 47600),
    ]
    for r in rows:
        ws.append(list(r))
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def test_property_ledger():
    raw = _xlsx()
    assert detect(raw, "ledger.xlsx") is property_ledger
    ps = property_ledger.parse(raw, today=date(2026, 12, 10))
    assert ps.account_ref == "Offset Acct" and ps.bank == "Property"
    assert len(ps.transactions) == 3                       # budget and future lines left out
    assert ps.cash[0].amount == 47500 and all(c.status == "ok" for c in ps.checks)
    assert ps.positions[0].market_value == -298000         # 300,000 drawn - 2,000 repaid
    assert ps.transactions[1].note == "Mortgage Repayment"
