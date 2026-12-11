"""Payments in/out: suggest pairs that look like transfers between your own accounts."""
from __future__ import annotations

from typing import Callable, List, Optional

import re

import pandas as pd

CATEGORIES = ["own transfer", "spot FX", "income", "spending", "illiquid investment", "commission", "tax", "gift", "other"]
SPOT_FX = "spot FX"
COMMISSION = "commission"       # set against capital gains on the Tax page, in the tax year paid
ILLIQUID = "illiquid investment"
# counterparties that are private-fund vehicles (capital calls / distributions): feeder funds and
# Luxembourg special limited partnerships (SCSp). Any other payment can be set to this category by hand.
ILLIQUID_NAMES = re.compile(r"\b(feeder|scsp)\b", re.I)
NO_NAME = "counterparty not given"


def _blank(v) -> bool:
    return v is None or (isinstance(v, float) and pd.isna(v)) or not str(v).strip()


_pwd = None


def _payments_with_defaults(engine):
    from core import db
    return with_defaults(db.payments(engine))


def payments_with_defaults(engine) -> pd.DataFrame:
    """with_defaults(db.payments(engine)), kept until something is written."""
    global _pwd
    if _pwd is None:
        from core import db
        _pwd = db._cached(_payments_with_defaults)
    return _pwd(engine)


def with_defaults(p: pd.DataFrame) -> pd.DataFrame:
    """Fill labels the statement already gives, without saving them:
    - card expenses: label = merchant, category = spending
    - payments where the bank names the counterparty (description 'Debit: <name>'):
      label = that name; private-fund vehicles (feeder / SCSp) -> illiquid investment
    Your own saved labels always win. Adds 'auto' (True where a default was used)."""
    if p.empty:
        out = p.copy()
        out["auto"] = pd.Series(dtype=bool)
        return out
    out = p.copy()
    auto = []
    labels, cats = list(out["label"]), list(out["category"])
    for i, r in enumerate(out.itertuples()):
        desc = str(r.description or "")
        lab, cat, used = labels[i], cats[i], False
        name = None
        if r.tx_type == "expense":
            name = desc.split(": ", 1)[1] if desc.startswith("Card: ") else desc
            if _blank(cat):
                cat, used = "spending", True
        elif ": " in desc and NO_NAME not in desc and getattr(r, "bank", None) in ("SQ", "Generali"):
            name = desc.split(": ", 1)[1].split(" — ")[0].strip()
            if desc.startswith("Tax payment (F24)") and _blank(cat):
                cat, used = "tax", True
            if desc.startswith("Returned transfer"):
                name = None              # paired with the transfer it reverses, below
        if getattr(r, "bank", None) == "SQ" and re.match(r"^(Reversal \()?Paying Services", desc):
            # Swissquote's 'Paying Services' is its flat-fee trading package: a dealing cost (commission)
            if _blank(lab):
                lab, used = "Swissquote flat-fee trading", True
            if _blank(cat):
                cat, used = COMMISSION, True
            name = None
        if name and ILLIQUID_NAMES.search(name) and _blank(cat):
            cat, used = ILLIQUID, True
        if name and _blank(lab):
            lab, used = name, True
        labels[i], cats[i] = lab, cat
        auto.append(used)
    out["label"], out["category"], out["auto"] = labels, cats, auto
    # a returned (bounced) transfer and the transfer it reverses: same account and amount, within 15 days
    ret = [i for i, d in enumerate(out["description"].astype(str)) if d.startswith("Returned transfer")]
    used_ix = set()
    for i in ret:
        r = out.iloc[i]
        if not _blank(r["label"]) and not r["auto"]:
            continue
        best = None
        for j in range(len(out)):
            o = out.iloc[j]
            if j in used_ix or j == i or o["account_id"] != r["account_id"] or o["amount"] >= 0:
                continue
            gap = (pd.Timestamp(r["trade_date"]) - pd.Timestamp(o["trade_date"])).days
            if 0 <= gap <= 15 and abs(abs(o["amount"]) - r["amount"]) < 0.01 and (_blank(o["label"]) or o["auto"]):
                if best is None or gap < best[0]:
                    best = (gap, j)
        lab = "Returned transfer (bounced back)"
        for k in ([best[1]] if best else []) + [i]:
            out.iat[k, out.columns.get_loc("label")] = lab
            out.iat[k, out.columns.get_loc("category")] = "other"
            out.iat[k, out.columns.get_loc("auto")] = True
        if best:
            used_ix.add(best[1])
    return out


def mark_spot_fx(p: pd.DataFrame, to_gbp: Optional[Callable] = None, tolerance: float = 0.02) -> pd.DataFrame:
    """Currency conversions booked as a withdrawal in one currency and a deposit in another,
    in the same account on the same day (how Saxo shows them), with amounts worth the same
    in GBP within `tolerance` (2%). Both sides get the label 'Spot FX <from> → <to>' and the
    category 'spot FX' unless you've labelled them yourself. Not saved; your labels win."""
    if p.empty or to_gbp is None:
        return p
    out = p.copy()
    if "auto" not in out:
        out["auto"] = False
    free = out[(out["tx_type"].isin(["deposit", "withdrawal"])) & out["label"].map(_blank) & out["category"].map(_blank)]
    for (_, _), g in free.groupby(["account_id", "trade_date"]):
        outs, ins = g[g["amount"] < 0], g[g["amount"] > 0]
        if outs.empty or ins.empty:
            continue
        cands = []
        for o in outs.itertuples():
            for i in ins.itertuples():
                if o.currency == i.currency:
                    continue
                d = pd.Timestamp(o.trade_date).date()
                a, b = to_gbp(-o.amount, o.currency, d), to_gbp(i.amount, i.currency, d)
                if a and b and abs(a - b) / max(a, 1e-9) <= tolerance:
                    cands.append((abs(a - b) / a, o.Index, i.Index, o.currency, i.currency))
        used = set()
        for _, oi, ii, oc, ic in sorted(cands):
            if oi in used or ii in used:
                continue
            used |= {oi, ii}
            for ix in (oi, ii):
                out.at[ix, "label"] = f"Spot FX {oc} → {ic}"
                out.at[ix, "category"] = SPOT_FX
                out.at[ix, "auto"] = True
    return out


def fund_key(label) -> str:
    """Funds are matched by name, ignoring case and spacing."""
    return " ".join(str(label).split()).upper()


def illiquid_holdings(p: pd.DataFrame, currency_of: Optional[dict] = None,
                      convert: Optional[Callable] = None) -> list:
    """One illiquid holding per fund (by name) from payments categorised as illiquid
    investments: cost = paid in minus distributions received, in the fund's currency.

    currency_of: {fund_key: currency} — the currency you've given the fund (on Other
    holdings); otherwise the currency most of its payments were in.
    convert(amount, from_ccy, to_ccy, date): converts payments made in another currency
    at that day's rate; without it they can't be converted and are left out (counted)."""
    if p.empty:
        return []
    x = p[p["category"] == ILLIQUID]
    if x.empty:
        return []
    x = x.assign(key=x["label"].map(fund_key))
    out = []
    for k, g in x.groupby("key"):
        g = g.sort_values("trade_date")
        counts = g.groupby("currency")["amount"].agg(["count", lambda a: a.abs().sum()])
        counts.columns = ["n", "size"]
        main = counts.sort_values(["n", "size"], ascending=False).index[0]
        ccy = (currency_of or {}).get(k) or main
        cost, converted, missing = 0.0, 0, 0
        for r in g.itertuples():
            if r.currency == ccy:
                cost -= r.amount
                continue
            v = convert(r.amount, r.currency, ccy, pd.Timestamp(r.trade_date).date()) if convert else None
            if v is None:
                missing += 1
            else:
                cost -= v
                converted += 1
        holder = next((h for h in g["holder"] if isinstance(h, str) and h.strip()), None) if "holder" in g else None
        exited = bool((g["flow_kind"] == "exit").any()) if "flow_kind" in g else False
        schemes = [s for s in g["tax_scheme"] if isinstance(s, str) and s.strip()] if "tax_scheme" in g else []
        scheme = max(set(schemes), key=schemes.count) if schemes else None
        out.append({"key": k, "label": " ".join(str(g["label"].iloc[0]).split()), "currency": ccy, "cost": cost,
                    "holder": holder, "exited": exited, "tax_scheme": scheme,
                    "last_date": pd.Timestamp(g["trade_date"].iloc[-1]).date(), "payments": len(g),
                    "converted": converted, "not_converted": missing,
                    "payment_currencies": ", ".join(sorted(g["currency"].unique()))})
    return out


FLOW_KINDS = ["paid in", "received", "exit"]
TAX_SCHEMES = ["", "EIS", "SEIS", "VCT", "exempt"]     # blank = taxable


def flows_as_payments(f: pd.DataFrame) -> pd.DataFrame:
    """Manual entries for illiquid holdings, in the shape of illiquid-investment payments:
    paid in = money out (negative), received / exit = money back (positive)."""
    if f is None or f.empty:
        return pd.DataFrame()
    sign = f["kind"].map(lambda k: -1.0 if str(k).lower() == "paid in" else 1.0)
    return pd.DataFrame({"trade_date": pd.to_datetime(f["flow_date"]).dt.date, "currency": f["currency"].str.upper(),
                         "amount": sign * pd.to_numeric(f["amount"], errors="coerce").abs(), "label": f["holding"],
                         "category": ILLIQUID, "tx_type": "manual", "description": f.get("notes"),
                         "holder": f.get("holder"), "flow_kind": f["kind"].str.lower(), "auto": False,
                         "tax_scheme": f.get("tax_scheme")})


def illiquid_payments(engine):
    """(payments categorised as illiquid investments incl. manual entries, {fund_key: currency}, convert)
    convert(amount, from_ccy, to_ccy, date) uses that day's rate (None if no rate)."""
    from core import db, prices
    from core.tax import gbp_rate
    p = payments_with_defaults(engine)
    flows = flows_as_payments(db.read_table(engine, db.manual_flows))
    if not flows.empty:
        p = pd.concat([p, flows], ignore_index=True) if not p.empty else flows
    x = p[p["category"] == ILLIQUID] if not p.empty else p
    if x.empty:
        return x, {}, (lambda *a: None)
    m = db.read_table(engine, db.manual_items)
    currency_of = {}
    if not m.empty:
        m = m[m["kind"] == "illiquid"]
        for k, g in m.groupby(m["label"].map(fund_key)):
            if g["currency"].nunique() == 1:      # one row per fund: its currency is the fund's
                currency_of[k] = g["currency"].iloc[0]
    ccys = set(x["currency"]) | set(currency_of.values())
    rates = {}
    if len(ccys) > 1:
        start = (pd.to_datetime(x["trade_date"]).min() - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
        rates = prices.gbp_rates(tuple(sorted(ccys - {"GBP"})), start)

    def convert(amount, frm, to, on):
        if frm == to:
            return amount
        a, b = gbp_rate(frm, on, rates), gbp_rate(to, on, rates)
        return amount * a / b if a and b else None

    return x, currency_of, convert


_synced = {"version": None, "items": []}


def sync_private_funds(engine, force: bool = False) -> list:
    """Bring the illiquid holdings on Other holdings in line with the payments.
    Payments in another currency than the fund's are converted at that day's rate.
    Funds with a mark on the Private funds page are then valued from it.
    Skipped when nothing has been written since the last run (see db.data_version)."""
    from core import db
    if not force and _synced["version"] is not None and _synced["version"] == db.data_version():
        return _synced["items"]
    items = _sync_private_funds(engine)
    _synced.update(version=db.data_version(), items=items)
    return items


def _sync_private_funds(engine) -> list:
    from core import db
    x, currency_of, convert = illiquid_payments(engine)
    if x.empty:
        return []
    items = illiquid_holdings(x, currency_of, convert)
    db.sync_illiquid(engine, items)
    from core import funds, marks
    funds.apply_marks(engine, x, items, convert)
    marks.apply(engine)
    return items


def suggest_pairs(p: pd.DataFrame, days: int = 5, tolerance: float = 0.01, fx_tolerance: float = 0.02,
                  to_gbp: Optional[Callable] = None) -> List[dict]:
    """A withdrawal in one account and a deposit in another within `days`.

    Same currency: amounts within `tolerance` (1%).
    Different currencies (money converted on the way): both sides converted to GBP at the
    rate on their own date with `to_gbp(amount, ccy, date)`; within `fx_tolerance` (2%, to
    allow for the bank's FX margin).
    Each payment is used at most once; the closest match (amount, then date) wins. Only
    payments without a label are considered."""
    if p.empty:
        return []
    blank = p["label"].isna() | (p["label"].astype(str).str.strip() == "")
    if "auto" in p:      # a name the statement gave (not yet confirmed by you) can still be an own transfer
        blank = blank | (p["auto"].astype(bool) & (p["category"].isna() | (p["category"].astype(str) == "")))
    free = p[blank & (p["tx_type"] != "expense" if "tx_type" in p else True)]
    outs = free[free["amount"] < 0]
    ins = free[free["amount"] > 0]
    cands = []
    for o in outs.itertuples():
        for i in ins.itertuples():
            if i.account_id == o.account_id:
                continue
            gap = abs((pd.Timestamp(i.trade_date) - pd.Timestamp(o.trade_date)).days)
            if gap > days:
                continue
            if i.currency == o.currency:
                diff = abs(abs(o.amount) - i.amount) / max(abs(o.amount), 1e-9)
                if diff <= tolerance:
                    cands.append((diff, gap, o, i, None))
            elif to_gbp is not None:
                a = to_gbp(abs(o.amount), o.currency, pd.Timestamp(o.trade_date).date())
                b = to_gbp(i.amount, i.currency, pd.Timestamp(i.trade_date).date())
                if a and b:
                    diff = abs(a - b) / max(a, 1e-9)
                    if diff <= fx_tolerance:
                        cands.append((diff, gap, o, i, f"{o.currency} → {i.currency}"))
    used, out = set(), []
    for diff, gap, o, i, conv in sorted(cands, key=lambda c: (c[0], c[1])):
        if o.id in used or i.id in used:
            continue
        used |= {o.id, i.id}
        out.append({"out_id": o.id, "in_id": i.id, "currency": o.currency, "amount": i.amount,
                    "out_amount": o.amount, "out_currency": o.currency, "in_currency": i.currency,
                    "conversion": conv, "out_date": o.trade_date, "in_date": i.trade_date,
                    "out_account": getattr(o, "account_name", None) or f"{o.bank} {o.account_ref}",
                    "in_account": getattr(i, "account_name", None) or f"{i.bank} {i.account_ref}",
                    "out_account_id": o.account_id, "in_account_id": i.account_id,
                    "out_fp": o.fingerprint, "in_fp": i.fingerprint, "amount_diff": diff, "days_apart": gap})
    return out


# ------------------------------------------------------------- labels from a file
LABEL_COLUMNS = {"date", "currency", "amount", "label"}


def is_labels_file(raw: bytes) -> bool:
    first = raw[:600].decode("utf-8-sig", errors="replace").splitlines()[:1]
    cols = {c.strip().lower() for c in (first[0].split(",") if first else [])}
    return LABEL_COLUMNS <= cols and "holding" not in cols


def read_labels(raw: bytes) -> pd.DataFrame:
    """A CSV with date, currency, amount (signed: money out negative), label and optionally
    account and category."""
    import io
    u = pd.read_csv(io.BytesIO(raw))
    u.columns = [c.strip().lower() for c in u.columns]
    out = pd.DataFrame({"date": pd.to_datetime(u["date"]).dt.date,
                        "account": u["account"] if "account" in u else None,
                        "currency": u["currency"].astype(str).str.upper().str.strip(),
                        "amount": pd.to_numeric(u["amount"], errors="coerce"),
                        "label": u["label"].astype(str).str.strip(),
                        "category": u["category"] if "category" in u else None})
    out["category"] = out["category"].where(out["category"].isin(CATEGORIES), None)
    return out[out["amount"].notna() & (out["label"] != "") & (out["label"].str.lower() != "nan")]


def match_labels(p: pd.DataFrame, lab: pd.DataFrame, days: int = 2, replace: bool = False) -> pd.DataFrame:
    """Pair each row of a labels file with one payment: same currency, same amount to the
    cent, dates within `days`; if the file names an account that exists, only that account.
    Payments that carry a label you saved yourself are never touched (a name the statement
    gave, 'auto', can be replaced). Each payment is used once; the closest date wins.
    Returns one row per file row: payment ids/fingerprints (None if no match), the current
    and new label/category, and 'status' (new, same, no match, kept yours)."""
    p = p[p["tx_type"] != "expense"] if "tx_type" in p else p
    names = {str(n).strip().lower() for n in p.get("account_name", pd.Series(dtype=str)).dropna()}
    used, rows = set(), []
    pdates = pd.to_datetime(p["trade_date"])
    for r in lab.itertuples():
        acc = str(r.account).strip().lower() if isinstance(r.account, str) and r.account.strip() else None
        c = p[(p["currency"] == r.currency) & ((p["amount"] - r.amount).abs() < 0.005)
              & ((pdates - pd.Timestamp(r.date)).abs() <= pd.Timedelta(days=days)) & ~p["id"].isin(used)]
        if acc in names:
            c = c[c["account_name"].astype(str).str.strip().str.lower() == acc]
        base = {"date": r.date, "account": r.account if acc else None, "currency": r.currency, "amount": r.amount,
                "new label": r.label, "new category": r.category if isinstance(r.category, str) else None}
        if c.empty:
            rows.append({**base, "status": "no match", "id": None, "account_id": None, "fingerprint": None,
                         "payment account": None, "label": None, "category": None})
            continue
        gap = (pd.to_datetime(c["trade_date"]) - pd.Timestamp(r.date)).abs()
        m = c.loc[gap.idxmin()]
        used.add(m["id"])
        cur_l = None if _blank(m["label"]) else str(m["label"])
        cur_c = None if _blank(m["category"]) else str(m["category"])
        mine = cur_l is not None and not bool(m.get("auto", False)) and not replace
        if mine:
            status = "kept yours"
        elif cur_l == base["new label"] and cur_c == base["new category"]:
            status = "same"
        else:
            status = "new"
        rows.append({**base, "status": status, "id": m["id"], "account_id": m["account_id"],
                     "fingerprint": m["fingerprint"], "payment account": m.get("account_name"),
                     "label": cur_l, "category": cur_c})
    return pd.DataFrame(rows)
