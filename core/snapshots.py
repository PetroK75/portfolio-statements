"""Month-end reports from the banks (e.g. Saxo's monthly Portfolio Report): what was held at each
month-end and at what price. Saved holdings are a record to check the history against; option prices
from them become own marks (source 'statement'), so past month-ends use the bank's own price rather than
the option model. Read with local code only; nothing is sent anywhere."""
from __future__ import annotations

import datetime as dt
import io
import re
from typing import Dict, List, Optional, Tuple

import pandas as pd
from sqlalchemy import and_, delete, insert, select

from core import db, own_marks
from core.automap import SAXO_UNDERLYING

_NUM = r"-?[\d,]+(?:\.\d+)?"
_OPT = re.compile(rf"^(?P<ccy>[A-Z]{{3}})\s+(?P<ls>Long|Short)\s+(?P<q>{_NUM})\s+(?P<fx>{_NUM})\s+"
                  rf"(?P<exp>\d{{2}}-[A-Za-z]{{3}}-\d{{4}})\s+(?P<k>{_NUM})\s+(?P<cp>Put|Call)\s+(?P<open>{_NUM})\s+"
                  rf"(?P<px>{_NUM})\s+(?P<chg>{_NUM})%\s+(?P<pl>{_NUM})\s+(?P<expo>{_NUM})\s+(?P<mv>{_NUM})\s+"
                  rf"(?P<w>{_NUM})%")
_NAME = re.compile(r"(.*?)(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\d{4}\d*$")


def _n(s: str) -> float:
    return float(s.replace(",", ""))


def _text(raw: bytes) -> str:
    import pdfplumber
    with pdfplumber.open(io.BytesIO(raw)) as p:
        return "\n".join((pg.extract_text() or "") for pg in p.pages)


def is_saxo_report(text: str) -> bool:
    return "Portfolio Report" in text and "SaxoBank" in text.replace(" ", "")


def saxo_report(raw: bytes) -> Tuple[Optional[dt.date], Optional[str], str, List[dict]]:
    """(month-end date, account, report currency, option holdings) from a Saxo monthly Portfolio Report.
    Each holding: instrument_key, description, quantity (contracts, short negative), price per share,
    currency, market_value (report currency)."""
    return saxo_report_text(_text(raw))


def saxo_report_text(text: str) -> Tuple[Optional[dt.date], Optional[str], str, List[dict]]:
    if not is_saxo_report(text):
        return None, None, "", []
    a = re.search(r"As\s*of\s*\n?\s*(\d{2}-[A-Za-z]{3}-\d{4})", text)
    day = dt.datetime.strptime(a.group(1), "%d-%b-%Y").date() if a else None
    acct = re.search(r"\bCH\s*-\s*(\d+)", text)
    rc = re.search(r"Currency:\s*([A-Z]{3})", text)
    lines, out = text.splitlines(), []
    for i, line in enumerate(lines):
        r = _OPT.match(line.strip())
        if not r:
            continue
        name = lines[i - 1].strip()
        m = _NAME.match(name)
        und = SAXO_UNDERLYING.get((m.group(1) if m else name).upper().replace(" ", ""))
        if not und:
            continue
        exp = dt.datetime.strptime(r["exp"], "%d-%b-%Y").date()
        k, cp = _n(r["k"]), r["cp"][0]
        out.append(dict(instrument_key=f"Saxo:OPT:{und}:{exp.isoformat()}:{k:g}:{cp}",
                        description=f"{und} {exp:%d %b %Y} {k:g} {r['cp']}", quantity=_n(r["q"]),
                        price=_n(r["px"]), currency=r["ccy"], market_value=_n(r["mv"])))
    return day, (f"Saxo {acct.group(1)}" if acct else "Saxo"), (rc.group(1) if rc else ""), out


def save(engine, account: str, day: dt.date, rows: List[dict], report_ccy: str, source: str) -> int:
    """Replace the account's holdings for that month-end with these, and save their prices as own marks
    (source 'statement') on the report date and on the calendar month-end after it, replacing the option
    model's marks in between. Returns the number of holdings saved."""
    t = db.snapshot_positions
    month_end = (pd.Timestamp(day) + pd.offsets.MonthEnd(0)).date()
    with engine.begin() as conn:
        conn.execute(delete(t).where(and_(t.c.account == account, t.c.day == day)))
        for r in rows:
            conn.execute(insert(t).values(account=account, day=day, report_currency=report_ccy, source=source,
                                          **{k: r[k] for k in ("instrument_key", "description", "quantity",
                                                               "price", "currency", "market_value")}))
        for r in rows:
            conn.execute(delete(db.own_marks).where(and_(
                db.own_marks.c.instrument_key == r["instrument_key"], db.own_marks.c.day > day,
                db.own_marks.c.day <= month_end, db.own_marks.c.source == own_marks.MODEL)))
    own_marks._forget(engine)                      # marks deleted above: read them again
    days = {day, month_end}
    own_marks.save(engine, [(r["instrument_key"], d, r["price"], own_marks.STATEMENT) for r in rows for d in days],
                   keep_sources=(own_marks.MANUAL,))
    return len(rows)


def table(engine) -> pd.DataFrame:
    return db.read_table(engine, db.snapshot_positions)


def _expiry(key: str) -> dt.date:
    try:
        return dt.date.fromisoformat(key.split(":")[3])
    except (IndexError, ValueError):
        return dt.date.max


def check_against_trades(snap: pd.DataFrame, tx: pd.DataFrame) -> pd.DataFrame:
    """Each month-end: the contracts the report shows versus what the trades say was held then (units
    bought less sold up to that day). Rows where they differ, for you to look at."""
    if snap.empty:
        return snap
    t = tx[tx["instrument_key"].astype(str).str.startswith("Saxo:OPT:")].copy() if not tx.empty else tx
    t["trade_date"] = pd.to_datetime(t["trade_date"]).dt.date
    out = []
    for day, g in snap.groupby("day"):
        held = (t[t["trade_date"] <= day].groupby("instrument_key")["quantity"].sum()
                if not t.empty else pd.Series(dtype=float))
        held = held[(held.abs() > 1e-9) & held.index.map(lambda k: _expiry(k) >= day)]   # expired: not held
        rep = g.set_index("instrument_key")["quantity"]
        for k in sorted(set(rep.index) | set(held.index)):
            a, b = float(rep.get(k, 0.0)), float(held.get(k, 0.0))
            if abs(a - b) > 1e-9:
                out.append(dict(day=day, contract=k, report=a, trades=b))
    return pd.DataFrame(out)


# --------------------------------------------------------------------------- #
# Whole month-end reports: every holding (quantity, price, value) and the cash, with the report's own
# total so each read can be checked. One row per holding:
#   instrument_key, description, kind ('security' | 'crypto' | 'option' | 'cash'), quantity, price (per
#   unit, quote currency), currency, value (report currency).
# --------------------------------------------------------------------------- #
_ISIN = r"[A-Z]{2}[A-Z0-9]{9}\d"
_Q = r"-?[\d',]+(?:\.\d+)?"


def _v(s: str) -> float:
    return float(s.replace("'", "").replace(",", ""))


def crypto_key(symbol: str) -> str:
    """Swissquote's key for a coin: 'XBT' -> 'EX0X00XBT000' (as in its transaction exports)."""
    return f"EX0X00{symbol.upper()}000"


def sq_report_text(text: str) -> dict:
    """A Swissquote 'Portfolio performance' report (both layouts). {day, account, currency, total, rows}."""
    head = re.search(r"(?:at|as of)\s+(\d{2}\.\d{2}\.\d{4})", text)
    acct = re.search(r"Account\s*(\d{6,8})", text)
    if not head or "Swissquote" not in text:
        return {}
    day = dt.datetime.strptime(head.group(1), "%d.%m.%Y").date()
    rows, lines = [], [l.strip() for l in text.splitlines()]
    for i, l in enumerate(lines):
        # cash: 'EUR 12345602 Current Account (EUR) 1'000.00 1.00000 1'000.00 0.10' / 'EUR PORTFOLIO 1234560 1'000.00 1.0 1'000.00 0.10'
        m = re.match(rf"^([A-Z]{{3}})\s+(?:\d+\s+Current Account \([A-Z]{{3}}\)|PORTFOLIO\s+\d+)\s+({_Q})\s+({_Q})\s+({_Q})\s+{_Q}$", l)
        if m:
            rows.append(dict(instrument_key=None, description=f"Cash {m[1]}", kind="cash", quantity=_v(m[2]),
                             price=1.0, currency=m[1], value=_v(m[4])))
            continue
        # crypto, old: 'XBT Position inXBT 1.0 20'000.00 20'000.00 1.00'; new: 'XBT Bitcoin 2.0 80'000.00 160'000.00 5.00'
        m = re.match(rf"^([A-Z]{{2,5}})\s+(?:Position in\s*[A-Z]+|[A-Za-z][A-Za-z .]*?)\s+({_Q})\s+({_Q})\s+({_Q})\s+{_Q}$", l)
        if m and not re.match(r"^(EUR|USD|CHF|GBP|CAD)\b", l):
            rows.append(dict(instrument_key=crypto_key(m[1]), description=m[1], kind="crypto", quantity=_v(m[2]),
                             price=_v(m[3]), currency="EUR", value=_v(m[4])))
            continue
        # older layout: 'qty NAME ISIN avg price dd.mm.yyyy [value in its currency] valEUR %'
        m = re.match(rf"^([\d']+(?:\.\d+)?)\s*([A-Za-z&].+?)\s*({_ISIN})\s+({_Q})\s+({_Q})\s+\d{{2}}\.\d{{2}}\.\d{{4}}((?:\s+{_Q})+)$", l)
        if m:
            nums = m[6].split()
            rows.append(dict(instrument_key=m[3], description=m[2], kind="security", quantity=_v(m[1]),
                             price=_v(m[5]), currency=None, value=_v(nums[-2])))
            continue
        # newer layout: 'qty avg dd.mm.yyyy price [market value] pnl valEUR %' between the name and the ISIN line
        m = re.match(rf"^({_Q})\s+({_Q})\s+\d{{2}}\.\d{{2}}\.\d{{4}}\s+({_Q})((?:\s+{_Q})+)$", l)
        isin_at = next((j for j in (i + 1, i + 2) if j < len(lines) and re.fullmatch(_ISIN, lines[j])), None)
        if m and isin_at is not None:
            nums = m[4].split()
            rows.append(dict(instrument_key=lines[isin_at], description=lines[i - 1], kind="security",
                             quantity=_v(m[1]), price=_v(m[3]), currency=None, value=_v(nums[-2])))
    tot = re.search(rf"(?:Total assets in EUR|Total Portfolio Value|Evaluation on \d{{2}}\.\d{{2}}\.\d{{4}})\s+({_Q})", text)
    total = _v(tot.group(1)) if tot else None
    listed = sum(r["value"] for r in rows if r["value"] is not None)
    if total is not None and total - listed > 1:    # in the total but not listed (e.g. a gold bar held in custody)
        rows.append(dict(instrument_key=None, description="not itemised in the report", kind="not itemised",
                         quantity=None, price=None, currency="EUR", value=round(total - listed, 2)))
    return dict(day=day, account=f"SQ {acct.group(1)}" if acct else "SQ", currency="EUR", total=total, rows=rows)


def ibkr_report_text(text: str) -> dict:
    """An IBKR Activity Statement (monthly). Holdings from 'Open Positions' (prices in their currency),
    their ISINs from 'Financial Instrument Information', cash from the 'Cash Report'."""
    per = re.search(r"(?:Activity Statement|MTM Summary)\s*\n\s*(?:\w+ \d+, \d{4} - )?(\w+ \d+, \d{4})", text)
    if not per:
        return {}
    day = dt.datetime.strptime(per.group(1), "%B %d, %Y").date()
    base = re.search(r"Base Currency\s+([A-Z]{3})", text)
    isin = dict(re.findall(rf"^([A-Z][A-Za-z0-9.]*)\s+.*?\b\d{{5,}}\s+({_ISIN})\b", text, re.M))
    rows, ccy = [], None
    op = text.find("Open Positions")
    end = text.find("Trades", op) if op >= 0 else -1
    for l in (text[op:end] if op >= 0 else "").splitlines():
        l = l.strip()
        if re.fullmatch(r"[A-Z]{3}", l):
            ccy = l
            continue
        m = re.match(rf"^([A-Z][A-Za-z0-9.]*)\s+({_Q})\s+(\d+)\s+({_Q})\s+({_Q})\s+({_Q})\s+({_Q})\s+{_Q}\s+{_Q}(?:\s+\S+)?$", l)
        if m and m[1] != "Total":
            rows.append(dict(instrument_key=isin.get(m[1], f"IBKR:{m[1]}"), description=m[1], kind="security",
                             quantity=_v(m[2]) * float(m[3]), price=_v(m[6]), currency=ccy, value=_v(m[7])))
    for c, amt in re.findall(rf"\n([A-Z]{{3}})\nStarting Cash[^\n]*\n(?:[^\n]*\n)*?Ending Cash\s+({_Q})", text):
        rows.append(dict(instrument_key=None, description=f"Cash {c}", kind="cash", quantity=_v(amt), price=1.0,
                         currency=c, value=None))
    if op < 0:      # an older 'MTM Summary': each holding's row ends with 11 numbers:
        # qty before, qty, price before, price, value before, value, then five P/L columns
        mtm = text[text.find("Mark-to-Market"):].split("\nForex")[0]
        num = re.compile(rf"^(?:{_Q}|-)$")
        for line in mtm.splitlines():
            tok = line.split()
            if len(tok) < 12 or not re.fullmatch(r"[A-Z][A-Za-z0-9.]*", tok[0]) or tok[0] == "Total" \
                    or not all(num.match(x) for x in tok[-11:]) or re.search(r"\d{4}-\d{2}-\d{2}", line):
                continue
            q, p, v = tok[-10], tok[-8], tok[-6]
            if q != "-" and _v(q):
                rows.append(dict(instrument_key=isin.get(tok[0], f"IBKR:{tok[0]}"), description=tok[0], kind="security",
                                 quantity=_v(q), price=_v(p), currency=None, value=_v(v)))
    for label in ("Cash", "Interest Accruals", "Dividend Accruals"):   # net asset value table, base currency
        m = re.search(rf"\n{label}\s+{_Q}\s+{_Q}\s+{_Q}\s+({_Q})\s", text)
        if m:
            rows.append(dict(instrument_key=None, description=label.lower(), kind="cash total" if label == "Cash"
                             else "accruals", quantity=None, price=None, currency=None, value=_v(m.group(1))))
    nav = re.search(rf"\nTotal\s+{_Q}\s+({_Q})\s+{_Q}\s+({_Q})", text)
    who = re.search(r"\nAccount\s+(U\d+)", text)
    return dict(day=day, account=f"IBKR {who.group(1)}" if who else "IBKR", currency=base.group(1) if base else "GBP",
                total=_v(nav.group(2)) if nav else None, rows=rows)


def saxo_full_text(text: str) -> dict:
    """A Saxo monthly Portfolio Report: stocks and ETFs (by ISIN), listed options and cash."""
    day, acct, rc, opts = saxo_report_text(text)
    if day is None:
        return {}
    rows = [dict(instrument_key=o["instrument_key"], description=o["description"], kind="option",
                 quantity=o["quantity"], price=o["price"], currency=o["currency"], value=o["market_value"])
            for o in opts]
    lines = text.splitlines()
    row = re.compile(r"(?:^|\s)([A-Z]{3})\s+(?:(?!Long\b|Short\b)[A-Za-z]+\s+){0,2}(-?[\d,]+)\s+[\d.]+\s+[\d.,]+\s+"
                     r"([\d.,]+)\s+-?[\d.,]+\s?%\s+-?[\d.,]+\s+([\d.,]+)\s+-?[\d.]+\s?%$")
    used = set()
    for i, line in enumerate(lines):
        m = row.search(line.strip())
        if not m:
            continue
        isin = None
        for j in (i, i + 1, i - 1, i - 2, i + 2):
            if 0 <= j < len(lines) and j not in used:
                k = re.search(rf"({_ISIN})", lines[j])
                if k:
                    isin, _ = k.group(1), used.add(j)
                    break
        if not isin:
            continue
        rows.append(dict(instrument_key=isin, description=isin, kind="security", quantity=_v(m[2]),
                         price=_v(m[3]), currency=m[1], value=_v(m[4])))
    for c, v in re.findall(rf"\n\d+/\d+\s+([A-Z]{{3}})\s+({_Q})", text):
        rows.append(dict(instrument_key=None, description=f"Cash {c}", kind="cash", quantity=_v(v), price=1.0,
                         currency=c, value=None))
    for label, kind in (("Cash", "cash total"), (r"Total\s*Accruals", "accruals")):   # in the report's currency
        m = re.search(rf"\n{label}\s+-\s+({_Q})\s", text)
        if m:
            rows.append(dict(instrument_key=None, description=kind, kind=kind, quantity=None, price=None,
                             currency=rc, value=_v(m.group(1))))
    tot = re.search(rf"Grand\s*Total\s+{_Q}\s+(?:{_Q}\s+)?(?:{_Q}%?\s+)?({_Q})\s+(?:100\.0\d|99\.9\d)", text)
    return dict(day=day, account=acct, currency=rc, total=_v(tot.group(1)) if tot else None, rows=rows)


def read_report(raw: bytes) -> dict:
    """Any supported month-end report: Saxo, Swissquote or IBKR. {} when not recognised."""
    text = _text(raw)
    if is_saxo_report(text):
        return saxo_full_text(text)
    if "Interactive Brokers" in text and ("Activity Statement" in text or "MTM Summary" in text):
        return ibkr_report_text(text)
    if "Swissquote" in text and "Portfolio performance" in text:
        return sq_report_text(text)
    return {}


# --------------------------------------------------------------------------- #
# The compact table: every report's rows as text, one line each, so a whole folder of reports can be moved
# into the app as a single paste or file. Columns (separated by ';'):
#   account;day;kind;instrument_key;quantity;price;currency;value;description
# --------------------------------------------------------------------------- #
TABLE_COLS = ["account", "day", "kind", "instrument_key", "quantity", "price", "currency", "value", "description"]


def _cell(v) -> str:
    if v is None or (isinstance(v, float) and v != v):
        return ""
    if isinstance(v, float):
        return f"{v:.10g}"
    return str(v).replace(";", ",").replace("\n", " ")


def to_table(reports) -> str:
    """Reports (as read_report gives them) → the compact table, with a header line."""
    out = [";".join(TABLE_COLS)]
    for r in reports:
        if not r:
            continue
        out.append(";".join(_cell(x) for x in (r["account"], r["day"].isoformat(), "total", "", "", "", r["currency"],
                                                 r["total"], "report total")))
        for x in r["rows"]:
            out.append(";".join(_cell(x.get(c)) if c not in ("account", "day") else
                                (r["account"] if c == "account" else r["day"].isoformat()) for c in TABLE_COLS))
    return "\n".join(out)


def parse_table(text: str) -> pd.DataFrame:
    """The compact table back into rows (header optional; lines that don't fit are skipped)."""
    recs = []
    for line in (text or "").splitlines():
        p = line.split(";")
        if len(p) < 8 or p[0] == "account":
            continue
        p += [""] * (len(TABLE_COLS) - len(p))
        try:
            day = dt.date.fromisoformat(p[1])
        except ValueError:
            continue
        num = lambda s: float(s) if s not in ("", None) else None      # noqa: E731
        try:
            recs.append(dict(account=p[0], day=day, kind=p[2], instrument_key=p[3] or None, quantity=num(p[4]),
                             price=num(p[5]), currency=p[6] or None, value=num(p[7]), description=p[8] or None))
        except ValueError:
            continue
    return pd.DataFrame(recs, columns=TABLE_COLS)


def save_table(engine, df: pd.DataFrame, source: str) -> int:
    """Replace the saved month-end rows of every (account, day) in df with df's rows. Returns rows saved."""
    t = db.snapshot_positions
    if df.empty:
        return 0
    with engine.begin() as conn:
        for (acct, day), _ in df.groupby(["account", "day"]):
            conn.execute(delete(t).where(and_(t.c.account == acct, t.c.day == day)))
        n = 0
        for i, r in enumerate(df.to_dict("records")):
            r = {k: (None if v is None or (isinstance(v, float) and v != v) else v) for k, v in r.items()}
            key = r["instrument_key"] if isinstance(r["instrument_key"], str) and r["instrument_key"] else \
                f"{r['kind']}:{r['currency'] or ''}:{i}"
            conn.execute(insert(t).values(account=r["account"], day=r["day"], instrument_key=key[:80],
                                          description=(r["description"] or "")[:255], quantity=r["quantity"],
                                          price=r["price"], currency=r["currency"], market_value=r["value"],
                                          kind=r["kind"], source=source))
            n += 1
    return n


PRICED = ("security", "crypto", "option")


def price_points(engine) -> Dict[str, pd.Series]:
    """{instrument_key: month-end prices from the reports (per unit, in the currency the report gives)}, plus
    {key: currency} — for the history to use instead of market data on those days."""
    key = (engine.url.render_as_string(hide_password=True), db.data_version())
    hit = _points_memo.get("v")
    if hit and hit[0] == key:
        return hit[1]
    t = db.snapshot_positions
    with engine.connect() as conn:
        rows = conn.execute(select(t.c.instrument_key, t.c.day, t.c.price, t.c.currency, t.c.quantity,
                                   t.c.market_value, t.c.account)
                            .where(t.c.kind.in_(PRICED), t.c.price.isnot(None))).all()
    out = _points(rows)
    _points_memo["v"] = (key, out)                 # saving reports writes the table: the data version moves on
    return out


_points_memo: dict = {}


VALUE_IN_EUR = ("SQ", "Saxo")    # these reports give every line's value in euros, whatever the price currency


def _points(rows) -> tuple:
    pts: Dict[str, dict] = {}
    ccy: Dict[str, str] = {}
    for k, d, p, c, q, v, acct in rows:
        p = float(p)
        if q and v and str(acct or "").split(" ")[0] in VALUE_IN_EUR:
            pts.setdefault(k, {})[pd.Timestamp(d)] = float(v) / float(q)   # per unit, in euros: no guessing
            ccy[k] = "EUR"
            continue
        if q and v and abs(float(v)) > 0:
            r = abs(p * float(q) / float(v))      # ~1 (or an exchange rate): the price is per unit; ~100: in pence
            if r > 20:
                p /= 100.0
        pts.setdefault(k, {})[pd.Timestamp(d)] = p
        if c and k not in ccy:
            ccy[k] = c
    return {k: pd.Series(v, name=k).sort_index() for k, v in pts.items()}, ccy


def merge_points(series: Optional[pd.Series], ccy: Optional[str], points: pd.Series, points_ccy: Optional[str],
                 fx_on) -> tuple:
    """Market prices with the reported month-end prices put in on their days. A reported price in another
    currency is converted; one about 100 times the market price is in pence; one more than twice away from the
    market price, or with no market price within 10 days to check it against, is left out (a different line or
    unit, e.g. before a split, not a better price). Without any market data the reported prices are the series."""
    if series is None or series.dropna().empty:
        return points.sort_index(), points_ccy or ccy
    s = series.dropna().copy()
    s.index = pd.to_datetime(s.index)
    if not s.index.is_monotonic_increasing:
        s = s.sort_index()
    idx = s.index
    added: Dict[pd.Timestamp, float] = {}

    def last_near(d):
        """The latest price on or up to 10 days before d (market, or a report price put in already)."""
        i = idx.searchsorted(d, side="right") - 1
        best = (idx[i], float(s.iloc[i])) if i >= 0 and idx[i] >= d - pd.Timedelta(days=10) else None
        for ad, ap in added.items():
            if d - pd.Timedelta(days=10) <= ad <= d and (best is None or ad >= best[0]):
                best = (ad, ap)
        return best[1] if best else None

    for d, p in points.items():
        if points_ccy and ccy and points_ccy.upper() != ccy.upper():
            a, b = fx_on(points_ccy, d.date()), fx_on(ccy, d.date())
            if a != a or b != b or not b:
                continue
            p = p * a / b
        ref = last_near(d)
        if not ref:          # nothing to check it against (e.g. a split that changed the unit): keep the market's
            continue
        r = p / ref
        if (points_ccy or "").upper() == "EUR":
            pass                                  # a value per unit in euros (SQ, Saxo): never in pence or %
        elif 50 < r < 200:
            p, r = p / 100.0, r / 100.0
        elif 0.005 < r < 0.02:                   # value per 1 of nominal against a price quoted in %
            p, r = p * 100.0, r * 100.0
        if not 0.5 < r < 2.0:
            continue
        added[d] = p
    if added:
        s = pd.concat([s[~s.index.isin(list(added))], pd.Series(added, dtype=float)]).sort_index()
    return s, ccy
