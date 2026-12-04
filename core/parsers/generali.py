"""Banca Generali — current account 'Lista movimenti contabili' (PDF, Italian).

Each row: booking date, value date, currency, amount (Italian format 1.234,56), the
operation type, the running balance; the description continues on the next lines. Rows
are listed newest first and every balance = the one below it + the row's amount, which is
checked. The account has no holdings: securities sold from the linked dossier arrive as
'COMPRAVENDITA TITOLI' with the security and quantity in the text and are booked as
sales (their cost needs an opening lot, e.g. the value at inheritance). Exports of
overlapping periods are matched on each row's content (dates, amount, balance, type).
"""
from __future__ import annotations

import io
import re
from datetime import date, datetime
from typing import List, Optional

from core.models import CashBalance, Check, ParsedStatement, Transaction

BANK = "Generali"
NAME = "generali_movimenti_pdf"

ROW = re.compile(r"^(\d{2}/\d{2}/\d{4}) (\d{2}/\d{2}/\d{4}) ([A-Z]{3}) (-?[\d.]+,\d{2}) (.*?) (-?[\d.]+,\d{2})$")
HEADER = "Data Valuta Divisa Importo Descrizione Operazione Saldo Movimento"
FURNITURE = re.compile(r"^(con \* sono evidenziati|Data Valuta Divisa|\d{1,2} \w+ \d{4}( \d{2}\.\d{2})?$|\d{2}\.\d{2}$)")

TRADE = [
    re.compile(r"(?P<side>Vendita|Acquisto) azioni:\s*(?P<name>.*?)\s+quantit\S*\s+(?P<qty>[\d.,]+)", re.I),
    re.compile(r"(?P<side>Vendita|Acquisto) Fondi:\s*(?P<name>.*?)\s+n\S*\s+quote\s+(?P<qty>[\d.,]+)", re.I),
    re.compile(r"(?P<side>Vendita|Acquisto)\s+(?P<name>.*?)\s+valore nominale\s+(?P<qty>[\d.,]+)\s*EUR", re.I),
]
FEES = ("COMM", "CANONE", "RECUPERO BOLLI", "IMP.SOST", "SPESE", "COMMISSIONI", "IMPOSTA")


def num(s: str) -> float:
    return float(s.replace(".", "").replace(",", "."))


def _text(raw: bytes) -> str:
    import pdfplumber
    with pdfplumber.open(io.BytesIO(raw)) as pdf:
        return "\n".join(p.extract_text() or "" for p in pdf.pages)


def sniff(raw: bytes, file_name: str = "") -> bool:
    if raw[:4] != b"%PDF":
        return False
    try:
        t = _text(raw)
    except Exception:
        return False
    return "Lista movimenti contabili" in t and HEADER in t and "Saldo Contabile Attuale" in t


def _clean_name(s: str) -> str:
    s = re.sub(r"\s*\((MILANO|XETRA|PARIGI|NEW YORK|NASDAQ|LONDRA|FRANCOFORTE|MADRID|AMSTERDAM)\)\s*", " ", s, flags=re.I)
    return " ".join(s.split()).strip(" .")


def _counterparty(op: str, desc: str) -> Optional[str]:
    m = re.search(r"A FAVORE DI\s+(.*?)\s+(?:C\.\s*BENEF|CRO|NOTE:)", desc)
    if m:
        return " ".join(m.group(1).split())
    m = re.search(r"\bO/C\s+(.*?)\s+(?:NOTE:|CRO|$)", desc)
    if m:
        return " ".join(m.group(1).split())
    m = re.search(r"\bord\.\s+(.*?)(?:\s+[A-Z]+\s+DU\b|\s+ROUTE\b|\s+\d|$)", desc)
    if m:
        return " ".join(m.group(1).split())
    return None


def _note(desc: str) -> Optional[str]:
    m = re.search(r"NOTE:\s*(.*)$", desc)
    return " ".join(m.group(1).split())[:80] if m and m.group(1).strip() else None


def parse(raw: bytes, file_name: str = "") -> ParsedStatement:
    return parse_text(_text(raw))


def parse_text(text: str) -> ParsedStatement:
    acct = re.search(r"Conto:\s*([\d\s-]+?)\s+IT", text)
    account_ref = "Generali " + re.sub(r"\s+", "", acct.group(1)) if acct else "Generali"
    rows, cur = [], None
    for line in text.splitlines():
        line = line.strip()
        m = ROW.match(line)
        if m:
            cur = {"d": datetime.strptime(m.group(1), "%d/%m/%Y").date(),
                   "v": datetime.strptime(m.group(2), "%d/%m/%Y").date(), "ccy": m.group(3),
                   "amt": num(m.group(4)), "op": m.group(5).strip(), "bal": num(m.group(6)), "more": []}
            rows.append(cur)
        elif cur is not None and line and not FURNITURE.match(line) and not line.startswith("Pag."):
            cur["more"].append(line)
    warnings: List[str] = []
    txs: List[Transaction] = []
    for r in rows:
        op, desc = r["op"], " ".join(r["more"])
        ext = f"{r['d']}|{r['v']}|{r['amt']:.2f}|{r['bal']:.2f}|{op}"
        amt, d, ccy = r["amt"], r["d"], r["ccy"]
        up = op.upper()
        if up.startswith("COMPRAVENDITA TITOLI"):
            m = next((p.search(desc) for p in TRADE if p.search(desc)), None)
            if m:
                name, q = _clean_name(m.group("name")), num(m.group("qty"))
                buy = m.group("side").lower() == "acquisto"
                txs.append(Transaction(d, "buy" if buy else "sell", ccy, amt, instrument_key=f"GEN:{name.upper()}"[:80],
                                       symbol=name, description=f"{'Buy' if buy else 'Sell'} {q:g} {name}",
                                       quantity=q if buy else -q, price=abs(amt) / q if q else None, external_id=ext))
                continue
            warnings.append(f"Securities trade on {d} whose security couldn't be read.")
            txs.append(Transaction(d, "other", ccy, amt, description=op, external_id=ext))
        elif up.startswith("DELEGA UNICA"):
            txs.append(Transaction(d, "withdrawal" if amt < 0 else "deposit", ccy, amt,
                                   description="Tax payment (F24): Agenzia delle Entrate", external_id=ext))
        elif up.startswith("STORNO"):
            why = re.search(r"Motivo storno\s+\S+\s+(.*?)$", desc)
            txs.append(Transaction(d, "deposit" if amt >= 0 else "withdrawal", ccy, amt,
                                   description="Returned transfer: " + (" ".join(why.group(1).split())[:60] if why else "storno"),
                                   external_id=ext))
        elif up.startswith(FEES):
            txs.append(Transaction(d, "fee", ccy, amt, description=op.title(), external_id=ext))
        elif up.startswith(("VS.DISPOSIZIONE", "BONIFICO", "DISP.G/CONTO", "GIROCONTO", "ADDEBITO", "ACCREDITO")):
            who = _counterparty(op, desc)
            if up.startswith("DISP.G/CONTO"):
                who = who or ("Estate share (quota erede)" if "EREDE" in desc.upper() else "Internal transfer")
            note = _note(desc)
            kind = "Transfer out" if amt < 0 else "Transfer in"
            txs.append(Transaction(d, "withdrawal" if amt < 0 else "deposit", ccy, amt,
                                   description=f"{kind}: {who}" + (f" — {note}" if note else "") if who else
                                   f"{kind} (counterparty not given — label it on the Payments page)",
                                   external_id=ext))
        else:
            txs.append(Transaction(d, "other", ccy, amt, description=op, external_id=ext))
            warnings.append(f"Unrecognised operation '{op}' on {d}.")
    checks: List[Check] = []
    ok = sum(abs(rows[i]["bal"] - (rows[i + 1]["bal"] + rows[i]["amt"])) < 0.01 for i in range(len(rows) - 1))
    checks.append(Check("Running balance: each row = the one before + its amount", float(max(len(rows) - 1, 0)),
                        float(ok), tolerance=0.0, note="Every balance on the statement against the amounts"))
    cur_bal = re.search(r"Saldo Contabile Attuale:\s*([A-Z]{3})\s*(-?[\d.]+,\d{2})", text)
    if rows and cur_bal:
        checks.append(Check("Current balance shown = balance after the latest row", num(cur_bal.group(2)), rows[0]["bal"],
                            tolerance=0.01, blocking=False,
                            note="Only equal when the export runs up to today (an earlier period ends before)"))
    dates = [r["d"] for r in rows]
    cash = [CashBalance(rows[0]["ccy"], rows[0]["bal"])] if rows else []
    sold = [t for t in txs if t.tx_type == "sell"]
    if sold:
        warnings.append(f"{len(sold)} sale(s) of securities from the linked dossier: the purchases aren't in this "
                        "account, so add opening lots for them (date acquired or inherited, cost or probate value, "
                        "quantity) for the Tax page.")
    return ParsedStatement(bank=BANK, account_ref=account_ref, base_currency=rows[0]["ccy"] if rows else "EUR",
                           period_start=min(dates) if dates else None, period_end=max(dates) if dates else date.today(),
                           cash=cash, transactions=txs, checks=checks, warnings=warnings)
