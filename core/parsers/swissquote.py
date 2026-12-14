"""Swissquote — transactions export (CSV, ';'-separated).

Columns: Date (dd-mm-yyyy HH:MM:SS); Order #; Transaction; Symbol; Name; ISIN;
Quantity; Unit price; Costs; Accrued Interest; Net Amount; Balance; Currency.

- Cash movements carry a Net Amount and the running Balance of that currency;
  non-cash events (corporate actions, splits, spin-offs, transfers, crypto
  deposits...) show '-' for both.
- Quantities are unsigned for buys/sells (the type gives the direction) and
  signed for corporate actions (e.g. a split removes old and adds new shares).
- The export has no holdings valuation: holdings are rebuilt from quantities and
  valued at live prices (statement value = last trade price until a ticker is mapped).
- Payments in/out (Payment, Credit, Debit, Paying Services): the counterparty is in
  'Name' when Swissquote gives one; the rest are labelled on the Payments page.
- Card spending ('Transaction card', 'Card subscription fee') is booked as 'expense'
  (merchant in 'Name').
- Rows are identified by their content (order #, date and time, type, security, name,
  amounts, balance), not their position, so a longer re-export matches what's saved.
- A column you add headed 'Comment' or 'Note' (or Remark / Memo / Label) becomes the
  transaction's label. Other added columns (e.g. your own workings) are ignored.
- Bond events: 'Coupon' is interest; 'Redemption' comes as two rows (shares removed,
  cash paid) and is booked as one disposal.
- Excel exports with the same columns are read too. Each account is identified by
  the month its history starts, so several Swissquote accounts stay separate.
"""
from __future__ import annotations

import csv
import io
from collections import defaultdict
from datetime import date, datetime
from typing import Dict, List, Optional

from core.models import CashBalance, Check, ParsedStatement, Position, Transaction, instrument_key

BANK = "SQ"
NAME = "swissquote_transactions_csv"
HEADER = ["Date", "Order #", "Transaction", "Symbol", "Name", "ISIN", "Quantity", "Unit price", "Costs",
          "Accrued Interest", "Net Amount", "Balance", "Currency"]

CASH_IN = {"Payment", "Credit", "Reversal (Paying Services)"}
CASH_OUT = {"Debit", "Paying Services", "Paying Services (Reversed)", "Withdrawal"}
SIMPLE = {
    "Dividend": "dividend", "Capital Gain": "dividend",
    "Interest on deposits": "interest", "Interest on debits": "interest", "Interests": "interest",
    "Custody Fees": "fee", "Exchange fees rectif.": "fee", "Charges for securities": "fee",
    "Forex credit": "fx", "Forex debit": "fx", "Fx credit comp.": "fx", "Fx debit comp.": "fx",
    "Forex credit (Reversed)": "fx", "Reversal (Forex credit)": "fx", "Forex debit (Reversed)": "fx",
    "Reversal (Forex debit)": "fx",
}
CARD = {"Transaction card", "Card subscription fee", "Reversal (Transaction card)", "Transaction card (Reversed)"}
# non-cash events that change quantities (sign as given in the file unless noted)
QTY_EVENTS = {"Securities transfer -  In": +1, "Crypto Deposit": +1, "Crypto Withdrawal": -1, "Stock dividend": +1,
              "Transfer out": -1, "Securities transfer - Out": -1, "Securities transfer -  Out": -1,
              "Spin off": 0, "Split": 0, "Exchange of securities": 0, "Corporate Action": 0,
              "Reversal (Corporate Action)": 0, "Rights Distribution": +1, "Worthless Liquidation": 0}


def _num(v: str) -> Optional[float]:
    v = (v or "").strip().replace("'", "")
    if v in ("", "-"):
        return None
    try:
        return float(v)
    except ValueError:
        return None


def _dt(v: str) -> Optional[datetime]:
    for fmt in ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y", "%d.%m.%Y %H:%M:%S", "%d.%m.%Y"):
        try:
            return datetime.strptime(v.strip(), fmt)
        except ValueError:
            pass
    return None


def _xlsx_rows(raw: bytes):
    """Rows of an Excel export as strings, formatted like the CSV (dates dd-mm-yyyy HH:MM:SS)."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    out = []
    for r in wb.worksheets[0].iter_rows(values_only=True):
        cells = []
        for v in r:
            if isinstance(v, datetime):
                cells.append(v.strftime("%d-%m-%Y %H:%M:%S"))
            elif isinstance(v, date):
                cells.append(v.strftime("%d-%m-%Y"))
            elif v is None:
                cells.append("")
            else:
                cells.append(str(v))
        out.append(cells)
    return out


def _is_header(cells) -> bool:
    return "".join(c.replace(" ", "").lower() for c in cells[:7]).startswith("dateorder#transactionsymbolnameisinquantity")


def sniff(raw: bytes, file_name: str = "") -> bool:
    if not raw:
        return False
    if raw[:2] == b"PK":
        try:
            rows = _xlsx_rows(raw)
            return bool(rows) and _is_header(rows[0])
        except Exception:
            return False
    head = raw[:400].decode("utf-8-sig", errors="replace").splitlines()[0]
    return head.replace(" ", "").lower().startswith("date;order#;transaction;symbol;name;isin;quantity")


# Swissquote charges these in the account's base currency
BASE_CCY_HINTS = {"Custody Fees", "Card subscription fee"}   # (interest is charged per currency)


def _base_currency(recs, g) -> Optional[str]:
    """The export doesn't state the base currency: take the currency Swissquote's own
    account fees are charged in; failing that, the currency with the most cash movements."""
    from collections import Counter
    fees = Counter(g(r, "Currency").upper() for _, _, r in recs if g(r, "Transaction") in BASE_CCY_HINTS)
    if fees:
        return fees.most_common(1)[0][0]
    cash = Counter(g(r, "Currency").upper() for _, _, r in recs if _num(g(r, "Net Amount")) is not None)
    return cash.most_common(1)[0][0] if cash else None


def parse(raw: bytes, file_name: str = "") -> ParsedStatement:
    if raw[:2] == b"PK":
        rows = _xlsx_rows(raw)
    else:
        text = raw.decode("utf-8-sig", errors="replace")
        rows = list(csv.reader(io.StringIO(text), delimiter=";"))
    hdr = [h.strip() for h in rows[0]]
    ix = {h: i for i, h in enumerate(hdr)}
    missing = [h for h in HEADER if h not in ix]
    if missing:
        raise ValueError(f"Missing columns: {', '.join(missing)}")

    def g(r, col):
        i = ix[col]
        return r[i].strip() if i < len(r) else ""

    # your comments: added columns headed Comment / Note / Remark / Memo / Label (others are ignored)
    import re as _re
    std = {ix[h] for h in HEADER}
    note_cols = [i for i, h in enumerate(hdr) if i not in std and _re.search(r"comment|note|remark|memo|label", h, _re.I)]

    def note_of(r) -> Optional[str]:
        parts = [r[i].strip() for i in note_cols if i < len(r) and r[i].strip()]
        return " · ".join(parts) or None

    def _n(v):
        x = _num(v)
        return "" if x is None else repr(round(x, 6))

    recs = []
    for n, r in enumerate(rows[1:]):
        if not any(c.strip() for c in r):
            continue
        dt = _dt(g(r, "Date"))
        if dt is None:
            continue
        recs.append((dt, n, r))
    recs.sort(key=lambda x: (x[0], -x[1]))      # oldest first; file is newest first

    warnings: List[str] = []
    txs: List[Transaction] = []
    qty: Dict[str, float] = defaultdict(float)
    cost: Dict[str, float] = defaultdict(float)          # running average-cost (display only)
    info: Dict[str, dict] = {}
    last_price: Dict[str, float] = {}
    cash_sum: Dict[str, float] = defaultdict(float)
    last_balance: Dict[str, float] = {}
    no_cost = set()
    redemptions: Dict[tuple, dict] = {}     # (key, date) -> shares removed / cash paid

    for dt, n, r in recs:
        t = g(r, "Transaction")
        ccy = g(r, "Currency").upper() or "USD"
        isin, sym, name = g(r, "ISIN"), g(r, "Symbol"), g(r, "Name")
        key = instrument_key(BANK, isin, sym) if (isin or sym) else None
        if key:
            info.setdefault(key, {"symbol": sym, "isin": isin if len(isin) == 12 else None, "name": name or sym,
                                  "ccy": ccy})
        q = _num(g(r, "Quantity")) or 0.0
        price = _num(g(r, "Unit price"))
        costs = _num(g(r, "Costs")) or 0.0
        net = _num(g(r, "Net Amount"))
        bal = _num(g(r, "Balance"))
        d = dt.date()
        order = g(r, "Order #")
        if net is not None:
            cash_sum[ccy] += net
        if bal is not None:
            last_balance[ccy] = bal
        # identity from the row's content, so it doesn't change when a re-export has more rows
        ext = "|".join([order, dt.strftime("%Y%m%d%H%M%S"), t, isin or sym, name, _n(g(r, "Quantity")),
                        _n(g(r, "Unit price")), _n(g(r, "Net Amount")), _n(g(r, "Balance")), ccy])
        legacy = f"{order}:{n}"      # what earlier versions used (position in the file)
        n_before = len(txs)

        if t == "Buy" and key:
            qty[key] += q
            cost[key] += -(net or 0.0)
            if price:
                last_price[key] = price
            txs.append(Transaction(d, "buy", ccy, net or 0.0, instrument_key=key, symbol=name or sym,
                                   description=f"Buy {q:g} {sym} @ {price}", quantity=q, price=price, fees=-costs,
                                   external_id=order or ext))
        elif t == "Sell" and key:
            if qty[key] > 0:
                cost[key] -= cost[key] * min(q, qty[key]) / qty[key]
            qty[key] -= q
            if price:
                last_price[key] = price
            txs.append(Transaction(d, "sell", ccy, net or 0.0, instrument_key=key, symbol=name or sym,
                                   description=f"Sell {q:g} {sym} @ {price}", quantity=-q, price=price, fees=-costs,
                                   external_id=order or ext))
        elif t in ("Dividend", "Capital Gain") and price and q:
            # Swissquote books dividends net of foreign tax: unit price x quantity is the gross,
            # the difference (also shown as 'Costs') is the tax withheld at source
            gross = round(q * price, 2)
            amt = net or 0.0
            txs.append(Transaction(d, "dividend", ccy, gross if gross >= amt else amt, instrument_key=key,
                                   symbol=name or sym or None, description=f"{t} (gross)" + (f": {name}" if name else ""),
                                   external_id=ext))
            wht = round(amt - gross, 2)
            if wht < -0.005:
                txs.append(Transaction(d, "withholding_tax", ccy, wht, instrument_key=key, symbol=name or sym or None,
                                       description="Foreign tax withheld" + (f": {name}" if name else ""),
                                       external_id=ext + ":wht"))
        elif t in CARD:
            txs.append(Transaction(d, "expense", ccy, net or 0.0,
                                   description=(f"Card: {name}" if name else t) if t != "Card subscription fee" else t,
                                   external_id=ext))
        elif t == "Coupon" and key:
            txs.append(Transaction(d, "interest", ccy, net or 0.0, instrument_key=key, symbol=name or sym or None,
                                   description=f"Coupon: {name or sym}", external_id=ext))
        elif t == "Redemption" and key:
            red = redemptions.setdefault((key, d), {"q": 0.0, "net": 0.0, "ext": ext, "ccy": ccy,
                                                    "sym": sym, "name": name, "legacy": legacy})
            if net is None and q < 0:
                red["q"] += -q
                if qty[key] > 0:
                    cost[key] -= cost[key] * min(-q, qty[key]) / qty[key]
                qty[key] += q
            else:
                red["net"] += net or 0.0
        elif t.startswith("Reversal (Securities transfer") and key:
            # cancels an earlier transfer of the same quantity: drop it rather than book two moves
            same = [x for x in txs if x.instrument_key == key and x.tx_type in ("transfer_in", "transfer_out")
                    and abs(abs(x.quantity or 0) - abs(q)) < 1e-9]
            # the one with the same unit price if given, else the latest
            prior = next((x for x in reversed(same) if price and x.price and abs(x.price - price) < 1e-6),
                         same[-1] if same else None)
            if prior is not None:
                txs.remove(prior)
                qty[key] -= prior.quantity
            else:
                warnings.append(f"'{t}' on {d}: no earlier transfer of {abs(q):g} {sym} to cancel.")
        elif t in SIMPLE:
            txs.append(Transaction(d, SIMPLE[t], ccy, net or 0.0, instrument_key=key if SIMPLE[t] == "dividend" else None,
                                   symbol=name or sym or None, description=f"{t}" + (f": {name}" if name else ""),
                                   external_id=ext))
        elif t in ("Withdrawal", "Deposit") and key and q and net is None:
            # a holding moved out of (or into) the account with no money, e.g. crypto sent to your other
            # Swissquote account: 'Withdrawal BTC 1' with the ISIN and a quantity, net amount '-'
            dq = -abs(q) if t == "Withdrawal" else abs(q)
            qty[key] += dq
            if dq > 0:
                no_cost.add(key)
            txs.append(Transaction(d, "transfer_out" if dq < 0 else "transfer_in", ccy, 0.0, instrument_key=key,
                                   symbol=name or sym, description=f"{t}: {abs(q):g} {sym}", quantity=dq,
                                   price=price, external_id=ext))
        elif t in CASH_IN or t in CASH_OUT:
            amt = net or 0.0
            txs.append(Transaction(d, "deposit" if amt > 0 else "withdrawal", ccy, amt,
                                   description=(f"{t}: {name}" if name else
                                                f"{t} (counterparty not given — label it on the Payments page)"),
                                   external_id=ext))
        elif t in QTY_EVENTS and key:
            sign = QTY_EVENTS[t]
            dq = abs(q) * sign if sign else q            # signed as given for splits/exchanges/etc.
            if t in ("Worthless Liquidation", "Reversal (Corporate Action)"):
                dq = -abs(q)                             # a reversal undoes the earlier credit
            qty[key] += dq
            if dq > 0 and t != "Split":
                no_cost.add(key)
            kind = {"Securities transfer -  In": "transfer_in", "Crypto Deposit": "transfer_in",
                    "Crypto Withdrawal": "transfer_out", "Transfer out": "transfer_out",
                    "Securities transfer - Out": "transfer_out",
                    "Securities transfer -  Out": "transfer_out"}.get(t, "corporate_action")
            if t == "Worthless Liquidation":
                kind = "sell"                            # disposal for nil proceeds
            txs.append(Transaction(d, kind, ccy, 0.0, instrument_key=key, symbol=name or sym,
                                   description=f"{t}: {abs(q):g} {sym}", quantity=dq, price=price, external_id=ext))
        else:
            if net:
                txs.append(Transaction(d, "other", ccy, net, symbol=name or sym or None, description=t, external_id=ext))
            warnings.append(f"Unrecognised transaction type '{t}' on {d}.")
        note = note_of(r)
        for x in txs[n_before:]:
            if x.external_id and x.external_id.startswith(ext.split(":wht")[0]) and x.external_id != order:
                x.legacy_external_id = legacy + x.external_id[len(ext):]
            x.note = x.note or note
        if t == "Redemption" and key and note:
            redemptions[(key, d)].setdefault("note", note)

    for (key, d), red in redemptions.items():
        txs.append(Transaction(d, "sell", red["ccy"], red["net"], instrument_key=key, symbol=red["name"] or red["sym"],
                               description=f"Redemption {red['q']:g} {red['sym']}", quantity=-red["q"],
                               price=(red["net"] / red["q"]) if red["q"] else None, external_id=red["ext"],
                               legacy_external_id=red.get("legacy"), note=red.get("note")))
    txs.sort(key=lambda x: x.trade_date)

    # ---- holdings rebuilt from quantities
    positions: List[Position] = []
    negative = []
    for key, q in qty.items():
        if abs(q) < 1e-9:
            continue
        if q < 0:
            negative.append(key)
            continue
        inf = info[key]
        px = last_price.get(key)
        positions.append(Position(
            instrument_key=key, symbol=inf["symbol"] or key, description=inf["name"], asset_class="",
            currency=inf["ccy"], quantity=q, isin=inf["isin"],
            cost_basis=cost[key] if key not in no_cost and cost[key] > 0 else None,
            close_price=px, market_value=(q * px) if px else None))
    if no_cost & {p.instrument_key for p in positions}:
        warnings.append(f"{len(no_cost & {p.instrument_key for p in positions})} holding(s) include shares received "
                        "without a cash cost (transfer in, spin-off, stock dividend, exchange, crypto) — "
                        "cost needs an opening lot.")

    # ---- checks
    checks: List[Check] = []
    for ccy in sorted(set(cash_sum) | set(last_balance)):
        checks.append(Check(f"Cash = sum of movements ({ccy})", last_balance.get(ccy), cash_sum.get(ccy, 0.0),
                            tolerance=0.02, note="Sum of every net amount vs Swissquote's final running balance"))
    checks.append(Check("No negative holdings after rebuilding", 0.0, float(len(negative)), tolerance=0.0,
                        blocking=False, note="Quantities rebuilt from buys, sells and corporate actions"))
    if negative:
        warnings.append(f"{len(negative)} security(ies) end with a negative quantity — likely a corporate action "
                        "the export doesn't spell out.")
    warnings.append("Swissquote's export has no holdings valuation: holdings are valued at the last trade price "
                    "until a Yahoo ticker is mapped (auto-mapping runs after saving).")

    dmin = recs[0][0].date() if recs else None
    dmax = recs[-1][0].date() if recs else date.today()
    return ParsedStatement(
        bank=BANK, account_ref=f"Swissquote from {dmin:%Y-%m}" if dmin else "Swissquote",
        base_currency=_base_currency(recs, g), period_start=dmin, period_end=dmax,
        positions=positions, cash=[CashBalance(c, v) for c, v in sorted(last_balance.items())],
        transactions=txs, checks=checks, warnings=warnings,
    )
