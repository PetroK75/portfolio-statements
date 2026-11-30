"""Saxo — "Aggregated Amounts" Excel export (SaxoTraderGO / SaxoInvestor).

One workbook, sheets used:
  Aggregated Amounts   every booking + daily snapshots, one row per
                       (date, booking account, amount type, instrument)
  Performance          daily account value (client currency)

What the file has / lacks
  + daily market value per holding ("Position Values"), cash and accruals per
    currency sub-account, every cash booking (trades, fees, dividends, tax,
    interest, deposits), Saxo's own account value per day
  - no quantities, no ISINs, no transaction ids. Instruments are identified by
    Saxo's UIC; cost basis is derived from net cash invested and flagged.

Amount columns: "Amount" is in the instrument's currency, "Amount Account
Currency" in the booking sub-account's currency, "Amount Client Currency" in
the client's reporting currency.
"""
from __future__ import annotations

import io
import re
import zipfile
from collections import defaultdict
from datetime import date, datetime
from typing import Dict, List, Optional

from core.models import CashBalance, Check, ParsedStatement, Position, Transaction

BANK = "Saxo"
NAME = "saxo_aggregated_amounts_xlsx"
SHEET = "Aggregated Amounts"

# Amount types that are bookings (cash moved) → our transaction types.
TX_MAP = {
    "Share Amount": "trade",
    "Mutual Funds Traded Value": "trade",
    "Premium": "trade",
    "Commission": "fee",
    "Exchange Fee": "fee",
    "Swiss Stamp Duty Foreign": "fee",
    "Swiss Stamp Duty Domestic": "fee",
    "Client Custody Fee": "fee",
    "Client Carrying Cost": "fee",
    "Client Commission Credit": "fee",
    "Corporate Actions - Cash Dividends": "dividend",
    "Corporate Actions - Withholding Tax": "withholding_tax",
    "Swiss Withholding Tax Interest": "withholding_tax",
    "Client Interest": "interest",
    "Cancel Client Interest": "interest",
    "Cash Amount": "cash",
    "CurrencyConversion": "fx",
    "Settled Amount": "fx",
    "Security Transfers & Position Corrections": "corporate_action",
}
# Bookings that make up the cost of a holding (instrument currency).
COST_TYPES = {"Share Amount", "Mutual Funds Traded Value", "Premium", "Commission", "Exchange Fee",
              "Swiss Stamp Duty Foreign", "Swiss Stamp Duty Domestic", "Client Commission Credit"}
# Not bookings: daily snapshots / analytics. Used for the snapshot, not as transactions.
SNAPSHOT_TYPES = {"Position Values", "Cash", "Accruals"}

EXCHANGE_CCY = {
    "xetr": "EUR", "xams": "EUR", "xpar": "EUR", "xmil": "EUR", "xmad": "EUR", "xbru": "EUR",
    "xhel": "EUR", "xwbo": "EUR", "xdub": "EUR", "xnas": "USD", "xnys": "USD", "arcx": "USD",
    "bats": "USD", "xcbf": "USD", "xcbo": "USD", "xvtx": "CHF", "xswx": "CHF", "xlon": "GBP",
    "xtse": "CAD", "xsto": "SEK", "xcse": "DKK", "xosl": "NOK", "xasx": "AUD", "xhkg": "HKD",
}
YAHOO_SUFFIX = {
    "xetr": ".DE", "xams": ".AS", "xpar": ".PA", "xmil": ".MI", "xmad": ".MC", "xbru": ".BR",
    "xhel": ".HE", "xwbo": ".VI", "xdub": ".IR", "xnas": "", "xnys": "", "arcx": "", "bats": "",
    "xvtx": ".SW", "xswx": ".SW", "xlon": ".L", "xtse": ".TO", "xsto": ".ST", "xcse": ".CO",
    "xosl": ".OL", "xasx": ".AX", "xhkg": ".HK",
}
REQUIRED = ["Date", "Booking Account ID", "Account Currency", "Client Currency", "Amount Type Name",
            "Unified Instrument Code (UIC)", "Amount", "Amount Account Currency", "Amount Client Currency"]


def suggest_yahoo(symbol: Optional[str]) -> Optional[str]:
    """'EXS1:xetr' -> 'EXS1.DE', 'BRK.B:xnys' -> 'BRK-B'. A suggestion only."""
    if not symbol or ":" not in symbol:
        return None
    sym, ex = symbol.rsplit(":", 1)
    ex = ex.lower()
    if ex not in YAHOO_SUFFIX:
        return None
    suffix = YAHOO_SUFFIX[ex]
    if suffix == "":
        sym = sym.replace(".", "-").replace("_", "-")
    return f"{sym.upper()}{suffix}"


def _date(v) -> Optional[date]:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v or "").strip()
    for fmt in ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def sniff(raw: bytes, file_name: str = "") -> bool:
    if not raw[:2] == b"PK":
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            wbxml = z.read("xl/workbook.xml").decode("utf-8", "replace")
    except Exception:
        return False
    return 'name="Aggregated Amounts"' in wbxml


def _open(raw: bytes):
    import openpyxl
    return openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)


def parse(raw: bytes, file_name: str = "") -> ParsedStatement:
    wb = _open(raw)
    if SHEET not in wb.sheetnames:
        raise ValueError(f"Sheet '{SHEET}' not found")
    rows = wb[SHEET].iter_rows(values_only=True)
    header = [str(h).strip() if h is not None else "" for h in next(rows)]
    missing = [c for c in REQUIRED if c not in header]
    if missing:
        raise ValueError(f"Missing columns: {', '.join(missing)}")
    ix = {h: i for i, h in enumerate(header)}

    def g(r, col):
        i = ix.get(col)
        return r[i] if i is not None and i < len(r) else None

    warnings: List[str] = []
    client_ccy = None
    account_refs = set()
    dmin: Optional[date] = None
    dmax: Optional[date] = None

    # instrument reference + currency votes
    inst: Dict[int, dict] = {}
    ccy_votes: Dict[int, Dict[str, int]] = defaultdict(lambda: defaultdict(int))

    # latest snapshot per key: key -> [date, sum_instr, sum_acct, sum_client, acct_ccy]
    pv: Dict[int, list] = {}
    cash: Dict[str, list] = {}
    accr: Dict[str, list] = {}

    cost_flows: Dict[int, float] = defaultdict(float)
    transferred: set = set()
    rebuilt_cash: Dict[str, float] = defaultdict(float)  # per booking account, account ccy
    txs: List[Transaction] = []

    def snap(store, key, d, a, aa, ac, accy):
        cur = store.get(key)
        if cur is None or d > cur[0]:
            store[key] = [d, a, aa, ac, accy]
        elif d == cur[0]:
            cur[1] += a; cur[2] += aa; cur[3] += ac

    for r in rows:
        t = g(r, "Amount Type Name")
        if not t:
            continue
        d = _date(g(r, "Date"))
        if d is None:
            continue
        dmin = d if dmin is None or d < dmin else dmin
        dmax = d if dmax is None or d > dmax else dmax
        book = str(g(r, "Booking Account ID") or "")
        account_refs.add(book.split("/")[0])
        accy = str(g(r, "Account Currency") or "").upper()
        client_ccy = client_ccy or str(g(r, "Client Currency") or "").upper() or None
        uic = int(_f(g(r, "Unified Instrument Code (UIC)")))
        a, aa, ac = _f(g(r, "Amount")), _f(g(r, "Amount Account Currency")), _f(g(r, "Amount Client Currency"))
        sym = g(r, "Instrument Symbol")

        if uic and sym:
            if uic not in inst:
                inst[uic] = {"symbol": str(sym), "description": str(g(r, "Instrument Description") or sym),
                             "asset_type": str(g(r, "Asset type") or "")}
            if a and abs(a - aa) < 1e-9:
                ccy_votes[uic][accy] += 1

        if t == "Position Values" and uic:
            snap(pv, uic, d, a, aa, ac, accy)
        elif t == "Cash":
            snap(cash, book, d, a, aa, ac, accy)
        elif t == "Accruals":
            snap(accr, book, d, a, aa, ac, accy)

        if t in COST_TYPES and uic:
            cost_flows[uic] += a
        if t == "Security Transfers & Position Corrections" and uic:
            transferred.add(uic)
        if t in TX_MAP:
            if str(g(r, "Affects Balance") or "").lower() == "yes" or t == "CurrencyConversion":
                rebuilt_cash[book] += aa
            kind = TX_MAP[t]
            if kind == "trade":
                kind = "buy" if aa < 0 else "sell"
            elif kind == "cash":
                kind = "deposit" if aa > 0 else "withdrawal"
            info = inst.get(uic, {}) if uic else {}
            txs.append(Transaction(
                trade_date=d, tx_type=kind, currency=accy, amount=aa,
                instrument_key=f"Saxo:{uic}" if uic and sym else None,
                symbol=info.get("symbol"),
                description=f"{t}" + (f": {info.get('description')}" if info else ""),
            ))

    if dmax is None:
        raise ValueError("No dated rows found")

    # ---- holdings on the last snapshot date
    pv_date = max((v[0] for v in pv.values()), default=None)
    positions: List[Position] = []
    pv_client_total = 0.0
    for uic, (d, a, aa, ac, accy) in pv.items():
        if d != pv_date or abs(aa) < 0.005:
            continue
        info = inst.get(uic, {"symbol": str(uic), "description": str(uic), "asset_type": ""})
        votes = ccy_votes.get(uic)
        ex = info["symbol"].rsplit(":", 1)[-1].lower() if ":" in info["symbol"] else ""
        if votes:
            ccy, mv = max(votes, key=votes.get), a
        elif ex in EXCHANGE_CCY:
            ccy, mv = EXCHANGE_CCY[ex], a
        else:
            ccy, mv = accy, aa
        is_option = "Option" in info["asset_type"]
        net = -cost_flows.get(uic, 0.0)
        if uic in transferred:
            cost = None
            warnings.append(f"{info['symbol']}: transferred in — cost unknown, add an override.")
        elif is_option or net > 0:
            cost = net
        else:
            cost = None
            warnings.append(f"{info['symbol']}: cost can't be derived from cash flows — add an override.")
        positions.append(Position(
            instrument_key=f"Saxo:{uic}", symbol=info["symbol"], description=info["description"],
            asset_class=info["asset_type"], currency=ccy, quantity=None,
            cost_basis=cost, market_value=mv,
        ))
        pv_client_total += ac

    # ---- cash per currency (latest per booking account)
    cash_by_ccy: Dict[str, float] = defaultdict(float)
    cash_client_total = 0.0
    cash_date = max((v[0] for v in cash.values()), default=None)
    for book, (d, a, aa, ac, accy) in cash.items():
        if d != cash_date:
            continue
        cash_by_ccy[accy] += aa
        cash_client_total += ac
    accr_client_total = sum(v[3] for v in accr.values() if v[0] == max(x[0] for x in accr.values()))

    # ---- Saxo's own account value
    perf_value, perf_date = None, None
    if "Performance" in wb.sheetnames:
        prow = wb["Performance"].iter_rows(values_only=True)
        ph = [str(h).strip() if h else "" for h in next(prow)]
        if "Date" in ph and "AccountValueTimeSeries" in ph:
            di, vi = ph.index("Date"), ph.index("AccountValueTimeSeries")
            for r in prow:
                d = _date(r[di])
                if d and (perf_date is None or d >= perf_date):
                    perf_date, perf_value = d, _f(r[vi])

    checks: List[Check] = []
    ccy = client_ccy or "EUR"
    if perf_value is not None and perf_date == pv_date:
        actual = pv_client_total + cash_client_total + accr_client_total
        checks.append(Check(
            f"Account value {perf_date} ({ccy})", perf_value, actual,
            tolerance=max(5.0, abs(perf_value) * 0.001),
            note="Holdings + cash + accruals on the last day vs Saxo's Performance account value"))
    else:
        checks.append(Check(f"Account value ({ccy})", perf_value, None,
                            note="Performance sheet missing or ends on a different day than the holdings"))
    for book, total in sorted(rebuilt_cash.items()):
        snapv = cash.get(book)
        if snapv and snapv[0] == cash_date:
            checks.append(Check(
                f"Cash rebuilt from bookings ({snapv[4]})", snapv[2], total, tolerance=1.0, blocking=False,
                note="Sum of all bookings vs Saxo's cash balance. Only matches if the file starts at account opening."))

    if len(account_refs) > 1:
        warnings.append(f"File contains {len(account_refs)} client accounts; they are combined.")
    if pv_date and pv_date < dmax:
        warnings.append(f"Holdings snapshot is from {pv_date}, file runs to {dmax}.")

    return ParsedStatement(
        bank=BANK, account_ref=sorted(account_refs)[0] if account_refs else "unknown",
        base_currency=ccy, period_start=dmin, period_end=pv_date or dmax,
        positions=positions, cash=[CashBalance(c, v) for c, v in sorted(cash_by_ccy.items())],
        transactions=txs, checks=checks, warnings=warnings,
        totals={"account_value": perf_value or 0.0, "accruals_client_ccy": accr_client_total},
    )
