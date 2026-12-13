"""Turn the statement-based valuation into the one-row-per-holding frame the dashboard tabs use
(market value, day / month changes split into price and FX, fundamentals, option Greeks) and the
illiquid holdings into the dashboard's illiquid frame. All money columns are in the reporting currency."""
from __future__ import annotations

import datetime as dt
import re
from typing import Dict, Optional

import numpy as np
import pandas as pd

from core import automap
from core.options import bs_price

CASH_EQUIV_WORDS = re.compile(r"ultra ?short|money market|liquidity fund|overnight|\bERN[SE]\b", re.I)
BOND_WORDS = re.compile(r"\b(BTP|gilt|treasury|bund|OAT|bond|notes?)\b|\d+(\.\d+)?\s*%", re.I)
YAHOO_CLASS = {"EQUITY": "Stock", "ETF": "ETF", "MUTUALFUND": "Fund", "CRYPTOCURRENCY": "Crypto"}
STATEMENT_CLASS = {"stk": "Stock", "stock": "Stock", "stocks": "Stock", "share": "Stock", "shares": "Stock",
                   "etf": "ETF", "etfs": "ETF", "fund": "Fund", "funds": "Fund", "mutual fund": "Fund",
                   "bond": "Bond", "bonds": "Bond", "crypto": "Crypto", "option": "Option", "options": "Option",
                   "loan": "Loan", "mortgage": "Loan"}


def _f(x) -> Optional[float]:
    try:
        v = float(x)
        return None if np.isnan(v) or np.isinf(v) else v
    except (TypeError, ValueError):
        return None


def classify(asset_class: str, description: str, ticker: Optional[str], info: dict, is_option: bool,
             is_gilt: bool) -> str:
    if is_option:
        return "Option"
    if is_gilt:
        return "Bond"
    text = f"{description or ''} {ticker or ''}"
    cls = YAHOO_CLASS.get((info or {}).get("quoteType")) or STATEMENT_CLASS.get(str(asset_class or "").strip().lower())
    if cls in ("ETF", "Fund") and CASH_EQUIV_WORDS.search(text):
        return "Cash equivalent"
    if cls:
        return cls
    return "Bond" if BOND_WORDS.search(text) else "Other"


def _greeks(S, K, T, r, q, vol, pc):
    """Delta, vega (per 1 vol point) and theta (per calendar day) by finite differences."""
    if not all(v is not None and v == v for v in (S, K, T, r, q, vol)) or S <= 0 or T <= 0:
        return None, None, None
    h = S * 1e-3
    delta = (bs_price(S + h, K, T, r, q, vol, pc) - bs_price(S - h, K, T, r, q, vol, pc)) / (2 * h)
    vega = (bs_price(S, K, T, r, q, vol + 0.01, pc) - bs_price(S, K, T, r, q, max(vol - 0.01, 1e-4), pc)) / 2
    theta = bs_price(S, K, max(T - 1 / 365, 1e-6), r, q, vol, pc) - bs_price(S, K, T, r, q, vol, pc)
    return delta, vega, theta


ALL_COLUMNS = ["ticker", "name", "asset_class", "quantity", "units", "price", "cost_basis", "unrealized_pl",
               "price_source", "stale", "price_as_of", "sector", "industry", "country", "market_cap", "pe", "fwd_pe",
               "peg", "pb", "ev_ebitda", "ps", "div_yield", "beta", "profit_margin", "roe", "rev_growth",
               "debt_to_equity", "expense_ratio", "high_52w", "target_mean", "target_low", "target_high", "rating",
               "rating_score", "n_analysts", "earnings_date", "eps_estimate", "limited_data", "day_change_pct",
               "mtd_pct_local", "strike"]


def build(vp: pd.DataFrame, vc: pd.DataFrame, md: Dict[str, dict], marks: Dict[str, dict],
          gilt_keys: set) -> pd.DataFrame:
    """vp: value_positions output; vc: value_cash output (cash rows only are used here)."""
    rows = []
    today = dt.date.today()
    for r in (vp.itertuples() if vp is not None and not vp.empty else []):
        t = r.ticker if isinstance(r.ticker, str) and r.ticker not in ("", "-") else ""
        d = md.get(t, {}) if t else {}
        info = d.get("info") or {}
        parts = automap.option_parts(r.instrument_key)
        cls = classify(r.asset_class, r.description, t, info, bool(parts), r.instrument_key in gilt_keys)
        mv = _f(r.value)
        fx = _f(r.fx_now)
        cost = _f(r.cost)
        units = _f(r.units)
        mult = 0.01 if (info.get("currency") in ("GBp", "GBX")) else 1.0
        row = dict(
            account=str(r.account), bank=r.bank, instrument_key=r.instrument_key, ticker=t or str(r.symbol or ""),
            name=r.description or r.symbol, asset_class=cls, quote_ccy=r.currency, quantity=r.quantity,
            units=units, price=_f(r.price), cost_basis=(cost / fx / units) if cost and fx and units else None,
            market_value=mv, cost_value=cost, fx_to_base=fx,
            unrealized_pl=(mv - cost) if mv is not None and cost is not None else None,
            day_change=_f(r.day_change), day_fx=_f(r.day_fx), value_prev=_f(r.value_prev),
            day_change_pct=_f(r.day_pct), mtd_change=_f(r.mtd_change), mtd_fx=_f(r.mtd_fx),
            value_m0=_f(r.value_m0), mtd_pct_local=_f(r.mtd_pct_local),
            price_source={"live": "Yahoo", "model": "Black-Scholes", "statement": "Statement"}.get(
                r.price_source, r.price_source),
            stale=bool(r.stale) or r.price_source == "statement", price_as_of=r.price_as_of,
            sector=info.get("sector") or {"ETF": "Fund / ETF", "Fund": "Fund / ETF", "Crypto": "Crypto",
                                          "Bond": "Government Bonds" if r.instrument_key in gilt_keys else "Bonds",
                                          "Option": "Derivatives", "Cash equivalent": "Cash equivalent"}.get(cls, "Other"),
            industry=info.get("industry"), country=info.get("country"),
            market_cap=_f(info.get("marketCap")), pe=_f(info.get("trailingPE")), fwd_pe=_f(info.get("forwardPE")),
            peg=_f(info.get("trailingPegRatio")), pb=_f(info.get("priceToBook")),
            ev_ebitda=_f(info.get("enterpriseToEbitda")), ps=_f(info.get("priceToSalesTrailing12Months")),
            div_yield=(_f(info.get("dividendYield")) or 0) / 100 if info.get("dividendYield") is not None else None,
            beta=_f(info.get("beta")) if info.get("quoteType") == "EQUITY" else _f(info.get("beta3Year")),
            profit_margin=_f(info.get("profitMargins")), roe=_f(info.get("returnOnEquity")),
            rev_growth=_f(info.get("revenueGrowth")), debt_to_equity=_f(info.get("debtToEquity")),
            expense_ratio=(_f(info.get("netExpenseRatio")) or 0) / 100 if info.get("netExpenseRatio") is not None else None,
            high_52w=(_f(info.get("fiftyTwoWeekHigh")) or 0) * mult or None,
            target_mean=(_f(info.get("targetMeanPrice")) or 0) * mult or None,
            target_low=(_f(info.get("targetLowPrice")) or 0) * mult or None,
            target_high=(_f(info.get("targetHighPrice")) or 0) * mult or None,
            rating=info.get("recommendationKey"), rating_score=_f(info.get("recommendationMean")),
            n_analysts=_f(info.get("numberOfAnalystOpinions")),
            earnings_date=d.get("earnings_date"), eps_estimate=d.get("eps_estimate"),
            limited_data=bool(info.get("_fallback")),
        )
        if parts:
            und, exp, strike, pc = parts
            i = (marks.get(r.instrument_key) or {}).get("inputs", {})
            S, vol = _f(i.get("spot")), _f(i.get("vol"))
            delta, vega, theta = _greeks(S, strike, _f(i.get("T_years")), _f(i.get("rate")) or 0.04,
                                         _f(i.get("div_yield")) or 0.0, vol, pc)
            row.update(underlying=und, expiry=exp, strike=strike, opt_type="Call" if pc == "C" else "Put",
                       contracts=r.quantity, days_to_expiry=(exp - today).days, spot=S, iv=vol, delta=delta,
                       moneyness=(S / strike - 1) if S and strike else None,
                       delta_exposure=(delta * S * units) if delta is not None and S and units else None,
                       theta_day=(theta * units) if theta is not None and units else None,
                       vega=(vega * units) if vega is not None and units else None)
        rows.append(row)
    for r in (vc.itertuples() if vc is not None and not vc.empty else []):
        if r.kind != "cash":
            continue
        rows.append(dict(account=str(r.account or r.bank), bank=r.bank, ticker="", name=r.label,
                         asset_class="Cash", sector="Cash", quote_ccy=r.currency, quantity=r.amount, price=1.0,
                         market_value=_f(r.value), cost_value=_f(r.value), fx_to_base=_f(r.fx_now),
                         day_change=_f(r.day_change), day_fx=_f(r.day_fx), value_prev=_f(r.value_prev),
                         day_change_pct=0.0, mtd_change=_f(r.mtd_change), mtd_fx=_f(r.mtd_fx),
                         value_m0=_f(r.value_m0), mtd_pct_local=0.0, price_source="Statement", stale=False))
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    for c in ALL_COLUMNS:                  # e.g. a view with only cash: every column the tabs read still exists
        if c not in df:
            df[c] = np.nan
    for c in ("market_value", "cost_value", "day_change", "day_fx", "value_prev", "mtd_change", "mtd_fx", "value_m0"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["day_price"] = df["day_change"] - df["day_fx"]
    vp_ = df["value_prev"].abs()
    df["day_pct"] = (df["day_change"] / vp_).where(vp_ > 0)
    df["day_fx_pct"] = (df["day_fx"] / vp_).where(vp_ > 0)
    v0 = df["value_m0"].abs()
    df["mtd_pct"] = (df["mtd_change"] / v0).where(v0 > 0)
    df["mtd_fx_pct"] = (df["mtd_fx"] / v0).where(v0 > 0)
    df["unrealized_pct"] = (df["unrealized_pl"] / df["cost_value"]).where(df["cost_value"].abs() > 0)
    df.loc[df["asset_class"] == "Cash", ["unrealized_pl", "unrealized_pct"]] = np.nan
    tot = df["market_value"].sum()
    df["weight"] = df["market_value"] / tot if tot else 0.0
    df["upside"] = df["target_mean"] / df["price"] - 1 if "target_mean" in df else np.nan
    df["from_52w_high"] = df["price"] / df["high_52w"] - 1 if "high_52w" in df else np.nan
    return df


ILLIQUID_CATEGORIES = ["Real estate", "Art & collectibles", "Private equity", "Venture", "Private loan", "Other"]
STALE_DAYS = 180


def _category(label: str, holder: str, scheme: str) -> str:
    text = f"{label} {holder}".lower()
    if scheme in ("EIS", "SEIS", "VCT"):
        return "Venture"
    if re.search(r"\bloans?\b", text):
        return "Private loan"
    if re.search(r"feeder|scsp|fund|capital|partners", text):
        return "Private equity"
    if re.search(r"property|real estate|flat|house|apartment", text):
        return "Real estate"
    if re.search(r"\bart\b|painting|collect", text):
        return "Art & collectibles"
    return "Other"


def illiquid(manual: pd.DataFrame, flows: pd.DataFrame, rates_to_base: Dict[str, float]) -> pd.DataFrame:
    """One row per active illiquid holding with value, paid-in and distributions (same-currency
    flows only), multiples and valuation age. rates_to_base: {ccy: base per 1 unit}."""
    if manual is None or manual.empty:
        return pd.DataFrame()
    m = manual[(manual["kind"] == "illiquid") & manual["active"].astype(bool)].copy()
    if m.empty:
        return pd.DataFrame()
    key = lambda s: " ".join(str(s).split()).upper()  # noqa: E731
    paid, dist = {}, {}
    if flows is not None and not flows.empty:
        for f in flows.itertuples():
            k, ccy = key(f.label), str(f.currency).upper()
            amt = float(f.amount or 0)
            if amt < 0:
                paid[(k, ccy)] = paid.get((k, ccy), 0.0) - amt
            else:
                dist[(k, ccy)] = dist.get((k, ccy), 0.0) + amt
    today = dt.date.today()
    rows = []
    for r in m.itertuples():
        k, ccy = key(r.label), str(r.currency).upper()
        holder = r.holder if isinstance(r.holder, str) else ""
        scheme = r.tax_scheme if isinstance(getattr(r, "tax_scheme", None), str) else ""
        fx = rates_to_base.get(ccy, np.nan)
        val = float(r.value or 0)
        p_in = paid.get((k, ccy)) or (float(r.cost_basis) if pd.notna(r.cost_basis) and r.cost_basis > 0 else None)
        d_out = dist.get((k, ccy), 0.0)
        vd = pd.Timestamp(r.valued_on).date() if pd.notna(r.valued_on) else None
        age = (today - vd).days if vd else None
        rows.append(dict(item_id=getattr(r, "id", None),
                         category=_category(r.label, holder, scheme), name=r.label, account=holder or "Other",
                         currency=ccy, tax_scheme=scheme, gross_local=val, net_local=val, fx_to_base=fx,
                         gross=val * fx, net=val * fx, debt_base=0.0, paid_in=p_in, distributions=d_out,
                         paid_in_base=(p_in or 0) * fx, distributions_base=d_out * fx,
                         tvpi=(val + d_out) / p_in if p_in else None, dpi=d_out / p_in if p_in else None,
                         valuation_date=vd, valuation_age_days=age, stale=age is None or age > STALE_DAYS,
                         notes=r.notes if isinstance(r.notes, str) else ""))
    out = pd.DataFrame(rows)
    tot = out["net"].sum()
    out["weight"] = out["net"] / tot if tot else 0.0
    return out
