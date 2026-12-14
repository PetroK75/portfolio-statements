"""Saxo — "Transaction and balance report" (PDF).

Sections used (page titles):
  Account balance overview          per currency sub-account: start/end cash,
                                    accruals, value of positions, account value
  Holdings - (acct), CCY            open positions per lot: symbol, position id,
                                    currency, open date, quantity, conversion
                                    rate, opening/current price, P/L, market value;
                                    the instrument name around it carries the ISIN
  Transactions - (acct), CCY        every booking; trades carry a Trade ID
Other sections (Closed positions, Bookings statement) are not needed.

The parser works on words with page positions (pdfplumber) so it can be tested
with synthetic word lists. Transactions are read by column position because
cells are empty or shifted depending on the row type.
"""
from __future__ import annotations

import io
import math
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple

from core.models import CashBalance, Check, ParsedStatement, Position, Transaction, instrument_key
from core.automap import option_parts, saxo_option_key

BANK = "Saxo"
NAME = "saxo_transaction_balance_pdf"

DATE_RE = r"\d{2}-[A-Za-z]{3}-\d{4}"
NUM_RE = r"-?[\d,]+(?:\.\d+)?"
ISIN_RE = re.compile(r"\b([A-Z]{2}[A-Z0-9]{9}\d)\b")
ACCT_RE = re.compile(r"\((\d+/\d+)\),\s*([A-Z]{3})")
HOLDING_RE = re.compile(
    rf"(?P<pre>.*?)(?:(?P<sym>\S+)\s+)?(?P<pid>\d{{8,}})\s+(?P<ccy>[A-Z]{{3}})\s+(?P<od>{DATE_RE})\s+"
    rf"(?P<qty>{NUM_RE})\s+(?P<conv>{NUM_RE})\s+(?P<op>{NUM_RE})\s+(?P<cp>{NUM_RE})\s+"
    rf"(?P<pct>{NUM_RE})%\s+(?P<pl>{NUM_RE})\s+(?P<mv>{NUM_RE})"
    rf"(?:\s+(?P<exp>{DATE_RE})\s+(?P<strike>{NUM_RE}))?\s*$")   # options: expiry + strike
CLOSED_RE = re.compile(
    rf"(?P<pre>.*?)(?P<cid>\d{{8,}})\s+(?P<ctype>[A-Za-z]+)\s+(?P<od>{DATE_RE})\s+(?P<cd>{DATE_RE})\s+"
    rf"(?P<qty>{NUM_RE})\s+(?P<op>{NUM_RE})\s+(?P<cp>{NUM_RE})\s+(?P<ob>{NUM_RE})\s+(?P<cb>{NUM_RE})\s+"
    rf"(?P<pl>{NUM_RE})\s*$")
CURRENCIES = {"USD", "EUR", "GBP", "CHF", "CAD", "SEK", "DKK", "NOK", "JPY", "HKD", "AUD", "SGD"}
OPTION_HINT = re.compile(r"[A-Z]{2,}\w*\d{6,8}[CP]\b|\bOption\b|S&P\s?500")
TOTAL_RE = re.compile(rf"^Total(?:\s+-)+\s+(?P<pl>{NUM_RE})\s+(?P<mv>{NUM_RE})\s*$")

# Transactions table: header word -> column. Words are assigned to the column
# whose span (from header positions) contains the word's centre.
TX_HEADERS = ["TradeDate", "ValueDate", "TradeID", "Product", "Instrument", "Type", "Open/Close",
              "Quantity", "Price", "ConversionRate", "RealizedP/L", "Totalcosts"]
# Sub-header words on the next two lines that name extra columns.
TX_SUBCOLS = {"currency": "InstrumentCcy", "amount": "BookedAmount", "Costs": "BookedCosts"}

LABEL_MAP = [  # keyword in the row's type/label text -> transaction type
    ("deposit", "deposit"), ("withdrawal", "withdrawal"), ("dividend", "dividend"),
    ("withholding", "withholding_tax"), ("tax", "withholding_tax"), ("interest", "interest"),
    ("custody", "fee"), ("commission", "fee"), ("fee", "fee"), ("cost", "fee"), ("stamp", "fee"),
    ("conversion", "fx"), ("fx", "fx"), ("transfer", "corporate_action"), ("corporate", "corporate_action"),
]


@dataclass
class Word:
    text: str
    x0: float
    x1: float
    top: float

    @property
    def xc(self) -> float:
        return (self.x0 + self.x1) / 2


# --------------------------------------------------------------------------- #
def _num(s: Optional[str]) -> Optional[float]:
    if s is None:
        return None
    s = s.strip().replace(",", "").rstrip("%")
    if s in ("", "-", "--"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _date(s: str) -> Optional[date]:
    for fmt in ("%d-%b-%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s.strip(), fmt).date()
        except ValueError:
            pass
    return None


def _lines(words: List[Word], tol: float = 2.5) -> List[List[Word]]:
    rows: List[List[Word]] = []
    for w in sorted(words, key=lambda w: (w.top, w.x0)):
        if rows and abs(rows[-1][0].top - w.top) <= tol:
            rows[-1].append(w)
        else:
            rows.append([w])
    return [sorted(r, key=lambda w: w.x0) for r in rows]


def _text(line: List[Word]) -> str:
    return " ".join(w.text for w in line)


def sniff(raw: bytes, file_name: str = "") -> bool:
    if not raw[:5] == b"%PDF-":
        return False
    try:
        pages = extract_pages(raw, max_pages=2)
    except Exception:
        return False
    return any("Transaction and balance report" in _text(l).replace("  ", " ")
               or "Transactionandbalancereport" in _text(l).replace(" ", "")
               for p in pages for l in _lines(p))


def extract_pages(raw: bytes, max_pages: Optional[int] = None) -> List[List[Word]]:
    import pdfplumber
    out = []
    with pdfplumber.open(io.BytesIO(raw)) as pdf:
        for i, page in enumerate(pdf.pages):
            if max_pages is not None and i >= max_pages:
                break
            out.append([Word(w["text"], w["x0"], w["x1"], w["top"]) for w in page.extract_words()])
    return out


# --------------------------------------------------------------------------- #
def parse(raw: bytes, file_name: str = "") -> ParsedStatement:
    return parse_pages(extract_pages(raw), file_name)


def parse_pages(pages: List[List[Word]], file_name: str = "") -> ParsedStatement:
    warnings: List[str] = []
    period_start = period_end = None
    account_refs = set()
    client_ccy = None

    overview: Dict[str, dict] = {}          # sub-account -> {ccy, cash, accruals, positions, value}
    client_total_value = None
    lots: List[dict] = []
    page_totals: List[Tuple[str, float, float]] = []   # (sub-account, parsed sum, printed total)
    txs: List[Tuple[str, Transaction, Optional[str]]] = []   # (sub-account, tx, trade id)
    booked_sum: Dict[str, float] = defaultdict(float)
    tx_pages_without_header = 0
    closed: List[dict] = []                 # closed-position rows (lots sold)
    trade_meta: List[dict] = []             # per trade row: what we need to link it to a security

    for page in pages:
        lines = _lines(page)
        if not lines:
            continue
        title = _text(lines[0])
        all_text = [_text(l) for l in lines]

        if period_start is None:
            for t in all_text[:12]:
                m = re.search(rf"({DATE_RE})\s*-\s*({DATE_RE})", t)
                if m and "period" in t.lower():
                    period_start, period_end = _date(m.group(1)), _date(m.group(2))
                    break

        if title.startswith("Account balance overview"):
            # token-based (no nested regex repeats): "<acct> <CCY> n n n ..." / "Total - <CCY> n n ..."
            for t in all_text:
                tok = t.split()
                if len(tok) >= 11 and re.fullmatch(r"\d+/\d+", tok[0]) and re.fullmatch(r"[A-Z]{3}", tok[1]):
                    nums = [_num(x) for x in tok[2:]]
                    if len(nums) >= 9 and all(re.fullmatch(NUM_RE + "|-", x) for x in tok[2:11]):
                        # balances table: start cash, accruals, positions, value | end same | margin
                        overview[tok[0]] = {"ccy": tok[1], "start_cash": nums[0], "cash": nums[4], "accruals": nums[5],
                                            "positions": nums[6], "value": nums[7]}
                        account_refs.add(tok[0].split("/")[0])
                elif (len(tok) >= 11 and tok[0] == "Total" and tok[1] == "-" and re.fullmatch(r"[A-Z]{3}", tok[2])
                      and client_total_value is None):
                    nums = [_num(x) for x in tok[3:]]
                    if len(nums) >= 8:
                        client_ccy, client_total_value = tok[2], nums[7]
            continue

        sec = ACCT_RE.search(title)
        if not sec:
            continue
        sub, sub_ccy = sec.group(1), sec.group(2)
        account_refs.add(sub.split("/")[0])

        if title.startswith("Holdings"):
            page_sum, row_idx = 0.0, []
            for i, t in enumerate(all_text):
                m = HOLDING_RE.match(t)
                if m:
                    row_idx.append(i)
                    lots.append({"sub": sub, "acct_ccy": sub_ccy, "line": i, "m": m, "lines": all_text})
                    page_sum += _num(m.group("mv")) or 0.0
                    continue
                tm = TOTAL_RE.match(t)
                if tm:
                    page_totals.append((sub, page_sum, _num(tm.group("mv")) or 0.0))
                    page_sum = 0.0
            # attach ISIN + description from the lines around each row
            hdr_i = next((n for n, t in enumerate(all_text) if "MarketValue" in t.replace(" ", "")), -1)
            for k, i in enumerate(row_idx):
                if k:
                    # this name starts after the previous holding's ISIN line (its name may wrap below its row)
                    prev = row_idx[k - 1]
                    isin_line = next((n for n in range(prev + 1, i) if ISIN_RE.search(all_text[n].replace(" ", ""))), None)
                    start = (isin_line + 1) if isin_line is not None else prev + 1
                else:
                    start = hdr_i + 1
                next_start = row_idx[k + 1] if k + 1 < len(row_idx) else len(all_text)
                after = all_text[i + 1:next_start]
                before = all_text[start:i]
                lot = next(l for l in lots if l["lines"] is all_text and l["line"] == i)
                isin = None
                for t in ([] if lot['m'].group('exp') else after[:3]):
                    mm = ISIN_RE.search(t.replace(" ", ""))
                    if mm:
                        isin = mm.group(1)
                        break
                lot["isin"] = isin
                desc_lines = [t for t in before if not _is_furniture(t) and not ISIN_RE.search(t.replace(" ", ""))]
                pre = lot["m"].group("pre").strip()
                tail = []
                if lot["m"].group("exp"):   # option names wrap below the row too (e.g. "Put")
                    tail = [t for t in after[:2] if not _is_furniture(t) and not HOLDING_RE.match(t)]
                raw = " ".join(desc_lines[-3:] + ([pre] if pre else []) + tail).strip()
                lot["desc_raw"] = raw
                lot["desc"] = clean_description(raw)

        elif title.startswith("Closed positions"):
            for i, t in enumerate(all_text):
                m = CLOSED_RE.match(t)
                if not m:
                    continue
                around = [x for x in (all_text[i - 1] if i else "", all_text[i + 1] if i + 1 < len(all_text) else "")
                          if x and not _is_furniture(x) and not CLOSED_RE.match(x) and not x.startswith("Total")]
                raw_name = " ".join([around[0]] if around and i and all_text[i - 1] == around[0] else []) \
                    + " " + m.group("pre") + " " + " ".join(a for a in around if a != (all_text[i - 1] if i else None))
                closed.append({"sub": sub, "ccy": sub_ccy, "cid": m.group("cid"), "type": m.group("ctype"),
                               "od": _date(m.group("od")), "cd": _date(m.group("cd")),
                               "qty": abs(_num(m.group("qty")) or 0.0), "op_raw": _num(m.group("op")),
                               "name": clean_description(raw_name.strip()),
                               "is_option": bool(OPTION_HINT.search(raw_name)) or m.group("ctype") == "Expiry"})

        elif title.startswith("Transactions"):
            cols = _tx_columns(lines)
            if not cols:
                tx_pages_without_header += 1
                continue
            hdr_top = cols["_top"]
            body = [l for l in lines if l[0].top > hdr_top + 20]
            for j, line in enumerate(body):
                if not re.fullmatch(DATE_RE, line[0].text):
                    continue
                cells = _assign(line, cols)
                td = _date(cells.get("TradeDate", ""))
                if td is None:
                    continue
                amount = _num(cells.get("BookedAmount"))
                if amount is None:
                    continue
                costs = _num(cells.get("BookedCosts")) or 0.0
                booked_sum[sub] += amount          # booked amount already includes costs
                trade_id = cells.get("TradeID")
                trade_id = trade_id if trade_id and re.fullmatch(r"\d{6,}", trade_id) else None
                oc = cells.get("Open/Close", "").upper()
                qty = _num(cells.get("Quantity"))
                product = cells.get("Product", "")
                # label text: the row's Type cell plus words just above/below in the type/instrument area
                near = [w.text for l2 in body[max(0, j - 1):j + 2] if l2 is not line
                        for w in l2 if 212 <= w.xc < 440 and abs(l2[0].top - line[0].top) < 14
                        and not re.fullmatch(DATE_RE, l2[0].text)]
                label = " ".join([cells.get("Type", "")] + near)
                if trade_id and product.lower().startswith("fx"):
                    kind = "fx"                   # currency conversion (Saxo FXSpot), not a security trade
                elif trade_id and oc in ("OPEN", "CLOSE"):
                    kind = "buy" if (qty or 0) > 0 else "sell"
                    if kind == "buy" and abs(amount) < 0.005:
                        kind = "transfer_in"      # Saxo books a transfer-in as a purchase with no money moving
                else:
                    kind = next((k for key, k in LABEL_MAP if key in label.lower()), None)
                    if kind is None:
                        kind = "other"
                    if kind in ("deposit", "withdrawal"):
                        kind = "deposit" if amount > 0 else "withdrawal"
                price = _num(cells.get("Price")) if trade_id else None
                if trade_id and qty and price:
                    conv_t = _num(cells.get("ConversionRate")) or 1.0
                    gross = abs(amount - costs) or abs(amount)
                    mult_t, scale_t = _unit_factors(qty, price, conv_t, gross)
                    price = price / scale_t
                desc = " ".join(x for x in (product, cells.get("Instrument", ""), label.strip()) if x).strip()
                opt_code = ""
                # option rows have no product name (Saxo shows the currency there instead)
                opt_row = bool(trade_id) and (not product or product in CURRENCIES
                                              or "Option" in label or bool(OPTION_HINT.search(label)))
                if opt_row:
                    # option rows: the contract is on the line below (e.g. "Option SPXW...P USD")
                    for l2 in body[j + 1:j + 2]:
                        t2 = _text(l2)
                        if t2.startswith("Option") or OPTION_HINT.search(t2):
                            opt_code = re.sub(r"\s+[\d.,]*[A-Z]{3}$", "", t2).replace("Option", "").strip()
                    if opt_code:
                        desc = f"Option {opt_code} — {label.strip()}"
                if trade_id and kind != "fx":
                    trade_meta.append({"i": len(txs), "sub": sub, "tid": trade_id, "oc": oc, "date": td,
                                       "iccy": (cells.get("InstrumentCcy") or sub_ccy).upper(),
                                       "qty": qty or 0.0, "price_raw": _num(cells.get("Price")),
                                       "first": (cells.get("Instrument") or "").split(" ")[0],
                                       "is_option": opt_row})
                txs.append((sub, Transaction(
                    trade_date=td, settle_date=_date(cells.get("ValueDate", "") or ""), tx_type=kind,
                    currency=sub_ccy, amount=amount, fees=costs,
                    quantity=qty if trade_id else None, price=price,
                    realized_pnl=_num(cells.get("RealizedP/L")),
                    description=(f"[{trade_id}] " if trade_id else "") + desc[:200],
                    symbol=(f"Option {opt_code}" if opt_code else cells.get("Instrument")) or None, external_id=trade_id,
                ), trade_id))

    # ---- combine lots into positions per instrument
    positions = _positions(lots, warnings)

    # ---- link every trade to its security; lots with no purchase trade are transfers in
    link = _link_trades(lots, closed, trade_meta, txs)
    held_qty = defaultdict(float)
    for p in positions:
        if p.asset_class != "Option":
            held_qty[p.instrument_key] += p.quantity or 0.0

    # ---- cash from the overview (end of period)
    cash_by_ccy: Dict[str, float] = defaultdict(float)
    for sub, o in overview.items():
        if o["cash"] is not None:
            cash_by_ccy[o["ccy"]] += o["cash"]

    # ---- checks
    checks: List[Check] = []
    mv_by_sub: Dict[str, float] = defaultdict(float)
    for l in lots:
        mv_by_sub[l["sub"]] += _num(l["m"].group("mv")) or 0.0
    for sub, o in sorted(overview.items(), key=lambda kv: kv[1]["ccy"]):
        if o["positions"] is not None and (abs(o["positions"]) > 0.005 or mv_by_sub.get(sub)):
            checks.append(Check(f"Holdings value ({o['ccy']})", o["positions"], mv_by_sub.get(sub, 0.0),
                                tolerance=max(1.0, abs(o["positions"]) * 0.0002),
                                note="Sum of holdings market values vs 'Value of positions' in the overview"))
    bad_pages = [(s, a, e) for s, a, e in page_totals if abs(a - e) > max(1.0, abs(e) * 0.0002)]
    if page_totals:
        checks.append(Check("Holdings page totals", float(len(page_totals)), float(len(page_totals) - len(bad_pages)),
                            tolerance=0.0, note="Each holdings table's rows add up to its printed Total line"))
    if not overview:
        checks.append(Check("Account balance overview", None, None, note="Overview section not found"))
    for sub, o in sorted(overview.items(), key=lambda kv: kv[1]["ccy"]):
        if sub in booked_sum or o["cash"]:
            rebuilt = (o.get("start_cash") or 0.0) + booked_sum.get(sub, 0.0)
            checks.append(Check(f"Cash = start + bookings ({o['ccy']})", o["cash"], rebuilt, tolerance=1.0,
                                note="Start cash + every booked amount in the period vs end cash (overview)"))
    if tx_pages_without_header:
        warnings.append(f"{tx_pages_without_header} transaction page(s) had no column header and were skipped.")

    # reconciliation: per security, purchases + transfers in - sales = held now (0 if sold out)
    net = defaultdict(float)
    for sub, t, tid in txs:
        if (t.instrument_key and t.instrument_key != "Saxo:OPTION" and not option_parts(t.instrument_key)
                and t.tx_type in ("buy", "sell", "transfer_in")):
            net[t.instrument_key] += t.quantity or 0.0
    for x in link["transfers"]:
        net[x.instrument_key] += x.quantity or 0.0
    secs = set(net) | set(held_qty)
    bad = sorted(k for k in secs if abs(net.get(k, 0.0) - held_qty.get(k, 0.0)) > 1e-6)
    if secs:
        checks.append(Check("Trades reconcile with holdings (securities)", float(len(secs)), float(len(secs) - len(bad)),
                            tolerance=0.0, blocking=False,
                            note="Per security: purchases + transfers in - sales = quantity held (0 if sold). "
                                 "Needed for the tax tab; doesn't affect holdings or cash."))
    if link["unlinked"]:
        warnings.append(f"{link['unlinked']} share trade(s) couldn't be linked to a security.")

    # dedupe key: trade id where there is one (stable across reports of any period)
    transactions = [t for sub, t, tid in txs] + link["transfers"]

    ccy = client_ccy or "EUR"
    if client_total_value is not None:
        pass  # kept in totals for audit
    return ParsedStatement(
        bank=BANK, account_ref=sorted(account_refs)[0] if account_refs else "unknown",
        base_currency=ccy, period_start=period_start, period_end=period_end or date.today(),
        positions=positions, cash=[CashBalance(c, v) for c, v in sorted(cash_by_ccy.items())],
        transactions=transactions, checks=checks, warnings=warnings,
        totals={"account_value_client_ccy": client_total_value or 0.0},
    )


def _tx_columns(lines: List[List[Word]]) -> Optional[dict]:
    hdr = next((l for l in lines if any(w.text == "TradeDate" for w in l)), None)
    if not hdr:
        return None
    top = hdr[0].top
    marks = [(w.x0, w.x1, w.text) for w in hdr if w.text in TX_HEADERS]
    for l in lines:
        if top + 2 < l[0].top < top + 25:
            for w in l:
                if w.text in TX_SUBCOLS:
                    marks.append((w.x0, w.x1, TX_SUBCOLS[w.text]))
    marks.sort()
    # column spans: from midpoint with the previous header to midpoint with the next
    spans = {}
    for i, (x0, x1, name) in enumerate(marks):
        lo = (marks[i - 1][1] + x0) / 2 if i else 0
        hi = (x1 + marks[i + 1][0]) / 2 if i + 1 < len(marks) else 10_000
        spans[name] = (lo, hi)
    spans["_top"] = top
    return spans


def _assign(line: List[Word], cols: dict) -> Dict[str, str]:
    cells: Dict[str, List[str]] = defaultdict(list)
    for w in line:
        for name, span in cols.items():
            if name == "_top":
                continue
            lo, hi = span
            if lo <= w.xc < hi:
                cells[name].append(w.text)
                break
    return {k: " ".join(v) for k, v in cells.items()}



# --------------------------------------------------------------------------- #
# Instrument names
# --------------------------------------------------------------------------- #
GROUP_HEADINGS = ("stocks", "exchangetradedproducts", "exchange traded products", "options", "funds",
                  "mutualfunds", "mutual funds", "bonds", "cfds", "etfs", "etcs", "certificates")
FURNITURE_WORDS = {"instrument", "symbol", "positionid", "opendate", "quantity", "conversionrate",
                   "openingprice", "currentprice", "%pricechange", "p/l", "marketvalue", "currency"}
KEEP_CASE = ("iShares", "eBay", "iPhone", "McDonald", "MicroStrategy", "PayPal", "YouTube")


def _is_furniture(t: str) -> bool:
    """Page furniture between holding rows: totals, headings, header words, dates."""
    s = t.strip()
    low = s.lower().replace(" ", "")
    if not s or TOTAL_RE.match(s) or re.fullmatch(DATE_RE, s):
        return True
    if any(low.startswith(h.replace(" ", "")) for h in GROUP_HEADINGS) and len(s) < 60 and "(" not in s[:12] \
            or low.startswith("exchangetraded"):
        return True
    words = [w.lower() for w in s.split()]
    return all(w in FURNITURE_WORDS for w in words)


def clean_description(raw: str) -> str:
    """Tidy a name pulled from the PDF: drop ISIN labels and headings, re-space run-together words."""
    s = raw or ""
    s = re.sub(r"\(\s*ISIN\s*:?\s*[A-Z0-9]{0,12}\s*\)?", " ", s, flags=re.I)   # "(ISIN: XX..)"
    s = re.sub(r"\bISIN\s*:?", " ", s, flags=re.I)
    s = ISIN_RE.sub(" ", s)
    words = s.split()
    while words and words[0].lower() in FURNITURE_WORDS | {"stocks", "stock"}:   # leading heading words only
        words.pop(0)
    s = " ".join(words)
    protected = {}
    for n, kw in enumerate(KEEP_CASE):
        if kw in s:
            tok = f"\x00{n}\x00"
            protected[tok] = kw
            s = s.replace(kw, tok)
    s = re.sub(r"(\x00\d+\x00)(?=[A-Z])", r"\1 ", s)            # iSharesCore -> iShares Core
    s = re.sub(r"UCITSETF", "UCITS ETF", s)
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)                 # AcmeHoldings -> Acme Holdings
    s = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z]{2,})", " ", s)        # EURCorp -> EUR Corp
    s = re.sub(r"(?<=\d)(?=[A-Z][a-z])", " ", s)                # 100Eur -> 100 Eur
    s = re.sub(r"(?<=[.,])(?=[A-Za-z])", " ", s)                 # Inc.Class -> Inc. Class
    s = re.sub(r"(?<=[a-z])(?=\()", " ", s)                     # Name(ADR) -> Name (ADR)
    for tok, kw in protected.items():
        s = s.replace(tok, kw)
    s = re.sub(r"\(\s*\)", " ", s)
    if s.count("(") > s.count(")"):
        s = s[:s.rfind("(")]
    s = re.sub(r"\s+", " ", s).strip(" -,;:(")
    return s


def _unit_factors(qty: float, price: float, conv: float, value: float) -> Tuple[float, float]:
    """(contract multiplier, price scale) so that qty * price/scale * mult * conv ≈ value.

    Saxo quotes London lines in pence while labelling them GBP, so a price
    100x too big relative to the market value means pence (scale 100).
    Options show up as a multiplier of 100 (or 10/1000)."""
    import math
    if not (qty and price and conv and value):
        return 1.0, 1.0
    ratio = abs(value) / abs(qty * price * conv)
    candidates = [(1.0, 1.0), (10.0, 1.0), (100.0, 1.0), (1000.0, 1.0), (1.0, 100.0)]
    return min(candidates, key=lambda c: abs(math.log(ratio / (c[0] / c[1]))))


def _positions(lots: List[dict], warnings: List[str]) -> List[Position]:
    agg: Dict[str, dict] = {}
    for l in lots:
        m = l["m"]
        qty, conv = _num(m.group("qty")) or 0.0, _num(m.group("conv")) or 1.0
        op, cp, mv = _num(m.group("op")) or 0.0, _num(m.group("cp")) or 0.0, _num(m.group("mv")) or 0.0
        mult, scale = _unit_factors(qty, cp, conv, mv)
        op, cp = op / scale, cp / scale          # pence -> pounds when scale == 100
        desc = l.get("desc") or ""
        raw_desc = l.get("desc_raw") or desc
        if m.group("exp"):
            exp = _date(m.group("exp"))
            strike = _num(m.group("strike")) or 0.0
            m_pc = re.search(r"\bput\b|\bcall\b", raw_desc, re.I) or re.search(r"(?<=\d)([PC])(?=\d)", raw_desc)
            pc = (m_pc.group(0)[0].upper() if m_pc else "")
            und = next((t for t in re.findall(r"\b[A-Z]{2,6}\b", raw_desc) if t not in ("USD", "EUR", "GBP", "CHF", "CAD")), "OPT")
            sym = f"{und} {exp:%d%b%y}".upper() + f" {strike:g} {pc}".rstrip()
            key = f"Saxo:OPT:{und}:{exp.isoformat()}:{strike:g}:{pc}"
            asset = "Option"
            # option rows have no ISIN line to bound their names, so build a clean one
            desc = f"{und} {exp:%d %b %Y} {strike:g} " + {"P": "Put", "C": "Call"}.get(pc, "Option")
        else:
            sym = m.group("sym") or m.group("pid")
            key = instrument_key(BANK, l.get("isin"), sym)
            asset = "Option" if mult >= 10 else ""
        l["key"], l["is_option"], l["op_raw"] = key, asset == "Option", _num(m.group("op"))
        a = agg.setdefault(key, {"symbol": sym, "isin": l.get("isin"), "desc": desc or sym,
                                 "ccy": m.group("ccy"), "qty": 0.0, "cost": 0.0, "mv": 0.0, "cp": cp,
                                 "mult": mult, "asset": asset})
        a["qty"] += qty
        a["cost"] += qty * op * mult
        a["mv"] += mv / conv if conv else mv     # back to instrument currency
        a["cp"] = cp
    out = []
    for key, a in agg.items():
        out.append(Position(
            instrument_key=key, symbol=a["symbol"], description=a["desc"][:250], asset_class=a["asset"],
            currency=a["ccy"], quantity=a["qty"], isin=a["isin"], multiplier=a["mult"],
            cost_basis=a["cost"], close_price=a["cp"], market_value=a["mv"],
        ))
    return out


# --------------------------------------------------------------------------- #
# Linking trades to securities
# --------------------------------------------------------------------------- #
def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _lcp(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def _link_trades(lots: List[dict], closed: List[dict], trade_meta: List[dict], txs: list) -> dict:
    """Give each share trade an instrument_key.

    (Matching falls back to the trade text appearing inside exactly one name.)
    Securities: open holdings (keyed by ISIN) and sold-out ones from Closed
    positions (keyed by name; rows sharing a close id or name are one security).
    Sales: Saxo's close id equals the sale's trade id -> its closed-position row.
    Purchases: the trade's Instrument cell holds the name run together; it's matched
    to the security whose name shares the longest beginning (>= 6 characters).
    Whatever is held or sold but never bought in the statement is a transfer in."""
    secs: Dict[str, dict] = {}                     # key -> {names, first open date, ccy}
    for l in lots:
        if l.get("is_option"):
            continue
        sec = secs.setdefault(l["key"], {"names": set(), "od": None, "ccy": l["m"].group("ccy"), "label": l.get("desc") or l["key"]})
        sec["names"].add(_norm(l.get("desc_raw") or "") or _norm(l.get("desc") or ""))
        sec["names"].add(_norm(l.get("desc") or ""))
        od = _date(l["m"].group("od"))
        sec["od"] = min(filter(None, [sec["od"], od]), default=None)

    # sold-out securities from closed rows (group rows by name; a close id ties rows together)
    def closed_key(c):
        return "Saxo:NAME:" + (_norm(c["name"])[:60] or c["cid"])
    cid_key: Dict[str, str] = {}
    for c in closed:
        if c["is_option"]:
            continue
        nm = _norm(c["name"])
        # a closed lot of something still held: attach to that holding when the names agree
        held = max(((k, max((_lcp(nm, n) for n in v["names"]), default=0)) for k, v in secs.items()
                    if not k.startswith("Saxo:NAME:")), key=lambda kv: kv[1], default=(None, 0))
        key = held[0] if held[1] >= 8 else None
        if key is None and len(nm) >= 10:
            # names may start differently (e.g. a brand word missing): one contains the other
            within = sorted({k for k, v in secs.items() if not k.startswith("Saxo:NAME:")
                             and any(len(n) >= 10 and (nm in n or n in nm) for n in v["names"])})
            key = within[0] if len(within) == 1 else None
        key = key or closed_key(c)
        cid_key.setdefault(c["cid"], key)
        sec = secs.setdefault(key, {"names": set(), "od": None, "ccy": c.get("ccy"), "label": c["name"]})
        sec["names"].add(nm)
        sec["od"] = min(filter(None, [sec["od"], c["od"]]), default=None)

    unlinked, ambiguous = 0, 0
    pending = []                                    # (meta, txn, candidate keys) for overlapping names
    for tm in trade_meta:
        if tm["is_option"]:
            t_opt = txs[tm["i"]][1]
            # options: their own contract key when the text names one (else reported together)
            t_opt.instrument_key = saxo_option_key(t_opt.description or "") or "Saxo:OPTION"
            t_opt.symbol = t_opt.symbol or "Option"
            if t_opt.tx_type == "transfer_in":       # zero-amount option bookings (e.g. expiry) aren't transfers
                t_opt.tx_type = "buy"
            continue
        sub, t, tid = txs[tm["i"]]
        key = None
        if tm["oc"] == "CLOSE":
            key = cid_key.get(tm["tid"])
        if key is None:
            f = _norm(tm["first"])
            def same_ccy(keys):
                """Similar names (e.g. EUR and USD versions of a fund): prefer the trade's currency."""
                k2 = [k for k in keys if (secs[k].get("ccy") or "").upper() == tm.get("iccy")]
                return k2 if k2 else keys
            scored = sorted(((max((_lcp(f, n) for n in v["names"]), default=0), k) for k, v in secs.items()), reverse=True)
            if scored and scored[0][0] >= min(6, len(f)) and f:
                top = same_ccy([k for sc, k in scored if sc == scored[0][0]])
                if len(top) == 1:
                    key = top[0]
                else:
                    ambiguous += 1
            if key is None and len(f) >= 8:
                # the trade's text can sit inside the name (e.g. the name starts with a brand word)
                inside = same_ccy(sorted({k for k, v in secs.items() if any(f in n for n in v["names"])}))
                if len(inside) == 1:
                    key = inside[0]
                elif len(inside) > 1:
                    pending.append((tm, t, inside))      # settle by quantities below
                    continue
        if key:
            t.instrument_key = key
            t.symbol = str(secs[key]["label"])[:80]
        else:
            unlinked += 1

    # overlapping names: choose the assignment under which every candidate security reconciles
    held_now = defaultdict(float)
    for l in lots:
        if not l.get("is_option"):
            held_now[l["key"]] += _num(l["m"].group("qty")) or 0.0
    if pending:
        import itertools
        base = defaultdict(float)
        for tm in trade_meta:
            sub_, t_, _ = txs[tm["i"]]
            if t_.instrument_key and not tm["is_option"] and t_.tx_type in ("buy", "sell", "transfer_in"):
                base[t_.instrument_key] += t_.quantity or 0.0
        cands = sorted({k for _, _, ks in pending for k in ks})
        best, best_err, n_best = None, None, 0
        options_ = [ks for _, _, ks in pending]
        if math.prod(len(k) for k in options_) <= 4096:
            for combo in itertools.product(*options_):
                net_ = dict(base)
                for (tm, t_, _), k in zip(pending, combo):
                    net_[k] = net_.get(k, 0.0) + (t_.quantity or 0.0)
                err = sum(abs(held_now.get(k, 0.0) - net_.get(k, 0.0)) for k in cands)
                if best_err is None or err < best_err - 1e-9:
                    best, best_err, n_best = combo, err, 1
                elif abs(err - best_err) <= 1e-9:
                    n_best += 1
        if best is not None and best_err <= 1e-6 and n_best == 1:
            for (tm, t_, _), k in zip(pending, best):
                t_.instrument_key = k
                t_.symbol = str(secs[k]["label"])[:80]
        else:
            ambiguous += len(pending)
            unlinked += len(pending)

    # transfers in: held now + sold - bought, per security
    net = defaultdict(float)
    for tm in trade_meta:
        sub, t, tid = txs[tm["i"]]
        if t.instrument_key and t.tx_type in ("buy", "sell", "transfer_in") and not tm["is_option"]:
            net[t.instrument_key] += t.quantity or 0.0
    held_q = defaultdict(float)
    for l in lots:
        if not l.get("is_option"):
            held_q[l["key"]] += _num(l["m"].group("qty")) or 0.0
    transfers = []
    for key, sec in secs.items():
        residual = held_q.get(key, 0.0) - net.get(key, 0.0)
        if residual > 1e-6:
            transfers.append(Transaction(
                trade_date=sec["od"] or date.today(), tx_type="transfer_in", currency=sec["ccy"] or "EUR",
                amount=0.0, quantity=residual, instrument_key=key, symbol=str(sec["label"])[:80],
                description="transfer in (held or sold, but no purchase in the statement)",
                external_id=f"xfer:{key}"))
    return {"transfers": transfers, "unlinked": unlinked, "ambiguous": ambiguous}
