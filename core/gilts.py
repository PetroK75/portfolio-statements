"""UK gilt prices from Hargreaves Lansdown's public gilt price table.

Yahoo doesn't list gilts, the DMO's price data blocks automated downloads and the LSE's
website terms forbid automated access. HL's terms allow downloading extracts of its pages
for personal, domestic use, so the app reads the public table at most every few hours.
The request sends nothing about your holdings: the whole public list is downloaded and
your gilts are looked up in it by coupon and maturity date.

Prices are clean (without accrued interest), per £100 nominal, delayed 15+ minutes.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Dict, Optional, Tuple

URL = "https://www.hl.co.uk/shares/corporate-bonds-gilts/bond-prices/uk-gilts"
NAME = re.compile(r"\bTreasury\b\s+(?P<cpn>\d+(?:\.\d+)?)%\s+(?P<mat>\d{2}/\d{2}/\d{4})", re.I)


def gilt_id(text: str) -> Optional[Tuple[float, date]]:
    """(coupon %, maturity) from a gilt's name, e.g. 'Treasury 0.5% 22/10/2061 Gilt'."""
    m = NAME.search(text or "")
    if not m:
        return None
    return float(m.group("cpn")), datetime.strptime(m.group("mat"), "%d/%m/%Y").date()


def _cells(row: str):
    return [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).replace("&amp;", "&").strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)]


def parse(html: str) -> Dict[Tuple[float, date], dict]:
    """{(coupon, maturity): {'price': clean price per £100, 'isin': ..., 'name': ...}}"""
    i, j = html.find("<table"), html.find("</table>")
    if i < 0 or j < 0:
        return {}
    rows = re.findall(r"<tr.*?</tr>", html[i:j], re.S)
    if not rows:
        return {}
    head = [c.split(" ")[0].lower() for c in _cells(rows[0])]
    try:
        ic, im, ip = head.index("coupon"), head.index("maturity"), head.index("price")
    except ValueError:
        return {}
    out = {}
    for r in rows[1:]:
        c = _cells(r)
        if len(c) <= max(ic, im, ip):
            continue
        try:       # the table's own coupon and maturity columns (names abbreviate dates: '31/01/29', '2033')
            gid = (float(c[ic]), datetime.strptime(c[im], "%d %B %Y").date())
            px = float(c[ip].replace(",", ""))
        except ValueError:
            continue           # e.g. strips (no coupon)
        isin = re.search(r"\bGB[0-9A-Z]{10}\b", c[0])
        if px > 0:
            out[gid] = {"price": px, "isin": isin.group(0) if isin else None, "name": c[0].split(" GBP")[0]}
    return out


def fetch() -> Dict[Tuple[float, date], dict]:
    """Download and parse the table; {} if it can't be read (holdings then keep their
    last trade price)."""
    import requests
    try:
        r = requests.get(URL, timeout=20, headers={"User-Agent": "Mozilla/5.0 (personal portfolio app)"})
        if r.status_code != 200:
            return {}
        return parse(r.text)
    except Exception:
        return {}
