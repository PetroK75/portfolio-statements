"""Interactive Brokers — Activity Statement (PDF).

The PDF has the same sections as the CSV version, laid out as text tables:
Account Information, Net Asset Value, Cash Report, Open Positions, Trades
(each trade over three lines: date / figures / time), Transaction Fees,
Dividends, Withholding Tax, Interest, Deposits & Withdrawals, Corporate
Actions, Financial Instrument Information (symbol -> ISIN).

Some pages put two sections side by side (e.g. Dividends | Interest). Words are
read with their positions and, below a line naming two sections, the page is
split into a left and a right column so the two sections don't mix.
"""
from __future__ import annotations

import io
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple

from core.models import CashBalance, Check, ParsedStatement, Position, Transaction, instrument_key

BANK = "IBKR"
NAME = "ibkr_activity_pdf"

TITLES = ["Account Information", "Net Asset Value", "Change in NAV", "Mark-to-Market Performance Summary",
          "Realized & Unrealized Performance Summary", "Cash Report", "Open Positions", "Forex Balances",
          "Trades", "Transaction Fees", "Other Fees", "Fees", "Dividends", "Payment In Lieu of Dividends",
          "Withholding Tax", "Interest", "Deposits & Withdrawals", "Corporate Actions", "Transfers",
          "Interest Accruals", "Change in Dividend Accruals", "Financial Instrument Information", "Codes", "Notes",
          "Notes/Legal Notes", "Commission Details", "Net Stock Position Summary", "Option Cash Settlements",
          "Option Exercises, Assignments and Expirations", "Option Exercises, Assignments, Expirations",
          "Complex Positions Summary", "Stock Yield Enhancement Program Securities Lent"]
ASSET_CLASSES = {"Stocks", "Equity and Index Options", "Forex", "Bonds", "Futures", "Options On Futures",
                 "Warrants", "CFDs", "Mutual Funds", "ETFs", "Treasury Bills", "Structured Products", "Funds"}
NUM = r"-?[\d,]+(?:\.\d+)?"
DATE = r"\d{4}-\d{2}-\d{2}"
ISIN = re.compile(r"\b([A-Z]{2}[A-Z0-9]{9}\d)\b")
CCY = re.compile(r"^[A-Z]{3}$")


@dataclass
class Word:
    text: str
    x0: float
    x1: float
    top: float


def _num(s) -> Optional[float]:
    if s is None:
        return None
    s = str(s).replace(",", "").strip()
    if s in ("", "--", "-"):
        return None
    try:
        return float(s)
    except ValueError:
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


def extract_pages(raw: bytes) -> List[List[Word]]:
    import pdfplumber
    with pdfplumber.open(io.BytesIO(raw)) as pdf:
        return [[Word(w["text"], w["x0"], w["x1"], w["top"]) for w in p.extract_words()] for p in pdf.pages]


def sniff(raw: bytes, file_name: str = "") -> bool:
    if raw[:5] != b"%PDF-":
        return False
    try:
        pages = extract_pages(raw)[:1]
    except Exception:
        return False
    t = " ".join(_text(l) for p in pages for l in _lines(p))
    return "Activity Statement" in t and ("Account Information" in t or "Net Asset Value" in t) \
        and re.search(r"\bU\d{6,}\b", t) is not None


def _title_split(line: List[Word]) -> Optional[Tuple[str, str, float]]:
    """If a line is two section titles side by side, return (left, right, x where right starts)."""
    t = _text(line)
    for a in TITLES:
        if not t.startswith(a + " "):
            continue
        rest = t[len(a) + 1:]
        if rest in TITLES:
            n_left = len(a.split())
            return a, rest, line[n_left].x0
    return None


def stream(pages: List[List[Word]]) -> List[str]:
    """All lines in reading order, with side-by-side sections linearised (left column first)."""
    out: List[str] = []
    for words in pages:
        lines = _lines(words)
        i = 0
        while i < len(lines):
            sp = _title_split(lines[i])
            if not sp:
                out.append(_text(lines[i]))
                i += 1
                continue
            left_t, right_t, x = sp
            rest = lines[i + 1:]
            region = []
            for l in rest:
                t = _text(l)
                if t in TITLES and l[0].x0 < x - 40 and _title_split(l) is None and not region:
                    break
                region.append(l)
            left = [[w for w in l if w.x0 < x - 2] for l in region]
            right = [[w for w in l if w.x0 >= x - 2] for l in region]
            out.append(left_t)
            out += [_text(l) for l in left if l]
            out.append(right_t)
            out += [_text(l) for l in right if l]
            i = len(lines)
    return out


# --------------------------------------------------------------------------- #
OPEN_ROW = re.compile(rf"^(?P<sym>.+?) (?P<qty>{NUM}) (?P<mult>\d+) (?P<cp>{NUM}) (?P<cb>{NUM}) (?P<close>{NUM}) "
                      rf"(?P<val>{NUM}) (?P<upl>{NUM})(?: (?P<uplp>{NUM}))?(?: (?P<code>[A-Za-z;]+))?$")
TRADE_ROW = re.compile(rf"^(?P<sym>.+?) (?P<qty>{NUM}) (?P<tp>{NUM}) (?P<cpr>{NUM}) (?P<proc>{NUM}) (?P<comm>{NUM}) "
                       rf"(?P<basis>{NUM}) (?P<rpl>{NUM})(?: (?P<rplp>{NUM}))? (?P<mtm>{NUM})(?: (?P<code>[A-Za-z;]+))?$")
FX_TRADE_ROW = re.compile(rf"^(?P<sym>[A-Z]{{3}}\.[A-Z]{{3}}) (?P<qty>{NUM}) (?P<tp>{NUM}) (?P<cpr>{NUM})? ?"
                          rf"(?P<proc>{NUM}) (?P<comm>{NUM})(?: (?P<mtm>{NUM}))?(?: (?P<code>[A-Za-z;]+))?$")
# Forex trades laid out without a C. Price column ("Quantity T. Price Proceeds Comm in GBP MTM in GBP")
FX_TRADE_ROW_NOCP = re.compile(rf"^(?P<sym>[A-Z]{{3}}\.[A-Z]{{3}}) (?P<qty>{NUM}) (?P<tp>{NUM}) "
                               rf"(?P<proc>{NUM}) (?P<comm>{NUM})(?: (?P<mtm>{NUM}))?(?: (?P<code>[A-Za-z;]+))?$")
DATED_AMOUNT = re.compile(rf"^(?P<date>{DATE})(?: (?P<desc>.*?))? (?P<amt>{NUM})$")


def fx_legs(d: date, sym: str, qty: float, price: Optional[float], proceeds: float, comm: float,
            base: str) -> List[Transaction]:
    """A currency conversion as the cash moves it: the bought/sold currency (sym's first half, `qty`),
    the other side (proceeds, in the second half's currency) and the commission (account base currency).
    Ids come from date, pair, quantity and rate only, so a repaired row and a re-read one match."""
    ext = f"{d}:{sym}:{float(qty)}:{price}"
    out = [Transaction(d, "fx", sym[4:7], proceeds, description=f"FX {sym}", quantity=qty, price=price,
                       external_id=ext),
           Transaction(d, "fx", sym[:3], qty, description=f"FX {sym}", external_id=f"{ext}:base")]
    if comm:
        out.append(Transaction(d, "fee", base, comm, description=f"FX commission {sym}", external_id=f"{ext}:comm"))
    return out


def parse(raw: bytes, file_name: str = "") -> ParsedStatement:
    return parse_lines(stream(extract_pages(raw)), file_name)


def parse_lines(lines: List[str], file_name: str = "") -> ParsedStatement:
    warnings: List[str] = []
    account, base = None, "GBP"
    p_start = p_end = None
    nav_total = None
    accruals = 0.0
    cash_report: Dict[str, Dict[str, float]] = defaultdict(dict)   # currency ('BASE' = summary) -> label -> total
    ending_cash: Dict[str, float] = {}
    positions_rows: List[dict] = []
    pos_totals: Dict[str, float] = defaultdict(float)
    pos_base_totals: Dict[str, float] = defaultdict(float)   # non-base currency blocks: 'Total in GBP' value
    trades: List[dict] = []
    fees, divs, wht, interest, deposits = [], [], [], [], []
    isin_of: Dict[str, str] = {}
    name_of: Dict[str, str] = {}

    section, asset, ccy, cash_ccy = None, None, None, None
    pending_date: Optional[str] = None
    desc_buf: List[str] = []
    fii_sym: Optional[str] = None
    has_cp = True                       # the Trades header in force has a C. Price column

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        if line in TITLES:
            if line == section:
                continue                 # section continues on the next page (title repeated)
            section, asset, ccy, pending_date, desc_buf = line, None, None, None, []
            cash_ccy = None
            continue
        if p_start is None:
            m = re.search(r"([A-Z][a-z]+ \d{1,2}, \d{4}) - ([A-Z][a-z]+ \d{1,2}, \d{4})", line)
            if m:
                p_start = datetime.strptime(m.group(1), "%B %d, %Y").date()
                p_end = datetime.strptime(m.group(2), "%B %d, %Y").date()
        if re.match(r"^Generated: ", line) or re.search(r"Page: \d+$", line):
            continue

        if section == "Account Information":
            m = re.match(r"^Account (U\d+)", line)
            if m:
                account = m.group(1)
            m = re.match(r"^Base Currency ([A-Z]{3})$", line)
            if m:
                base = m.group(1)
            continue

        if section == "Net Asset Value":
            tok = line.split()
            if tok and tok[0] == "Total" and nav_total is None and len(tok) >= 5:
                nums = [_num(x) for x in tok[1:6] if _num(x) is not None]
                if len(nums) >= 4:
                    nav_total = nums[3]          # Prior Total, Current Long, Current Short, Current Total, Change
            if line.startswith("Interest Accruals") or line.startswith("Dividend Accruals"):
                nums = [_num(x) for x in line.split()[2:] if _num(x) is not None]
                if len(nums) >= 4:
                    accruals += nums[3]
            continue

        if section == "Cash Report":
            if CCY.match(line) or line in ("Base Currency Summary",):
                cash_ccy = "BASE" if line == "Base Currency Summary" else line
                continue
            m = re.match(rf"^(?P<label>[A-Za-z][A-Za-z &()'/-]*?) (?P<total>{NUM})(?: {NUM})*$", line)
            if m and cash_ccy:
                label = m.group("label").strip()
                v = _num(m.group("total"))
                cash_report[cash_ccy][label] = cash_report[cash_ccy].get(label, 0.0) + v
                if label == "Ending Cash" and cash_ccy != "BASE":
                    ending_cash[cash_ccy] = v
                if label == "Ending Cash" and cash_ccy == "BASE":
                    ending_cash.setdefault("__BASE__", v)
            continue

        if section == "Open Positions":
            if line in ASSET_CLASSES:
                asset = line
                continue
            if CCY.match(line):
                ccy = line
                continue
            if line.startswith("Total"):
                tok = line.split()
                if line.startswith("Total in ") and ccy:
                    nums = [_num(x) for x in tok[3:] if _num(x) is not None]
                    if len(nums) >= 2:
                        pos_base_totals[ccy] += nums[1]
                    continue
                if len(tok) >= 3 and ccy and "Total" == tok[0]:
                    nums = [_num(x) for x in tok[1:] if _num(x) is not None]
                    if len(nums) >= 2:
                        pos_totals[ccy] += nums[1]   # cost basis, value, unrealised
                continue
            m = OPEN_ROW.match(line)
            if m and ccy:
                positions_rows.append({**m.groupdict(), "ccy": ccy, "asset": asset or ""})
            continue

        if section == "Trades":
            if line in ASSET_CLASSES:
                asset = line
                continue
            if CCY.match(line):
                ccy = line
                continue
            if re.fullmatch(rf"{DATE},", line):
                pending_date = line[:-1]
                continue
            if line.startswith("Symbol Date/Time"):
                has_cp = "C. Price" in line
                continue
            if re.fullmatch(r"\d{2}:\d{2}:\d{2}", line) or line.startswith("Total") or line in ("%", "Realized P/L"):
                continue
            fx_row = FX_TRADE_ROW if has_cp else FX_TRADE_ROW_NOCP
            m = (fx_row.match(line) if asset == "Forex" else None) or TRADE_ROW.match(line)
            if m and pending_date and ccy:
                trades.append({**m.groupdict(), "date": pending_date, "ccy": ccy, "asset": asset or ""})
                pending_date = None
            continue

        if section in ("Transaction Fees", "Other Fees", "Fees"):
            if CCY.match(line):
                ccy = line
                continue
            m = re.match(rf"^(?P<date>{DATE}),? (?:\d{{2}}:\d{{2}}:\d{{2}} )?(?P<desc>.+?) (?P<amt>{NUM})$", line)
            if m and not line.startswith("Total"):
                fees.append({"date": m.group("date"), "desc": m.group("desc"), "amt": _num(m.group("amt")), "ccy": ccy or base})
            continue

        if section in ("Dividends", "Payment In Lieu of Dividends", "Withholding Tax", "Interest", "Deposits & Withdrawals"):
            if CCY.match(line):
                ccy = line
                desc_buf = []
                continue
            if line.startswith("Total") or line.startswith("Date Description"):
                desc_buf = []
                continue
            m = DATED_AMOUNT.match(line)
            if m:
                desc = " ".join(desc_buf + ([m.group("desc")] if m.group("desc") else [])).strip()
                rec = {"date": m.group("date"), "desc": desc, "amt": _num(m.group("amt")), "ccy": ccy or base}
                {"Dividends": divs, "Payment In Lieu of Dividends": divs, "Withholding Tax": wht,
                 "Interest": interest, "Deposits & Withdrawals": deposits}[section].append(rec)
                desc_buf = []
            else:
                desc_buf.append(line)
                desc_buf = desc_buf[-3:]
            continue

        if section == "Financial Instrument Information":
            if line in ASSET_CLASSES:
                continue
            tok = [t.rstrip(",;") for t in line.split()]          # 'SYM,' when a row lists several symbols
            known = {r["sym"].strip() for r in positions_rows} | {t["sym"].strip() for t in trades}
            if tok and tok[0] in known:
                fii_sym = tok[0]                  # a row starts with the symbol; its ISIN may wrap onto later lines
                name_of.setdefault(fii_sym, "")
            elif tok and not ISIN.search(line) and re.fullmatch(r"[A-Z0-9.]{1,12}[a-z]?", tok[0]) and len(tok) > 1:
                fii_sym = tok[0]                  # a row for a symbol not held/traded in this statement
            m = ISIN.search(line)
            if m and fii_sym:
                isin_of.setdefault(fii_sym, m.group(1))
                rest = " ".join(t for t in tok if t not in (fii_sym, m.group(1)) and not re.fullmatch(r"\d{6,}", t))
                if not name_of.get(fii_sym):
                    name_of[fii_sym] = rest[:80]
                fii_sym = None
            continue

    # ---------------------------------------------------------------- build
    def key_for(sym: str) -> str:
        return instrument_key(BANK, isin_of.get(sym), sym)

    positions: List[Position] = []
    for r in positions_rows:
        sym = r["sym"].strip()
        positions.append(Position(
            instrument_key=key_for(sym), symbol=sym, description=name_of.get(sym, sym), asset_class=r["asset"],
            currency=r["ccy"], quantity=_num(r["qty"]) or 0.0, isin=isin_of.get(sym),
            multiplier=_num(r["mult"]) or 1.0, cost_basis=_num(r["cb"]), close_price=_num(r["close"]),
            market_value=_num(r["val"])))

    txs: List[Transaction] = []
    for n, t in enumerate(trades):
        d = date.fromisoformat(t["date"])
        qty, proc, comm = _num(t["qty"]) or 0.0, _num(t["proc"]) or 0.0, _num(t["comm"]) or 0.0
        sym = t["sym"].strip()
        if t["asset"] == "Forex":
            txs.extend(fx_legs(d, sym, qty, _num(t.get("tp")), proc, comm, base))
            continue
        txs.append(Transaction(d, "buy" if qty > 0 else "sell", t["ccy"], proc + comm, instrument_key=key_for(sym),
                               symbol=name_of.get(sym, sym), description=f"{'Buy' if qty > 0 else 'Sell'} {abs(qty):g} {sym}",
                               quantity=qty, price=_num(t["tp"]), fees=comm, realized_pnl=_num(t.get("rpl")),
                               external_id=f"{d}:{sym}:{qty}:{t['tp']}:{proc}:{comm}",   # content, not position
                               legacy_external_id=f"{d}:{sym}:{qty}:{t['tp']}:{n}"))
    for f in fees:
        txs.append(Transaction(date.fromisoformat(f["date"]), "fee", f["ccy"], f["amt"], description=f["desc"][:120]))
    for kind, items in (("dividend", divs), ("withholding_tax", wht), ("interest", interest)):
        for it in items:
            sym, key = None, None
            if kind != "interest":
                m = re.search(r"([A-Za-z0-9.]+)\(([A-Z]{2}[A-Z0-9]{9}\d)\)", it["desc"])    # 'SYM(ISIN) Cash Dividend'
                if m:
                    sym, key = m.group(1), m.group(2)
                    isin_of.setdefault(sym, key)
            txs.append(Transaction(date.fromisoformat(it["date"]), kind, it["ccy"], it["amt"], description=it["desc"][:150],
                                   symbol=name_of.get(sym, sym) if sym else None, instrument_key=key))
    for it in deposits:
        txs.append(Transaction(date.fromisoformat(it["date"]), "deposit" if it["amt"] > 0 else "withdrawal", it["ccy"],
                               it["amt"], description=it["desc"][:120]))

    cash = [CashBalance(c, v) for c, v in sorted(ending_cash.items()) if c != "__BASE__" and abs(v) > 0.004]
    if not cash and "__BASE__" in ending_cash:
        cash = [CashBalance(base, ending_cash["__BASE__"])]

    # ---------------------------------------------------------------- checks
    checks: List[Check] = []
    for c in sorted(pos_totals):
        actual = sum(p.market_value or 0 for p in positions if p.currency == c)
        checks.append(Check(f"Holdings value ({c})", pos_totals[c], actual, tolerance=max(1.0, abs(pos_totals[c]) * 1e-4),
                            note="Sum of Open Positions rows vs the statement's Total line"))
    if nav_total is not None:
        pos_base = 0.0
        ok = True
        for c in {p.currency for p in positions}:
            if c == base:
                pos_base += sum(p.market_value or 0 for p in positions if p.currency == c)
            elif c in pos_base_totals:
                pos_base += pos_base_totals[c]
            else:
                ok = False
        cash_base = ending_cash.get("__BASE__")
        if cash_base is None and all(c.currency == base for c in cash):
            cash_base = sum(c.amount for c in cash)
        if ok and cash_base is not None:
            checks.append(Check(f"Net asset value ({base})", nav_total, pos_base + cash_base + accruals,
                                tolerance=max(2.0, abs(nav_total) * 2e-4),
                                note="Holdings + cash (base-currency summary) + accruals vs the statement's NAV total"))
        else:
            checks.append(Check(f"Net asset value ({base})", nav_total, None, note="Holdings or cash not in base currency"))
    # each currency's items vs that currency's Cash Report section (single-currency accounts: the summary)
    ccy_sections = [c for c in cash_report if c != "BASE"] or (["BASE"] if "BASE" in cash_report else [])
    for label, items, keys in (("Deposits & withdrawals", deposits, ("Deposits", "Withdrawals")),
                               ("Dividends", divs, ("Dividends", "Payment In Lieu")),
                               ("Withholding tax", wht, ("Withholding Tax",))):
        for c in ccy_sections:
            cur = base if c == "BASE" else c
            rep_v = sum(v for k, v in cash_report[c].items() if k.startswith(keys))
            got = sum(i["amt"] for i in items if i["ccy"] == cur)
            if abs(rep_v) > 0.005 or abs(got) > 0.005:
                checks.append(Check(f"{label} vs Cash Report ({cur})", rep_v, got, tolerance=1.0, blocking=False,
                                    note="Items read from the section vs the Cash Report line for that currency"))
    if not positions_rows and not trades:
        warnings.append("No holdings or trades found — check this is a full Activity Statement.")

    return ParsedStatement(
        bank=BANK, account_ref=account or "IBKR", base_currency=base,
        period_start=p_start, period_end=p_end or date.today(),
        positions=positions, cash=cash, transactions=txs, checks=checks, warnings=warnings,
        totals={"nav": nav_total or 0.0, "accruals": accruals},
    )
