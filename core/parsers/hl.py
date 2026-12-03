"""Hargreaves Lansdown — transaction history export (CSV, the 'Portfolio Summary' download).

Layout: a few header lines (title, client name, client number, 'Valuation as at'), then
a table: Trade date, Settle date, Reference, Description, Unit cost (p), Quantity, Value (£).
One file covers a date range of one sub-account: an ISA has a capital account (buys,
sells, interest, fees, subscriptions) and an income account (dividends, swept to the
capital account by 'Transfer to Capital Account').

- The export has no holdings or cash balance: both are rebuilt from the full history of
  the account (all files imported so far), so import every year once. Several files can
  be uploaded together and are merged.
- Unit cost is in pence; values are in pounds. Securities have no ISIN or ticker in the
  file, so they're identified by name (map the Yahoo ticker once on the Mapping page).
- Transfers between the capital and income accounts are internal ('internal'): they move
  cash within the account and aren't payments.
"""
from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from core.models import CashBalance, Check, ParsedStatement, Position, Transaction

BANK = "HL"
NAME = "hl_transactions_csv"
HEADER = ["Trade date", "Settle date", "Reference", "Description", "Unit cost (p)", "Quantity", "Value (£)"]

TRADE = re.compile(r"^(?P<name>.*?)\s+(?P<qty>[\d,]+(?:\.\d+)?)\s+@\s+(?P<px>[\d,]+(?:\.\d+)?)\s*$")
DIVIDEND = re.compile(r"^(?P<name>.*?)\s+Dividend Payment\s*$", re.I)


def _text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


def _rows(raw: bytes) -> List[List[str]]:
    return list(csv.reader(io.StringIO(_text(raw))))


def _header_index(rows) -> Optional[int]:
    for i, r in enumerate(rows[:20]):
        if r and r[0].strip() == "Trade date" and len(r) >= 7 and r[2].strip() == "Reference":
            return i
    return None


def sniff(raw: bytes, file_name: str = "") -> bool:
    if not raw or raw[:2] == b"PK" or raw[:4] == b"%PDF":
        return False
    rows = _rows(raw[:4000])
    return bool(rows) and rows[0] and rows[0][0].strip().lower() == "portfolio summary" \
        and _header_index(rows) is not None


def _num(v: str) -> Optional[float]:
    v = (v or "").strip().replace(",", "").replace("£", "")
    if v in ("", "n/a", "-"):
        return None
    try:
        return float(v)
    except ValueError:
        return None


def _key(name: str) -> str:
    return "HL:" + " ".join(name.split()).upper()[:76]


def _meta(rows, label: str) -> str:
    for r in rows[:10]:
        if r and r[0].strip().lower().startswith(label.lower()) and len(r) > 1:
            return r[1].strip()
    return ""


def parse(raw: bytes, file_name: str = "") -> ParsedStatement:
    return merge([parse_one(raw, file_name)])


def parse_one(raw: bytes, file_name: str = "") -> ParsedStatement:
    rows = _rows(raw)
    hi = _header_index(rows)
    if hi is None:
        raise ValueError("No 'Trade date, Settle date, Reference, …' table found")
    client = re.sub(r"\D", "", _meta(rows, "Client Number"))
    warnings: List[str] = []
    txs: List[Transaction] = []
    mentions_isa = False
    for r in rows[hi + 1:]:
        if not r or not r[0].strip():
            continue
        r = (r + [""] * 7)[:7]
        try:
            d = datetime.strptime(r[0].strip(), "%d/%m/%Y").date()
        except ValueError:
            continue
        ref, desc = r[2].strip(), " ".join(r[3].split())
        px_p, qty, val = _num(r[4]), _num(r[5]), _num(r[6]) or 0.0
        if "stocks & shares isa" in desc.lower():
            mentions_isa = True
        # identity from the row's content (HL's own reference for trades)
        ext = "|".join([r[0].strip(), r[1].strip(), ref, desc, r[4].strip(), r[5].strip(), r[6].strip()])
        up = ref.upper()
        m = TRADE.match(desc)
        if re.fullmatch(r"[BS]\d+", up) and m:
            name = m.group("name")
            q = qty if qty is not None else float(m.group("qty").replace(",", ""))
            price = (px_p if px_p is not None else float(m.group("px").replace(",", ""))) / 100.0
            buy = up.startswith("B")
            txs.append(Transaction(d, "buy" if buy else "sell", "GBP", val, instrument_key=_key(name), symbol=name,
                                   description=f"{'Buy' if buy else 'Sell'} {q:g} {name} @ {price * 100:g}p",
                                   quantity=q if buy else -q, price=price,
                                   fees=round(abs(val) - q * price, 2) if buy else round(q * price - val, 2),
                                   external_id=f"{ref}|{d}"))
        elif up == "ST DIV" or DIVIDEND.match(desc):
            dm = DIVIDEND.match(desc)
            name = dm.group("name") if dm else desc
            txs.append(Transaction(d, "dividend", "GBP", val, instrument_key=_key(name), symbol=name,
                                   description=f"Dividend: {name}" + (f" ({qty:g} held)" if qty else ""),
                                   external_id=ext))
        elif up == "INTEREST":
            txs.append(Transaction(d, "interest", "GBP", val, description=desc, external_id=ext))
        elif up == "MANAGE FEE":
            txs.append(Transaction(d, "fee", "GBP", val, description="HL management fee", external_id=ext))
        elif desc.lower().startswith(("transfer to capital account", "transfer from income account")):
            txs.append(Transaction(d, "internal", "GBP", val, description=desc, external_id=ext))
        elif up in ("CARD WEB", "FPC", "TRANSFER") or "subscription" in desc.lower() or desc.lower().startswith(
                ("product transfer", "transfer from", "transfer to")):
            txs.append(Transaction(d, "deposit" if val >= 0 else "withdrawal", "GBP", val, description=desc,
                                   external_id=ext))
        else:
            if val:
                txs.append(Transaction(d, "other", "GBP", val, description=desc, external_id=ext))
            warnings.append(f"Unrecognised row '{ref}' on {d}.")
    dates = [t.trade_date for t in txs]
    st = ParsedStatement(bank=BANK, account_ref=f"HL {client}" if client else "HL", base_currency="GBP",
                         period_start=min(dates) if dates else None, period_end=max(dates) if dates else date.today(),
                         transactions=txs, warnings=warnings)
    st.wrapper = "ISA" if mentions_isa else None
    st.files = [file_name]
    return st


def rebuild(txs: List[Transaction]):
    """Holdings and cash from a complete history: quantities from trades, average cost,
    last trade price; cash = sum of every amount."""
    qty, cost, last_px, name = defaultdict(float), defaultdict(float), {}, {}
    cash = 0.0
    for t in sorted(txs, key=lambda x: x.trade_date):
        cash += t.amount or 0.0
        k = t.instrument_key
        if not k or t.tx_type not in ("buy", "sell", "transfer_in", "transfer_out", "corporate_action"):
            continue
        q = t.quantity or 0.0
        if q > 0:
            cost[k] += -(t.amount or 0.0) if t.tx_type == "buy" else 0.0
        elif q < 0 and qty[k] > 0:
            cost[k] -= cost[k] * min(-q, qty[k]) / qty[k]
        qty[k] += q
        if t.price:
            last_px[k] = t.price
        name[k] = t.symbol or k
    positions = [Position(instrument_key=k, symbol=name[k], description=name[k], asset_class="", currency="GBP",
                          quantity=q, cost_basis=round(cost[k], 2) if cost[k] > 0 else None,
                          close_price=last_px.get(k), market_value=(q * last_px[k]) if k in last_px else None)
                 for k, q in qty.items() if abs(q) > 1e-9]
    negative = [k for k, q in qty.items() if q < -1e-9]
    return positions, round(cash, 2), negative


def merge(parts: List[ParsedStatement], context: Optional[List[Transaction]] = None) -> ParsedStatement:
    """One statement from several HL files of the same account (overlaps removed: rows
    identical in two files are kept once). `context`: transactions of this account already
    saved, so holdings and checks see the full history when only newer files are added
    (they're used for the rebuild and checks only, not saved again)."""
    seen, txs, warnings, files = set(), [], [], []
    wrapper = None
    for p in parts:
        files += getattr(p, "files", [])
        warnings += p.warnings
        wrapper = wrapper or getattr(p, "wrapper", None)
        for t in p.transactions:
            if t.external_id in seen:
                continue
            seen.add(t.external_id)
            txs.append(t)
    txs.sort(key=lambda t: t.trade_date)
    # saved history not in these files (matched on content) completes the picture
    def ck(t):
        return (t.trade_date, t.tx_type, round(t.amount or 0, 2), round(t.quantity or 0, 6), t.instrument_key or "")
    mine = {ck(t) for t in txs}
    full = sorted(txs + [t for t in (context or []) if ck(t) not in mine], key=lambda t: t.trade_date)
    positions, cash, negative = rebuild(full)
    checks: List[Check] = []
    # trade value = quantity x unit price (+ dealing charge on buys / - on sells)
    trades = [t for t in full if t.tx_type in ("buy", "sell")]
    bad = [t for t in trades if abs(t.fees or 0) > max(20.0, 0.02 * abs(t.amount))]
    checks.append(Check("Trade values = quantity × unit price (within dealing charges)", float(len(trades)),
                        float(len(trades) - len(bad)), tolerance=0.0,
                        note="Each buy/sell's value against its quantity and price in pence"))
    # dividends: the quantity HL shows on a dividend vs holdings rebuilt from trades on that date
    divs = [t for t in full if t.tx_type == "dividend" and "held)" in (t.description or "")]
    held = defaultdict(list)
    for t in trades:
        held[t.instrument_key].append((t.trade_date, t.quantity))
    ok_div = 0
    for t in divs:
        shown = float(re.search(r"\(([\d.]+) held\)", t.description).group(1))
        # paid on the holding at the ex-dividend date, up to ~2 months before payment: any holding
        # level in that window counts (trades between ex-date and payment are common)
        ev = sorted(held.get(t.instrument_key, []))
        levels, q = set(), 0.0
        for dd, dq in ev:
            if dd <= t.trade_date - timedelta(days=75):
                q += dq
        levels.add(round(q, 6))
        for dd, dq in ev:
            if t.trade_date - timedelta(days=75) < dd <= t.trade_date:
                q += dq
                levels.add(round(q, 6))
        ok_div += round(shown, 6) in levels
    checks.append(Check("Dividend holdings match the rebuilt quantities", float(len(divs)), float(ok_div),
                        tolerance=0.0, blocking=False,
                        note="HL shows the holding (at the ex-dividend date) on each dividend; the trades "
                             "should add up to it (needs the capital account's files too)"))
    internal = [t for t in full if t.tx_type == "internal"]
    checks.append(Check("Income → capital account transfers balance", 0.0,
                        round(sum(t.amount for t in internal), 2), tolerance=0.01, blocking=False,
                        note="'Transfer to Capital Account' and 'Transfer from Income Account' should cancel "
                             "(needs both sub-accounts' files)"))
    checks.append(Check("No negative holdings after rebuilding", 0.0, float(len(negative)), tolerance=0.0,
                        note="Quantities rebuilt from every buy and sell in the files"))
    warnings = list(dict.fromkeys(warnings))
    warnings.append("HL's export has no holdings or cash balance: both are rebuilt from the full history, so "
                    "import every year (both sub-accounts). Holdings are valued at the last trade price until a "
                    "Yahoo ticker is mapped on the Mapping page.")
    dates = [t.trade_date for t in txs]
    acct = next((p.account_ref for p in parts if p.account_ref != "HL"), parts[0].account_ref if parts else "HL")
    st = ParsedStatement(bank=BANK, account_ref=acct, base_currency="GBP",
                         period_start=min(dates) if dates else None, period_end=max(dates) if dates else date.today(),
                         positions=positions, cash=[CashBalance("GBP", cash)], transactions=txs, checks=checks,
                         warnings=warnings, rebuild_from_history=True, wrapper=wrapper)
    st.files = files
    return st
