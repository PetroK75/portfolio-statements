"""Parser registry. Each parser module exposes BANK, NAME, sniff(raw, file_name)
and parse(raw_bytes, file_name) -> ParsedStatement. All parsing is local code:
no statement content is sent to any external service."""
from __future__ import annotations

from typing import Optional

from core.parsers import ibkr, saxo, saxo_pdf

PARSERS = [ibkr, saxo, saxo_pdf]  # add hl, sq here as they're written

SUPPORTED = ("IBKR Activity Statement (CSV), Saxo Transaction and balance report (PDF), "
             "Saxo Aggregated Amounts (Excel)")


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
