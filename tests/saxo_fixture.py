"""Builds a synthetic Saxo 'Aggregated Amounts' workbook in memory.
Made-up numbers; same layout as the real export (column names, sheets, d-m-Y dates)."""
import io

import openpyxl

HEADER = [
    "Date", "Booking Account ID", "Account Currency", "Client Currency", "Amount Type Name",
    "Affects Balance", "Asset type", "Unified Instrument Code (UIC)", "Underlying Instrument SubType",
    "Instrument Symbol", "Instrument Description", "Instrument SubType",
    "Underlying Instrument AssetType", "Underlying Instrument Description",
    "Underlying Instrument Symbol", "Underlying Instrument Uic", "Amount",
    "Amount Account Currency", "Amount Client Currency", "Cost type", "Cost subtype",
]
EUR, USD = ("12345/100001", "EUR", 0.94), ("12345/100002", "USD", 0.80)
INST = {
    101: ("EXS1:xetr", "iShares Core DAX", "Etf"),
    202: ("AAPL:xnas", "Apple Inc.", "Stock"),
    303: ("SPXW:xcbf", "S&P 500 Weekly Put", "StockIndexOption"),
    404: ("OLD:xetr", "Old Co", "Stock"),
}


def row(d, acct, t, amount, uic=0, affects="Yes", amount_instr=None):
    book, ccy, fx = acct
    sym, desc, asset = INST.get(uic, (None, None, None))
    a = amount if amount_instr is None else amount_instr
    return [d, book, ccy, "CHF", t, affects, asset, uic, "None", sym, desc, "None",
            asset, desc, sym, uic, a, amount, round(amount * fx, 6), None, None]


ROWS = [
    row("01-10-2026", EUR, "Cash Amount", 30000),
    row("01-10-2026", EUR, "Share Amount", -15000, 101),
    row("01-10-2026", EUR, "Commission", -10, 101),
    row("01-10-2026", EUR, "CurrencyConversion", -9000, affects="No"),
    row("01-10-2026", USD, "CurrencyConversion", 10000, affects="No"),
    row("01-10-2026", USD, "Share Amount", -7500, 202),
    row("01-10-2026", USD, "Commission", -5, 202),
    row("01-10-2026", USD, "Swiss Stamp Duty Foreign", -11.25, 202),
    row("02-10-2026", USD, "Premium", 800, 303),
    row("02-10-2026", USD, "Exchange Fee", -2, 303),
    row("02-10-2026", EUR, "Share Amount", -1000, 404),
    row("03-10-2026", EUR, "Share Amount", 1200, 404),
    row("03-10-2026", USD, "Corporate Actions - Cash Dividends", 12.5, 202),
    row("03-10-2026", USD, "Corporate Actions - Withholding Tax", -1.88, 202),
    row("03-10-2026", EUR, "Client Custody Fee", -3),
    # daily snapshots (not bookings)
    row("02-10-2026", EUR, "Position Values", 15200, 101, "No"),
    row("02-10-2026", USD, "Position Values", 7700, 202, "No"),
    row("02-10-2026", EUR, "Position Values", 1100, 404, "No"),
    row("03-10-2026", EUR, "Position Values", 15500, 101, "No"),
    row("03-10-2026", USD, "Position Values", 8000, 202, "No"),
    row("03-10-2026", USD, "Position Values", -600, 303, "No"),
    row("03-10-2026", EUR, "Net P/L", 300, 101, "No"),
    row("02-10-2026", EUR, "Cash", 1, affects="No"),
    row("03-10-2026", EUR, "Cash", 6187, affects="No"),
    row("03-10-2026", USD, "Cash", 3292.37, affects="No"),
    row("03-10-2026", EUR, "Accruals", 5, affects="No"),
]
ACCOUNT_VALUE = 15500 * 0.94 + 8000 * 0.8 - 600 * 0.8 + 6187 * 0.94 + 3292.37 * 0.8 + 5 * 0.94


def build(rows=None, account_value=ACCOUNT_VALUE) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Aggregated Amounts"
    ws.append(HEADER)
    for r in rows if rows is not None else ROWS:
        ws.append(r)
    perf = wb.create_sheet("Performance")
    perf.append(["Date", "AccumulatedTimeWeightedTimeSeries", "AccountValueTimeSeries",
                 "SecurityTransferTimeSeries", "CashTransferTimeSeries", "% daily returns"])
    perf.append(["02-10-2026", 0, 20000, 0, 0, 0])
    perf.append(["03-10-2026", 0, account_value, 0, 0, 0])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
