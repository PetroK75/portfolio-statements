"""Parser registry. Each parser module exposes BANK, NAME, sniff(raw, file_name)
and parse(raw_bytes, file_name) -> ParsedStatement. All parsing is local code:
no statement content is sent to any external service."""
from __future__ import annotations

from typing import Optional

from core.parsers import generali, hl, ibkr, ibkr_pdf, property_ledger, saxo, saxo_pdf, swissquote, wise

PARSERS = [ibkr, ibkr_pdf, saxo, saxo_pdf, swissquote, hl, generali, wise, property_ledger]

SUPPORTED = ("IBKR Activity Statement (CSV or PDF), Saxo Transaction and balance report (PDF), "
             "Saxo Aggregated Amounts (Excel), Swissquote transactions (CSV or Excel), "
             "Hargreaves Lansdown transaction history (CSV), Banca Generali account movements (PDF), "
             "Wise account statement (Excel or CSV), property ledger workbook (Excel)")


def detect(raw: bytes, file_name: str = "") -> Optional[object]:
    for p in PARSERS:
        try:
            if p.sniff(raw, file_name):
                return p
        except Exception:
            continue
    return None


def by_bank(bank: str):
    return [p for p in PARSERS if p.BANK == bank]
