"""Portfolio: the same tabs as the snapshot dashboard (Net worth, Movers, Liquid holdings, Positions,
Valuation, Earnings & Analysts, Options, Illiquid holdings, Holdings), built from imported statements."""
from __future__ import annotations

import datetime as dt

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from core import automap, dashframe, db, market, prices
from core.portfolio import fx_points, value_cash, value_positions
from core.state import engine, reporting_currency
from core.ui import table

import time as _time  # noqa: E402

_DEBUG = st.query_params.get("debug") == "1"      # ?debug=1: how long each part took (shown at the bottom)
_T0, _V0, _S0 = _time.perf_counter(), db.data_version(), db.cache_stats()
_laps: list = []


def _lap(name: str) -> None:
    _laps.append((name, _time.perf_counter()))


rep = reporting_currency()
base = rep
SYMBOLS = {"EUR": "€", "USD": "$", "GBP": "£"}
sym = SYMBOLS.get(base, base + " ")

eng = engine()
# the market commentary (news + market snapshot) takes seconds to fetch: start it now, show it at the end
from core.bg import Background  # noqa: E402
from core.commentary import hour_key, wire_summaries, written_commentary  # noqa: E402
_hk = hour_key()
_commentary = Background(lambda: (market.fetch_market_snapshot(), wire_summaries(_hk), written_commentary(_hk)))
# holdings that later moved to another of your accounts (e.g. out of a closed account) aren't counted twice
from core.transfers import positions_net_of_moves  # noqa: E402
pos = positions_net_of_moves(eng)
_lap("positions")
cash = db.current_cash(eng)
# payments to illiquid funds (private-equity feeders) are kept as illiquid holdings
from core.payments import sync_private_funds  # noqa: E402
sync_private_funds(eng)
_lap("fund sync")
manual = db.read_table(eng, db.manual_items)
tmap = db.read_table(eng, db.ticker_map)
ovr = db.read_table(eng, db.overrides)

if pos.empty and cash.empty and manual.empty:
    st.info("No data yet. Import a statement or add manual items to get started.")
    st.stop()

held = set(pos["instrument_key"]) if not pos.empty else set()
tick_of = {k: t for k, t in zip(tmap.get("instrument_key", []), tmap.get("yahoo_ticker", []))
           if isinstance(t, str) and t}
# options are priced by the option pricer (Yahoo mid, else Black-Scholes), not by daily closes
# the statement's own price for each contract anchors the model's vol between statements
stmt_px = {}
if not pos.empty:
    for r in pos.itertuples():
        units = (r.quantity or 0) * (r.multiplier if pd.notna(r.multiplier) and r.multiplier else 1.0)
        if automap.option_parts(r.instrument_key) and units and pd.notna(r.market_value):
            stmt_px[r.instrument_key] = (abs(r.market_value / units), str(pd.Timestamp(r.as_of).date()))
opt_specs = []
for k in sorted(held):
    parts = automap.option_parts(k)
    if parts:
        und, exp, strike, pc = parts
        c = tick_of.get(k) if prices.is_option_symbol(tick_of.get(k)) else None
        spx, d = stmt_px.get(k, (None, None))
        opt_specs.append((k, und, exp.isoformat(), strike, pc, c, spx, d))
_marks = Background(prices.option_marks, tuple(opt_specs)) if opt_specs else None
# UK gilts (not on Yahoo): HL's public gilt prices, matched by coupon and maturity, unless you mapped a ticker
from core import gilts  # noqa: E402
gilt_held = {}
if not pos.empty:
    for r in pos.drop_duplicates("instrument_key").itertuples():
        gid = gilts.gilt_id(f"{r.instrument_key} {r.symbol}")
        if gid and not tick_of.get(r.instrument_key):
            gilt_held[r.instrument_key] = gid
mapped = tuple(sorted({t for k, t in tick_of.items() if k in held and t != automap.NO_PRICE
                       and not prices.is_option_symbol(t) and not automap.option_parts(k)}))
_qccy = Background(prices.quote_currencies, mapped) if mapped else None
gp = prices.gilt_prices() if gilt_held else {}      # meanwhile option prices and currencies are fetched
marks = _marks.result() if _marks else {}
if gilt_held:
    for k, gid in gilt_held.items():
        g = gp.get(gid)
        if g:
            marks[k] = {"price": g["price"] / 100.0, "prev": None, "basis": "HL gilt price (clean, 15-min delayed)",
                        "as_of": pd.Timestamp.today().date(), "source": "HL gilt price", "inputs": {}}
qccy = _qccy.result() if _qccy else {}
# our own marks: options and gilts have no market history, so each day's mark is kept (one per day)
# and the history uses them (core/own_marks.py)
from core import own_marks  # noqa: E402
_today_marks = {k: float(m["price"]) for k, m in marks.items()
                if m and m.get("price") is not None and pd.notna(m["price"])}
try:
    own_marks.record(eng, _today_marks, dt.date.today())
except Exception as e:  # noqa: BLE001 - saving a mark must never stop the page
    print(f"own marks not saved: {e!r}")
try:
    _own_marks = own_marks.series(eng)
except Exception:  # noqa: BLE001
    _own_marks = {}
try:    # the banks' month-end prices (Long-term history → month-end reports): the history uses them
    from core import snapshots as _snapshots
    _snap_px, _snap_ccy = _snapshots.price_points(eng)
except Exception:  # noqa: BLE001
    _snap_px, _snap_ccy = {}, {}
ccys = set(pos.get("currency", [])) | set(cash.get("currency", [])) | set(manual.get("currency", []))
ccys |= set(ovr["currency"].dropna()) if not ovr.empty and "currency" in ovr else set()
ccys |= {("GBP" if c == "GBp" else c) for c in qccy.values() if c}
# history back to the oldest statement date (value-only holdings are repriced from it), at least ~3 months
oldest = pd.to_datetime(pos["as_of"]).min() if not pos.empty else pd.Timestamp.today()
# …and at least back 36 months, for the returns and the monthly history (stored once final: see price_store)
from core.period_return import month_ends, period_starts  # noqa: E402
HISTORY_MONTHS = 36
_starts = period_starts(dt.date.today())
_ends = month_ends(dt.date.today(), HISTORY_MONTHS)
_tx_all = own_marks.fill_takeover_units(db.all_transactions(eng), _own_marks)   # takeovers without a share count
_since = pd.Timestamp(min(list(_starts.values()) + [_ends[0]]))
_tx_win = _tx_all[pd.to_datetime(_tx_all["trade_date"]) > _since] if not _tx_all.empty else _tx_all
# holdings sold in the period need their prices too
_sold = tuple(sorted({t for k in (set(_tx_win["instrument_key"].dropna()) if not _tx_win.empty else set()) - held
                      if (t := tick_of.get(k)) and t != automap.NO_PRICE and not prices.is_option_symbol(t)
                      and not automap.option_parts(k)} - set(mapped)))
ccys |= set(_tx_win["currency"].dropna()) if not _tx_win.empty else set()
start = min(oldest - pd.Timedelta(days=7), _since - pd.Timedelta(days=10))
closes = prices.closes_stored(eng, mapped + _sold + prices.needed_fx(ccys, rep), start.strftime("%Y-%m-%d"),
                               db_key=eng.url.render_as_string(hide_password=True))
_lap("prices")

vp = value_positions(pos, tmap, ovr, rep, closes, qccy, option_marks=marks)
vp_all = vp                                   # before the entity filter: IRR follows shares across all accounts
vc = value_cash(cash, manual, rep, closes)

# ---------- whose holdings: you, a company you own, or both consolidated ----------
PERSONAL, CONSOLIDATED = "Personal", "Consolidated"
_owners = db.owner_map(eng)
_own = lambda a: _owners.get(str(a).strip() if isinstance(a, str) else "", PERSONAL)  # noqa: E731
_entities = sorted(set(_owners.values()))
view = CONSOLIDATED
if _entities:
    with st.sidebar:
        view = st.selectbox("View", [CONSOLIDATED, PERSONAL] + _entities, key="entity_view",
                            help="Consolidated adds everything up and leaves out balances between you and your "
                                 "company (they cancel out).")
ENTITY_VIEW = view                            # `view` is reused for tables further down
_ic = manual["intercompany"].eq(True) if "intercompany" in manual else pd.Series(False, index=manual.index)
if view == CONSOLIDATED:
    manual = manual[~_ic]
    vc = vc[~vc["intercompany"].eq(True)] if "intercompany" in vc else vc
else:
    manual = manual[manual["holder"].map(_own) == view] if not manual.empty else manual
    vp = vp[vp["account"].map(_own) == view] if not vp.empty else vp
    vc = vc[vc["account"].map(_own) == view] if not vc.empty else vc

# ---------- the dashboard frame: statement valuation + Yahoo fundamentals ----------
fund_syms = tuple(sorted({t for t in mapped if not prices.is_option_symbol(t) and not t.endswith("=X")}))
with st.spinner("Loading company data…"):
    md, md_meta = market.fundamentals_cached(eng, fund_syms, force=st.session_state.pop("refresh_fund", False)) \
        if fund_syms else ({}, {"oldest": None, "with_data": 0, "total": 0, "refused": False, "still_due": 0})
df_all = dashframe.build(vp, vc, md, marks, set(gilt_held))
_lap("holdings")

# illiquid holdings: values from Other holdings, paid in / distributions from payments and manual entries
from core.payments import ILLIQUID, flows_as_payments, payments_with_defaults  # noqa: E402
_pay = payments_with_defaults(eng)
# the returns read each payment's category ('income' is gain, not money put in)
if not _tx_all.empty and not _pay.empty and "id" in _tx_all:
    _tx_all = _tx_all.merge(_pay[["id", "category"]].drop_duplicates("id"), on="id", how="left")
_ill = _pay[_pay["category"] == ILLIQUID][["label", "currency", "amount"]] if not _pay.empty else pd.DataFrame()
_fl = flows_as_payments(db.read_table(eng, db.manual_flows))
_flows = pd.concat([x for x in (_ill, _fl[["label", "currency", "amount"]] if not _fl.empty else None)
                    if x is not None and not x.empty], ignore_index=True) if (not _ill.empty or not _fl.empty) else None
_rates = {c: fx_points(c, rep, closes)[0] for c in set(manual.get("currency", []))}
il_all = dashframe.illiquid(manual, _flows, _rates)

# illiquid holdings over time: their valuation history and dated payments in / money back
_ill_hist, _ill_flows = {}, {}
if not il_all.empty:
    _vh = db.read_table(eng, db.valuation_history)
    for r in _vh.sort_values("valued_on").itertuples() if not _vh.empty else []:
        _ill_hist.setdefault(int(r.item_id), []).append((pd.Timestamp(r.valued_on).date(), float(r.value)))
    _norm = lambda x: " ".join(str(x).split()).upper()  # noqa: E731
    _item_of = {(_norm(n), str(c).upper()): i for n, c, i in zip(il_all["name"], il_all["currency"], il_all["item_id"])}
    _dated = [x for x in ((_pay[_pay["category"] == ILLIQUID] if not _pay.empty else None),
                          (_fl if not _fl.empty else None)) if x is not None and not x.empty]
    for f in pd.concat(_dated, ignore_index=True).itertuples() if _dated else []:
        i = _item_of.get((_norm(f.label), str(f.currency).upper()))
        if i is not None and pd.notna(f.trade_date) and pd.notna(f.amount):
            _ill_flows.setdefault(i, []).append((pd.Timestamp(f.trade_date).date(), float(f.amount)))

with st.sidebar:
    accounts = sorted(df_all["account"].dropna().unique()) if not df_all.empty else []
    sel_accounts = st.multiselect("Accounts", accounts, default=accounts)
df = df_all[df_all["account"].isin(sel_accounts)].copy() if not df_all.empty else df_all
if not df.empty:
    _t = df["market_value"].sum()
    df["weight"] = df["market_value"] / _t if _t else 0.0

# ---------- amounts hidden until you choose to show them ----------
if "show_amounts" not in st.session_state:
    st.session_state.show_amounts = False
SHOW = st.session_state.show_amounts
MASK = "∗∗∗"   # not plain asterisks: Streamlit would read those as markdown


def money(x, decimals=None):
    """Amounts in thousands with ' as separator, e.g. €1'250k."""
    if x is None or pd.isna(x):
        return "—"
    if not SHOW:
        return MASK
    k = abs(x) / 1000
    if decimals is None:
        decimals = 0 if k >= 10 else 1
    return f"{'-' if x < 0 else ''}{sym}{k:,.{decimals}f}k".replace(",", "'")


def pct(x, decimals=1):
    return "—" if x is None or pd.isna(x) else f"{x * 100:+.{decimals}f}%"


def num(x, decimals=1):
    return "—" if x is None or pd.isna(x) else f"{x:,.{decimals}f}"


def mask_cols(view, cols):
    if SHOW:
        return view
    view = view.copy()
    for c in cols:
        view[c] = view[c].map(lambda v: "—" if pd.isna(v) else MASK)
    return view


DRIVER_GROUPS = [
    ("US equities", ["S&P 500", "Nasdaq"], 1.0, "Wall Street stocks"),
    ("European equities", ["Euro Stoxx 50", "DAX", "FTSE 100"], 1.0, "European stocks markets"),
    ("Japanese equities", ["Nikkei 225"], 1.3, "Nikkei Japan stocks"),
    ("Volatility", ["VIX"], 6.0, "stock market volatility VIX"),
    ("US Treasury yields", ["US 10Y yield"], None, "Treasury yields"),
    ("Euro vs dollar", ["EUR/USD"], 0.5, "euro dollar exchange rate"),
    ("Sterling", ["GBP/EUR"], 0.4, "pound sterling"),
    ("Gold", ["Gold"], 1.2, "gold price"),
    ("Oil", ["Brent", "WTI crude"], 2.0, "oil prices"),
    ("Bitcoin", ["Bitcoin"], 3.0, "bitcoin price"),
]


def _md_escape(x: str) -> str:
    for ch in "\\*_[]$`":
        x = x.replace(ch, "\\" + ch)
    return x


def market_drivers(mk, n=3):
    """The n most unusual market moves (vs. typical daily range), each with the latest headline."""
    scored = []
    for label, names, typical, query in DRIVER_GROUPS:
        ds = [(nm, mk[nm]) for nm in names if nm in mk]
        if not ds:
            continue
        if typical is None:
            d = ds[0][1]
            bp = (d["last"] - d["prev"]) * 100
            bpm = (d["last"] - d["m0"]) * 100 if d.get("m0") else 0
            score = abs(bp) / 6 + 0.3 * abs(bpm) / 27
            desc = f"US 10-year at {d['last']:.2f}%, {bp:+.0f} bp today, {bpm:+.0f} bp this month"
        else:
            day = sorted(x["day"] for _, x in ds)[len(ds) // 2]
            mtds = [x["mtd"] for _, x in ds if x.get("mtd") is not None]
            mtd = sorted(mtds)[len(mtds) // 2] if mtds else 0
            score = abs(day * 100) / typical + 0.3 * abs(mtd * 100) / (typical * 4.5)
            desc = "; ".join(f"{nm} {x['day'] * 100:+.1f}% today"
                             + (f", {x['mtd'] * 100:+.1f}% MTD" if x.get("mtd") is not None else "") for nm, x in ds)
        scored.append((score, label, desc, query))
    bullets = []
    top = sorted(scored, reverse=True)[:n]
    from core.bg import pmap
    heads = pmap(market.fetch_headlines, [q for *_, q in top])
    for (score, label, desc, query), h in zip(top, heads):
        b = f"- **{label}** — {_md_escape(desc)}."
        if h:
            b += f" *[{_md_escape(h[0]['title'])}]({h[0]['link']})* ({_md_escape(h[0]['source'])})"
        bullets.append(b)
    return bullets


def portfolio_commentary(df, day_pct, mtd_pct):
    """Plain-language summary of how the liquid holdings moved today and this month."""
    sec = df[~df["asset_class"].isin(["Cash", "Cash equivalent"])].copy()
    tot = df["market_value"].sum()
    p = [f"**Your liquid holdings are {pct(day_pct)} today and {pct(mtd_pct)} month to date** in {base}."]
    vb, m0b = df["value_prev"].sum(), df["value_m0"].sum()
    if vb and m0b:
        p.append(f"Currency moves account for {pct(df['day_fx'].sum() / vb)} of today's change and "
                 f"{pct(df['mtd_fx'].sum() / m0b)} of this month's.")
    if tot and not sec.empty:
        sec["lab"] = sec["ticker"].where(sec["ticker"] != "", sec["name"])
        sec["contrib_day"] = sec["day_change"] / tot
        moved = sec[sec["contrib_day"].abs() > 0].dropna(subset=["day_change_pct"])
        if not moved.empty:
            up = moved.nlargest(3, "contrib_day")
            up = up[up["contrib_day"] > 0]
            dn = moved.nsmallest(3, "contrib_day")
            dn = dn[dn["contrib_day"] < 0]
            if not up.empty:
                p.append("Today's biggest contributors: " + ", ".join(
                    f"{r.lab} ({r.day_change_pct * 100:+.1f}%)" for r in up.itertuples()) + ".")
            if not dn.empty:
                p.append("Biggest drags: " + ", ".join(
                    f"{r.lab} ({r.day_change_pct * 100:+.1f}%)" for r in dn.itertuples()) + ".")
        m = sec.dropna(subset=["mtd_change", "mtd_pct"])
        if not m.empty and m0b:
            m = m.assign(c=m["mtd_change"] / m0b)
            w, b = m.nsmallest(2, "c"), m.nlargest(2, "c")
            p.append("This month, the largest detractors are " + " and ".join(
                f"{r.lab} ({r.mtd_pct * 100:+.1f}%)" for r in w.itertuples()) + ", while " + " and ".join(
                f"{r.lab} ({r.mtd_pct * 100:+.1f}%)" for r in b.itertuples()) + " helped most.")
        nonbase = df.loc[df["quote_ccy"] != base, "market_value"].sum() / tot
        p.append(f"{nonbase * 100:.0f}% of the portfolio is held in currencies other than {base}, so FX moves matter.")
        e = sec.dropna(subset=["earnings_date"]).copy() if "earnings_date" in sec else pd.DataFrame()
        if not e.empty:
            e["earnings_date"] = pd.to_datetime(e["earnings_date"]).dt.date
            e = e[e["earnings_date"] <= dt.date.today() + dt.timedelta(days=7)].sort_values("earnings_date")
            if not e.empty:
                p.append("Reporting in the next 7 days: " + ", ".join(
                    f"{r.lab} ({r.earnings_date:%a %d %b})" for r in e.itertuples()) + ".")
    return [" ".join(p)]


t1, t2 = st.columns([5, 1], vertical_alignment="bottom")
t1.title("Portfolio" + ("" if view == CONSOLIDATED else f" · {view}"))
_fa = closes.attrs.get("fetched_at") if hasattr(closes, "attrs") else None
_last_q = max((d for d in vp["price_as_of"] if d), default=None) if not vp.empty and "price_as_of" in vp else None
_fd = md_meta.get("oldest")
st.caption(" · ".join(x for x in [
    f"Prices fetched {pd.Timestamp(_fa).tz_convert('Europe/London'):%d %b %H:%M} UK (kept 15 min)" if _fa else None,
    f"latest quote {pd.Timestamp(_last_q):%d %b %Y}" if _last_q else None,
    f"company data {pd.Timestamp(_fd):%d %b %H:%M} UTC ({md_meta['with_data']}/{md_meta['total']} holdings)"
    if _fd else None] if x))
if t2.button("👁  ∗∗∗  Show amounts" if not SHOW else "🙈 Hide amounts", width="stretch",
             help="Monetary amounts are hidden when the page opens. Percentages are always shown."):
    st.session_state.show_amounts = not SHOW
    st.rerun()

# Only the section you open is built (building all of them on every click took most of the page's time).
_SECTIONS = ["Net worth", "Movers", "Liquid holdings", "Positions", "Valuation", "Earnings & Analysts", "Options",
             "Illiquid holdings", "Holdings"]
_tab = st.segmented_control("Section", _SECTIONS, default="Net worth", key="dash_section",
                            label_visibility="collapsed")
if _tab is None:                     # clicking the open section again un-selects it: keep showing it
    _tab = st.session_state.get("_dash_last", "Net worth")
st.session_state["_dash_last"] = _tab

# today / month to date on the liquid holdings: shown on Net worth and on Liquid holdings
liquid_day_pct = liquid_mtd_pct = liquid_day_fx_pct = liquid_mtd_fx_pct = None
if not df.empty:
    _d_day, _d_fx, _d_base = df["day_change"].sum(), df["day_fx"].sum(), df["value_prev"].sum()
    _m0 = df.dropna(subset=["value_m0"])
    _d_mtd, _d_mfx, _d_mbase = _m0["mtd_change"].sum(), _m0["mtd_fx"].sum(), _m0["value_m0"].sum()
    liquid_day_pct = _d_day / _d_base if _d_base else None
    liquid_mtd_pct = _d_mtd / _d_mbase if _d_mbase else None
    liquid_day_fx_pct = _d_fx / _d_base if _d_base else None
    liquid_mtd_fx_pct = _d_mfx / _d_mbase if _d_mbase else None

# ======================= MOVERS =======================
def _movers_frame(d: pd.DataFrame) -> pd.DataFrame:
    """One row per instrument (the same ticker at several banks combined), cash and options left out."""
    d = d[~d["asset_class"].isin(["Cash", "Option"])].copy()
    d["key"] = d["ticker"].fillna("").where(d["ticker"].fillna("") != "", d["name"])
    g = d.groupby("key", dropna=False).agg(
        name=("name", "first"), ticker=("ticker", "first"), market_value=("market_value", "sum"),
        day_change=("day_change", lambda x: x.sum(min_count=1)), day_fx=("day_fx", lambda x: x.sum(min_count=1)),
        value_prev=("value_prev", lambda x: x.sum(min_count=1)),
        mtd_change=("mtd_change", lambda x: x.sum(min_count=1)), mtd_fx=("mtd_fx", lambda x: x.sum(min_count=1)),
        value_m0=("value_m0", lambda x: x.sum(min_count=1)),
    ).reset_index(drop=True)
    vp_, v0 = g["value_prev"].abs(), g["value_m0"].abs()
    g["day_pct"] = (g["day_change"] / vp_).where(vp_ > 0)
    g["day_fx_pct"] = (g["day_fx"] / vp_).where(vp_ > 0)
    g["mtd_pct"] = (g["mtd_change"] / v0).where(v0 > 0)
    g["mtd_fx_pct"] = (g["mtd_fx"] / v0).where(v0 > 0)
    return g


def _movers_table(g: pd.DataFrame, amt: str, pc: str, up: bool, by_pct: bool, fx: str):
    g = g.dropna(subset=[amt, pc])
    g = g[g[amt] > 0] if up else g[g[amt] < 0]
    g = g.sort_values(pc if by_pct else amt, ascending=not up).head(10).reset_index(drop=True)
    if g.empty:
        st.caption("No positions moved " + ("up." if up else "down."))
        return
    view = g[["name", amt, pc, fx, fx + "_pct"]].copy()
    for c_ in (amt, fx):
        view[c_] = view[c_].map(lambda v: money(v, 1))
    cfg = {"name": st.column_config.TextColumn("Name", width="medium"), amt: f"{base}",
           pc: st.column_config.NumberColumn("%", format="percent"),
           fx: st.column_config.TextColumn(f"FX {base}", help="Part of the change due to currency moves"),
           fx + "_pct": st.column_config.NumberColumn("FX %", format="percent")}
    st.dataframe(view, width="stretch", hide_index=True, column_config=cfg, height=35 * len(view) + 38)


if _tab == 'Movers':
    if df.empty:
        st.info("No liquid holdings in the selected accounts.")
    else:
        mv = _movers_frame(df)
        by = st.radio("Rank by", [f"Change in {base}", "Change in %"], horizontal=True, key="movers_rank",
                      help=f"Amounts rank by impact on your portfolio; % ranks by each position's own change in {base}.")
        by_pct = by.endswith("%")
        st.markdown("#### Today")
        st.caption(f"Change today in {base}, with the part due to currency moves shown as FX. Holdings priced from "
                   "a statement (no live price) don't move. Options are left out (see the Options tab).")
        a, b = st.columns(2)
        with a:
            st.markdown("**▲ Top 10 up**")
            _movers_table(mv, "day_change", "day_pct", True, by_pct, "day_fx")
        with b:
            st.markdown("**▼ Top 10 down**")
            _movers_table(mv, "day_change", "day_pct", False, by_pct, "day_fx")
        st.divider()
        st.markdown(f"#### Month to date · {dt.date.today():%B %Y}")
        st.caption(f"Change since the last close of the previous month, in {base}, with the part due to currency "
                   "moves shown as FX.")
        a, b = st.columns(2)
        with a:
            st.markdown("**▲ Top 10 up**")
            _movers_table(mv, "mtd_change", "mtd_pct", True, by_pct, "mtd_fx")
        with b:
            st.markdown("**▼ Top 10 down**")
            _movers_table(mv, "mtd_change", "mtd_pct", False, by_pct, "mtd_fx")
        if not SHOW:
            st.caption("Amounts are hidden — press **Show amounts** at the top to see them.")

# ---------- year to date and last 12 months (see core/period_return.py for the method) ----------
_div = {k: float(d or 1.0) for k, d in zip(tmap.get("instrument_key", []), tmap.get("price_divisor", []))}


def _market_series(k):
    """Daily closes of a holding in its quote currency (pence quotes in pounds), or (None, None)."""
    t = tick_of.get(k)
    if not t or t == automap.NO_PRICE or t not in closes.columns or not closes[t].notna().any():
        return _own_series(k)
    qc, d = qccy.get(t), _div.get(k, 1.0)
    if not qc and t.endswith(".L"):
        qc = "GBp"
    if qc == "GBp":
        qc, d = "GBP", 100.0
    return closes[t] / d, (qc.upper() if qc else None)


_ps_memo: dict = {}


def _price_series(k):
    """A holding's prices for the history: market data, with the banks' own month-end prices (from the
    month-end reports on Long-term history) on the days they were reported. Built once per page run."""
    if k in _ps_memo:
        return _ps_memo[k]
    s, qc = _market_series(k)
    pts = _snap_px.get(k)
    if pts is not None and not pts.empty and not automap.option_parts(k):
        from core.snapshots import merge_points
        s, qc = merge_points(s, qc, pts, _snap_ccy.get(k), _fx)
    _ps_memo[k] = (s, qc)
    return s, qc


_quote_of = ({r.instrument_key: r.quote_ccy for r in df_all.itertuples() if isinstance(r.instrument_key, str)}
             if not df_all.empty else {})


def _own_series(k):
    """Our own stored marks for a holding without market history, plus today's, or (None, None)."""
    s = _own_marks.get(k)
    if s is None or s.empty:
        return None, None
    if k in _today_marks:
        s = s[s.index < pd.Timestamp(dt.date.today())]
        s = pd.concat([s, pd.Series([_today_marks[k]], index=[pd.Timestamp(dt.date.today())])])
    ccy = _quote_of.get(k)
    return s, (str(ccy).upper() if ccy else None)


_fx_series: dict = {}
_fx_memo: dict = {}


def _fx(c, d):
    """Rate from c to the reporting currency on or before d (as portfolio.fx_on), with each currency's rate
    series prepared once per page run and each (currency, day) looked up once."""
    key = (c, d)
    if key in _fx_memo:
        return _fx_memo[key]
    if not c or str(c).upper() == rep:
        v = 1.0
    else:
        from core.prices import fx_ticker
        cu = str(c).upper()
        if cu not in _fx_series:
            t = fx_ticker(cu, rep)
            _fx_series[cu] = closes[t].dropna() if t in closes.columns else None
        s = _fx_series[cu]
        if s is None or s.empty:
            v = float("nan")
        else:
            i = s.index.searchsorted(pd.Timestamp(d), side="right") - 1
            v = float(s.iloc[i]) if i >= 0 else float("nan")
    _fx_memo[key] = v
    return v


_as_of = (pos.assign(a=pos["account_name"].fillna(pos["account_ref"]).astype(str))
          .groupby("a")["as_of"].max().map(lambda x: pd.Timestamp(x).date()).to_dict()) if not pos.empty else {}
_first = (_tx_all.assign(a=_tx_all["account_name"].astype(str)).groupby("a")["trade_date"].min()
          .map(lambda x: pd.Timestamp(x).date()).to_dict()) if not _tx_all.empty else {}
_hist_from = {a: _first.get(a, _as_of.get(a)) for a in (set(df["account"].astype(str)) if not df.empty else set())}


def _own_marks_sig() -> tuple:
    """Own marks change without a data-version bump (they're written as the page runs): a fingerprint."""
    out = []
    for k, sm in sorted(_own_marks.items(), key=lambda x: str(x[0])):
        if sm is not None and len(sm):
            out.append((str(k), len(sm), str(sm.index.max()), round(float(sm.iloc[-1]), 6)))
    return tuple(out), tuple(sorted((str(k), round(v, 6)) for k, v in _today_marks.items()))


def _results_key() -> tuple:
    """Everything the history and period figures depend on: saved data, prices, date, view and marks."""
    px_sig = (closes.shape, str(closes.index.max()) if len(closes) else "",
              round(float(closes.iloc[-1].fillna(0).sum()), 6) if len(closes) else 0.0)
    return (db.data_version(), id(eng), rep, dt.date.today(), ENTITY_VIEW, tuple(sorted(map(str, sel_accounts))),
            round(float(df["market_value"].fillna(0).sum()), 2) if not df.empty else 0.0,
            round(float(il_all["net"].fillna(0).sum()), 2) if not il_all.empty else 0.0, px_sig, _own_marks_sig())


def _period_returns() -> dict:
    """{ytd|ltm: (liquid return, net worth return, {liquid|net_worth: (start, money in/out, gain, end)})}.
    The change in value splits into money put in or taken out and the gain."""
    from core.period_return import illiquid_value, lines_at, liquid_return, memoized, with_illiquid
    if df.empty:
        return {}
    (price_series, fx), as_of, hist = memoized(_price_series, _fx), _as_of, _hist_from
    today = dt.date.today()
    liq_end = float(df["market_value"].fillna(0).sum())
    out = {}
    for name, start_d in _starts.items():
        liq_r = liquid_return(df, _tx_all, start_d, today, price_series, fx, as_of=as_of, history_from=hist)
        nw_r = with_illiquid(liq_r, il_all, fx, _ill_hist, _ill_flows)
        liq_start = float(lines_at(df, _tx_all, start_d, today, price_series, fx, as_of)["market_value"]
                          .fillna(0).sum())
        ill_start = ill_end = 0.0
        for r in il_all.to_dict("records") if not il_all.empty else []:
            f0, f1 = fx(r["currency"], start_d), fx(r["currency"], today)
            if pd.notna(f0) and pd.notna(f1):
                ill_start += illiquid_value(r.get("item_id"), float(r["net_local"] or 0), _ill_hist, _ill_flows,
                                            start_d) * f0
                ill_end += illiquid_value(r.get("item_id"), float(r["net_local"] or 0), _ill_hist, _ill_flows,
                                          today) * f1
        parts = {"liquid": (liq_start, liq_end - liq_start - liq_r.gain, liq_r.gain, liq_end),
                 "net_worth": (liq_start + ill_start, liq_end + ill_end - liq_start - ill_start - nw_r.gain,
                               nw_r.gain, liq_end + ill_end)}
        out[name] = (liq_r, nw_r, parts)
    return out




from core import memo as _memo  # noqa: E402

_lap("before returns")
try:
    period = _memo.remember("period_returns", _results_key(), _period_returns)
except Exception as e:                       # a return figure must never stop the page
    period = {}
    print(f"period returns failed: {e!r}")


def _monthly() -> pd.DataFrame:
    """Month-end values and monthly returns for the last 36 months, kept until data, prices or view change."""
    from core.period_return import monthly_history
    if df.empty:
        return pd.DataFrame()
    return _memo.remember("monthly", _results_key(), lambda: monthly_history(
        df, _tx_all, il_all, dt.date.today(), _price_series, _fx, _as_of, _hist_from,
        months=HISTORY_MONTHS, ill_history=_ill_hist, ill_flows=_ill_flows))


def monthly_section(which: str):
    """Chart of the month-end values and a table of monthly returns. which: 'net_worth' or 'liquid'."""
    from core.period_return import chained
    try:
        h = _monthly()
    except Exception as e:                   # history must never stop the page
        print(f"monthly history failed: {e!r}")
        return
    if h.empty or len(h) < 2:
        return
    rcol = "net_worth_return" if which == "net_worth" else "liquid_return"
    st.markdown(f"##### The last {HISTORY_MONTHS} months")
    r = h[rcol].iloc[1:]
    three = chained(r)
    years = (pd.Timestamp(h["date"].iloc[-1]) - pd.Timestamp(h["date"].iloc[0])).days / 365.25
    c = st.columns(4)
    c[0].metric(f"{HISTORY_MONTHS} months, per year", pct((1 + three) ** (1 / years) - 1) if three is not None and years else "—",
                f"{pct(three)} in all" if three is not None else None, delta_color="off",
                help="Monthly returns compounded (each month's money put in or taken out is not a gain), "
                     f"from {h['date'].iloc[0]:%d %b %Y} to today.")
    best, worst = r.max(), r.min()
    if pd.notna(best):
        c[1].metric("Best month", pct(best), f"{h.loc[r.idxmax(), 'date']:%b %Y}", delta_color="off")
        c[2].metric("Worst month", pct(worst), f"{h.loc[r.idxmin(), 'date']:%b %Y}", delta_color="off")
    from plotly.subplots import make_subplots
    gcol, fcol = f"{which}_gain", f"{which}_flows"
    hh = h.assign(date=pd.to_datetime(h["date"]))
    n_rows = 3 if SHOW else 2
    fig = make_subplots(rows=n_rows, cols=1, shared_xaxes=True, vertical_spacing=0.07,
                        row_heights=[0.5, 0.2, 0.3] if SHOW else [0.6, 0.4],
                        subplot_titles=(("Month-end value", "Money put in (+) or taken out (−)", "Monthly return")
                                        if SHOW else ("Growth of 100 (amounts hidden)", "Monthly return")))
    if SHOW:
        names = {"net_worth": "Net worth", "liquid": "Liquid", "illiquid": "Illiquid"}
        for col in {"net_worth": ["net_worth", "liquid", "illiquid"], "liquid": ["liquid"]}[which]:
            fig.add_trace(go.Scatter(x=hh["date"], y=hh[col] / 1000, name=names[col], mode="lines+markers",
                                     hovertemplate="%{x|%b %Y}: " + sym + "%{y:,.0f}k<extra>" + names[col]
                                                   + "</extra>"), row=1, col=1)
        fig.add_trace(go.Bar(x=hh["date"], y=hh[fcol] / 1000, name="Money in / out", marker_color="#7b8794",
                             showlegend=False, hovertemplate="%{x|%b %Y}: " + sym + "%{y:,.0f}k put in (−: taken out)"
                                                             "<extra></extra>"), row=2, col=1)
        fig.update_yaxes(title_text=f"{sym}k", tickformat=",.0f", row=1, col=1)
        fig.update_yaxes(title_text=f"{sym}k", tickformat=",.0f", row=2, col=1)
    else:
        g = (1 + hh[rcol].fillna(0)).cumprod() * 100
        fig.add_trace(go.Scatter(x=hh["date"], y=g, name="Growth of 100", mode="lines+markers",
                                 hovertemplate="%{x|%b %Y}: %{y:.1f}<extra></extra>"), row=1, col=1)
    rr = hh.iloc[1:]
    custom = (rr[gcol] / 1000).round(0).fillna(0) if SHOW else None
    fig.add_trace(go.Bar(x=rr["date"], y=rr[rcol], name="Return",
                         marker_color=["#2e9e5b" if v >= 0 else "#d1495b" for v in rr[rcol].fillna(0)],
                         customdata=custom,
                         hovertemplate="%{x|%b %Y}: %{y:+.1%}" + (" (" + sym + "%{customdata:,.0f}k gain)"
                                                                  if SHOW else "") + "<extra></extra>",
                         showlegend=False), row=n_rows, col=1)
    fig.update_yaxes(tickformat=".0%", row=n_rows, col=1)
    fig.update_layout(height=640 if SHOW else 520, margin=dict(t=40, b=0), separators=".'", barmode="overlay",
                      legend=dict(orientation="h", y=-0.08))
    st.plotly_chart(fig)
    # monthly returns: one row per year, a column per month and the year compounded
    m = h.iloc[1:][["date", rcol]].copy()
    m["date"] = pd.to_datetime(m["date"])
    last = m["date"].iloc[-1]
    m["year"], m["month"] = m["date"].dt.year, m["date"].dt.strftime("%b")
    m.loc[m.index[-1], "month"] = last.strftime("%b") + (" (to date)" if not last.is_month_end else "")
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    grid = []
    for y, g in m.groupby("year"):
        row = {"Year": str(y)}
        for mo in months:
            v = g[g["month"].str.startswith(mo)][rcol]
            row[mo] = pct(v.iloc[0]) if len(v) and pd.notna(v.iloc[0]) else ""
        yr = chained(g[rcol]) if len(g) else None
        row["Year (compounded)"] = pct(yr) if yr is not None else "—"
        grid.append(row)
    st.dataframe(pd.DataFrame(grid).sort_values("Year", ascending=False), hide_index=True)
    caveats = []
    short = sorted(a for a, d in _hist_from.items() if d is not None and pd.Timestamp(d) > pd.Timestamp(h["date"].iloc[0]))
    if short:
        caveats.append(f"{len(short)} account(s) have statements starting later, so before that their holdings "
                       "count as on their first statement")
    caveats.append("cash is rebuilt from the amounts on your statements")
    if which == "net_worth":
        caveats.append("illiquid holdings use their valuation history (Other holdings → Valuation history); "
                       "before their first value, what was paid in")
    st.caption("Holdings at each month-end are rebuilt from today's and the trades since; money in / out is the "
               "change in value that isn't gain (deposits, withdrawals, payments in or out) and doesn't count "
               "in the returns; "
               + "; ".join(caveats) + ".",
               help=("Statements start later for: " + ", ".join(
                   f"{a} ({_hist_from[a]:%b %Y})" for a in short) + ".") if short else None)


def period_breakdown(parts_of=("net_worth", "liquid")):
    """Start value + money in / out + gain = end value, for year to date and the last 12 months."""
    if not period:
        return
    names = {"net_worth": "Net worth", "liquid": "Liquid"}
    rows = []
    for part in parts_of:
        for name, label in [("ytd", "year to date"), ("ltm", "last 12 months")]:
            got = period.get(name)
            if not got:
                continue
            start_v, flows, gain, end_v = got[2][part]
            r = got[1 if part == "net_worth" else 0]
            rows.append({"": f"{names[part]}, {label}", "start": money(start_v), "money in / out": money(flows),
                         "gain": money(gain), "end": money(end_v), "return": pct(r.pct) if r.pct is not None else "—",
                         "from": f"{r.start:%d %b %Y}"})
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        st.caption("Change in value = money put in or taken out (deposits, withdrawals, payments in or out: not "
                   "a gain) + gain. The return is the gain on what was invested over the period.")


def _by_account(start_d, end_d=None) -> pd.DataFrame:
    return _memo.remember("by_account", (_results_key(), start_d, end_d), lambda: _by_account_calc(start_d, end_d))


def _by_account_calc(start_d, end_d=None) -> pd.DataFrame:
    """Start, money in / out, gain and end from start_d to end_d (today if not given), per statement account
    and per Other-holdings account."""
    from core.period_return import PeriodReturn, illiquid_value, lines_at, liquid_return, memoized, with_illiquid
    (price_series, fx), today = memoized(_price_series, _fx), dt.date.today()
    end_d = end_d or today
    rows = []
    for a in sorted(df["account"].astype(str).unique()) if not df.empty else []:
        ln = df[df["account"].astype(str) == a]
        ln_end = ln if end_d == today else lines_at(ln, _tx_all, end_d, today, price_series, fx, _as_of)
        r = liquid_return(ln_end, _tx_all, start_d, end_d, price_series, fx, as_of=_as_of, history_from=_hist_from)
        s = float(lines_at(ln, _tx_all, start_d, today, price_series, fx, _as_of)["market_value"].fillna(0).sum())
        e = float(ln_end["market_value"].fillna(0).sum())
        rows.append(dict(account=a, kind="statements", start=s, flows=e - s - r.gain, gain=r.gain, end=e, ret=r.pct))
    if not il_all.empty:
        for a, il in il_all.groupby(il_all["account"].astype(str)):
            r = with_illiquid(PeriodReturn(start=start_d), il, fx, _ill_hist, _ill_flows, end=end_d)
            s = e = 0.0
            for x in il.to_dict("records"):
                f0, f1 = fx(x["currency"], start_d), fx(x["currency"], end_d)
                if pd.notna(f0) and pd.notna(f1):
                    s += illiquid_value(x.get("item_id"), float(x["net_local"] or 0), _ill_hist, _ill_flows, start_d) * f0
                    e += illiquid_value(x.get("item_id"), float(x["net_local"] or 0), _ill_hist, _ill_flows, end_d) * f1
            rows.append(dict(account=a, kind="other holdings", start=s, flows=e - s - r.gain, gain=r.gain, end=e,
                             ret=r.pct))
    return pd.DataFrame(rows)


def _by_account_years() -> pd.DataFrame:
    """Gain per account in each calendar year of the last 36 months (the first and last ones part-years)."""
    today = dt.date.today()
    start = _ends[0]
    cuts = [start] + [dt.date(y, 12, 31) for y in range(start.year + (start.month == 12), today.year)] + [today]
    cols = {}
    for a, b in zip(cuts[:-1], cuts[1:]):
        if b <= a:
            continue
        t = _by_account(a, b)
        if t.empty:
            continue
        label = str(b.year) if b != today else f"{b.year} to date"
        if a.year == b.year and a.month != 12 and b != today:
            label = f"{a:%b}–{b:%b %Y}"
        if a == start and a.month == 11:
            label = f"Dec {a.year}" if b.year == a.year else label
        cols[label] = t.set_index(["account", "kind"])["gain"]
    out = pd.DataFrame(cols).fillna(0.0)
    out["total"] = out.sum(axis=1)
    return out.reset_index()


def period_by_account():
    """The year-to-date (or last-12-months, or per-year) breakdown per account, to compare with your own records."""
    with st.expander("By account"):
        pick = st.radio("Period", ["Year to date", "Last 12 months", "Per year (36 months)"], horizontal=True,
                        key="by_acct_period", label_visibility="collapsed")
        if pick == "Per year (36 months)":
            try:
                y = _by_account_years()
            except Exception as e:               # a breakdown must never stop the page
                st.caption(f"Couldn't work out the accounts: {e}")
                return
            if y.empty:
                return
            y = y.sort_values(["kind", "total"], ascending=[False, False])
            num = [c for c in y.columns if c not in ("account", "kind")]
            tot = {"account": "Total", "kind": "", **{c: y[c].sum() for c in num}}
            y = pd.concat([y, pd.DataFrame([tot])], ignore_index=True)
            show = pd.DataFrame({"account": y["account"], "": y["kind"]})
            for c in num:
                show[c] = y[c].map(money)
            st.dataframe(show, hide_index=True, width="stretch")
            st.caption(f"Gain (net of money in or out) per account in each year since {_ends[0]:%d %b %Y}.")
            return
        start_d = _starts["ytd" if pick == "Year to date" else "ltm"]
        try:
            t = _by_account(start_d)
        except Exception as e:                   # a breakdown must never stop the page
            st.caption(f"Couldn't work out the accounts: {e}")
            return
        if t.empty:
            return
        t = t.sort_values(["kind", "gain"], ascending=[False, False])
        tot = dict(account="Total", kind="", start=t["start"].sum(), flows=t["flows"].sum(), gain=t["gain"].sum(),
                   end=t["end"].sum(), ret=None)
        t = pd.concat([t, pd.DataFrame([tot])], ignore_index=True)
        st.dataframe(pd.DataFrame({
            "account": t["account"], "": t["kind"], "start": t["start"].map(money),
            "money in / out": t["flows"].map(money), "gain": t["gain"].map(money), "end": t["end"].map(money),
            "return": t["ret"].map(lambda x: pct(x) if x is not None and pd.notna(x) else "—")}),
            hide_index=True, width="stretch")
        st.caption(f"Since {start_d:%d %b %Y}. Statement accounts: cash and holdings rebuilt from the "
                   "transactions; Other holdings: from their valuation history and payments in or out.")


def period_metrics(cols, which: int, prefix: str = ""):
    """which: 0 liquid, 1 net worth."""
    for col, (name, label) in zip(cols, [("ytd", "Year to date"), ("ltm", "Last 12 months")]):
        r = period.get(name, (None, None))[which]
        if r is None:
            col.metric(prefix + label, "—")
            continue
        col.metric(prefix + label, money(r.gain), pct(r.pct) if r.pct is not None else None,
                   help=f"Gain since {r.start:%d %b %Y} in {base}, net of money put in or taken out, and the return "
                        "on what was invested (Modified Dietz). Holdings at the start are rebuilt from today's and "
                        "the trades since; cash counts at today's balance"
                        + ("; illiquid holdings from their valuation history, payments in and out not counted as gain"
                           if which else "") + ".")


def period_note():
    notes = []
    r = period.get("ltm", (None, None))[0]
    if r is None:
        return
    if r.short_history:
        notes.append(f"{len(r.short_history)} account(s) have statements starting after "
                     f"{r.start:%d %b %Y}, so their holdings count as held throughout")
    if r.no_history:
        notes.append(f"{len(r.no_history)} holding(s) have no price history and count at today's price")
    if notes:
        names = {}
        if not _tx_win.empty:                 # holdings sold in the period: the name on the statement
            t = _tx_win.dropna(subset=["instrument_key"])
            names = dict(zip(t["instrument_key"], t["description"].fillna(t["symbol"]).fillna(t["instrument_key"])))
        names.update(df.dropna(subset=["instrument_key"]).drop_duplicates("instrument_key")
                     .set_index("instrument_key")["name"].astype(str).to_dict())
        detail = (("No price history: " + ", ".join(sorted(names.get(k, str(k)) for k in r.no_history)) + ". ")
                  if r.no_history else "") + (("Short history: " + ", ".join(sorted(r.short_history)) + ".")
                                              if r.short_history else "")
        st.caption("Returns: " + "; ".join(notes) + ".", help=detail)


# ======================= LIQUID HOLDINGS =======================
if _tab == 'Liquid holdings':
    if df.empty:
        st.info("No liquid holdings in the selected accounts.")
    else:
        stmt = df[df["price_source"] == "Statement"]
        stmt = stmt[~stmt["asset_class"].isin(["Cash", "Loan"])]
        if len(stmt):
            st.warning(f"Not live: {len(stmt)} holding(s) are valued at statement prices — "
                       f"{', '.join(stmt['ticker'].astype(str))}. Map a ticker on the **Mapping & overrides** page.")
        if md_meta.get("refused") or md_meta.get("still_due"):
            st.caption(f"Company data: {md_meta['with_data']} of {md_meta['total']} holdings; Yahoo is refusing some "
                       "requests, so the rest is fetched over the next loads (stored copies are used meanwhile).")
        tot = df["market_value"].sum()
        withcost = df[(df["asset_class"] != "Cash") & df["cost_value"].notna()]
        cost = withcost["cost_value"].sum()
        pl = withcost["market_value"].sum() - cost
        cash_only = df.loc[df["asset_class"] == "Cash", "market_value"].sum()
        cash = df.loc[df["asset_class"].isin(["Cash", "Cash equivalent"]), "market_value"].sum()
        day, day_fx, day_base = df["day_change"].sum(), df["day_fx"].sum(), df["value_prev"].sum()
        m = df.dropna(subset=["value_m0"])
        mtd, mtd_fx, mtd_base = m["mtd_change"].sum(), m["mtd_fx"].sum(), m["value_m0"].sum()
        c = st.columns(6)
        c[0].metric("Market value", money(tot))
        c[1].metric("Day change", money(day), pct(day / day_base) if day_base else None,
                    help=f"Change today in {base}, price and currency moves.")
        c[2].metric("Month to date", money(mtd), pct(mtd / mtd_base) if mtd_base else None,
                    help=f"Change since the last close of the previous month, in {base} (includes currency moves).")
        if day_base:
            c[1].caption(f"Price {money(day - day_fx)} ({pct((day - day_fx) / day_base)}) · "
                         f"FX {money(day_fx)} ({pct(day_fx / day_base)})")
        if mtd_base:
            c[2].caption(f"Price {money(mtd - mtd_fx)} ({pct((mtd - mtd_fx) / mtd_base)}) · "
                         f"FX {money(mtd_fx)} ({pct(mtd_fx / mtd_base)})")
        if withcost.empty:
            c[3].metric("Unrealized P&L", "—", "no cost basis", delta_color="off")
        else:
            c[3].metric("Unrealized P&L", money(pl), pct(pl / cost) if cost else None,
                        help=f"Based on {len(withcost)} positions with a cost basis")
        c[4].metric("Cash & equivalents", money(cash), f"{cash / tot * 100:.1f}% of total" if tot else None,
                    delta_color="off", help=f"Cash {money(cash_only)} + ultrashort / money-market funds "
                                            f"{money(cash - cash_only)}.")
        c[5].metric("Positions", f"{(df['asset_class'] != 'Cash').sum()}")

        sec = df[~df["asset_class"].isin(["Cash", "Cash equivalent"])]
        c = st.columns(5)
        c[0].metric("P/E trailing (stocks+ETFs)", num(market.harmonic_pe(sec, "pe")))
        c[1].metric("P/E forward (stocks)", num(market.harmonic_pe(sec[sec["asset_class"] == "Stock"], "fwd_pe")))
        c[2].metric("Dividend yield (total)",
                    pct(market.weighted(df.assign(div_yield=df["div_yield"].fillna(0)), "div_yield"), 2).lstrip("+"))
        c[3].metric("Beta (stocks)", num(market.weighted(sec[sec["asset_class"] == "Stock"], "beta"), 2))
        c[4].metric("Analyst upside (wtd)", pct(market.weighted(sec, "upside")))
        if period:
            c = st.columns(6)
            period_metrics(c[:2], 0)
            with c[2]:
                period_note()
            period_breakdown(("liquid",))
        monthly_section("liquid")

        liquid_day_pct = day / day_base if day_base else None
        liquid_mtd_pct = mtd / mtd_base if mtd_base else None
        liquid_day_fx_pct = day_fx / day_base if day_base else None
        liquid_mtd_fx_pct = mtd_fx / mtd_base if mtd_base else None

        st.divider()
        g = st.columns(4)
        for col, (title, key) in zip(g, [("Asset class", "asset_class"), ("Sector", "sector"),
                                          ("Currency", "quote_ccy"), ("Account", "account")]):
            agg = df.groupby(key, dropna=False)["market_value"].sum().reset_index()
            agg = agg[agg["market_value"] > 0]
            agg["value_k"] = agg["market_value"] / 1000
            fig = px.pie(agg, names=key, values="value_k", title=title, hole=0.55)
            fig.update_traces(textinfo="percent", hovertemplate="%{label}<br>"
                              + (sym + "%{value:,.0f}k" if SHOW else "%{percent}") + "<extra></extra>")
            fig.update_layout(margin=dict(t=40, b=0, l=0, r=0), height=300, legend=dict(orientation="h", y=-0.1),
                              separators=".'")
            col.plotly_chart(fig)

        top = df.sort_values("market_value", ascending=False).head(15).assign(value_k=lambda d: d["market_value"] / 1000)
        xcol = "value_k" if SHOW else "weight"
        fig = px.bar(top, x=xcol, y=top["name"].astype(str).str[:40], orientation="h", title="Largest positions",
                     labels={"value_k": f"Value ({sym}k)", "weight": "Weight", "y": ""})
        fig.update_xaxes(tickformat=",.0f" if SHOW else ".0%")
        fig.update_layout(yaxis=dict(autorange="reversed"), height=420, margin=dict(t=40, b=0), separators=".'")
        st.plotly_chart(fig)

        upcoming = sec.dropna(subset=["earnings_date"]).copy() if "earnings_date" in sec else pd.DataFrame()
        if not upcoming.empty:
            upcoming["earnings_date"] = pd.to_datetime(upcoming["earnings_date"]).dt.date
            soon = upcoming[upcoming["earnings_date"] <= dt.date.today() + dt.timedelta(days=30)]
            if not soon.empty:
                st.info("**Earnings in the next 30 days:** " + ", ".join(
                    f"{r.ticker} ({r.earnings_date:%b %d})" for r in soon.sort_values("earnings_date").itertuples()))

# ======================= POSITIONS =======================
def _position_irr() -> pd.DataFrame:
    """IRR per instrument, kept until the data, the prices or the reporting currency change."""
    from core.position_irr import holding_returns
    from core.transfers import _historic_fx
    if vp_all is None or vp_all.empty:
        return pd.DataFrame()
    stmt_ccy = pos.drop_duplicates("instrument_key").set_index("instrument_key")["currency"].to_dict()
    h = vp_all[~vp_all["instrument_key"].map(lambda k: bool(automap.option_parts(k)))]
    h = (h.assign(currency=h["instrument_key"].map(stmt_ccy).fillna(h["currency"]))
         .groupby(["instrument_key", "currency"], as_index=False).agg(quantity=("quantity", "sum"),
                                                                      value_base=("value", "sum")))
    h["value_local"] = [v / f if (f := fx_points(c, rep, closes)[0]) else None
                        for v, c in zip(h["value_base"], h["currency"])]
    key = (db.data_version(), id(eng), rep, dt.date.today(),
           tuple((r.instrument_key, round(float(r.value_base or 0))) for r in h.itertuples()))
    memo = st.session_state.get("_irr_memo")
    if memo and memo[0] == key:
        return memo[1]
    tx = db.all_transactions(eng)
    out = holding_returns(tx, h, rep, fx=_historic_fx(tx, extra=(rep,)), lots=db.read_table(eng, db.opening_lots))
    st.session_state["_irr_memo"] = (key, out)
    return out


if _tab == 'Positions':
    if df.empty:
        st.info("No liquid holdings in the selected accounts.")
    else:
        try:
            _irr = _position_irr()
        except Exception as e:                # a return figure must never stop the page
            st.caption(f"IRR not available: {e}")
            _irr = pd.DataFrame()
        dfp = df.merge(_irr, on="instrument_key", how="left") if not _irr.empty else df.assign(
            since=None, total_return=None, irr_local=None, irr_base=None, irr_note=None)
        view = dfp.sort_values("market_value", ascending=False)[[
            "account", "ticker", "name", "asset_class", "quantity", "quote_ccy", "price", "cost_basis",
            "market_value", "weight", "day_change_pct", "day_change", "day_fx", "mtd_pct_local", "mtd_pct",
            "mtd_change", "mtd_fx", "unrealized_pl", "unrealized_pct", "since", "total_return", "irr_local",
            "irr_base", "irr_note", "from_52w_high", "price_source", "price_as_of"]].copy()
        for c_ in ["market_value", "day_change", "day_fx", "mtd_change", "mtd_fx", "unrealized_pl"]:
            view[c_] = view[c_] / 1000
        money_cols = ["quantity", "market_value", "day_change", "day_fx", "mtd_change", "mtd_fx", "unrealized_pl"]
        txt = (lambda label: st.column_config.TextColumn(label)) if not SHOW else None
        nk = lambda label, f="%.1f": txt(label) if txt else st.column_config.NumberColumn(label, format=f)  # noqa: E731
        st.dataframe(
            mask_cols(view, money_cols), hide_index=True, width="stretch", height=560,
            column_config={
                "account": "Account", "ticker": "Ticker", "name": "Name", "asset_class": "Class",
                "quantity": nk("Qty", "%.2f"), "quote_ccy": "Ccy",
                "price": st.column_config.NumberColumn("Price (local)", format="%.2f"),
                "cost_basis": st.column_config.NumberColumn("Cost/unit (local)", format="%.2f"),
                "market_value": nk(f"Value ({sym}k)", "%.0f"),
                "weight": st.column_config.ProgressColumn("Weight", format="percent", min_value=0,
                                                          max_value=float(view["weight"].max() or 1)),
                "day_change_pct": st.column_config.NumberColumn("Day (local)", format="percent"),
                "day_change": nk(f"Day ({sym}k)"), "day_fx": nk(f"Day FX ({sym}k)"),
                "mtd_pct_local": st.column_config.NumberColumn("MTD (local)", format="percent"),
                "mtd_pct": st.column_config.NumberColumn(f"MTD ({base})", format="percent"),
                "mtd_change": nk(f"MTD ({sym}k)"), "mtd_fx": nk(f"MTD FX ({sym}k)"),
                "unrealized_pl": nk(f"P&L ({sym}k)"),
                "unrealized_pct": st.column_config.NumberColumn("P&L %", format="percent"),
                "since": st.column_config.DateColumn("Held since", format="D MMM YYYY",
                                                     help="First purchase of the current holding."),
                "total_return": st.column_config.NumberColumn(
                    "Total return", format="percent",
                    help="(Value today + sales + dividends) ÷ amount paid − 1, in the holding's own currency."),
                "irr_local": st.column_config.NumberColumn(
                    "IRR p.a. (local)", format="percent",
                    help="Money-weighted annual return in the holding's own currency, from every purchase, sale "
                         "and dividend of the current holding and today's value. Shown after a year."),
                "irr_base": st.column_config.NumberColumn(
                    f"IRR p.a. ({base})", format="percent",
                    help=f"The same in {base}, each cash flow at its day's exchange rate: includes currency moves."),
                "irr_note": "IRR note",
                "from_52w_high": st.column_config.NumberColumn("vs 52w high", format="percent"),
                "price_source": "Price source",
                "price_as_of": st.column_config.DateColumn("Price date", format="DD MMM YYYY"),
            })
        st.caption("IRR covers the whole holding across your accounts (moves between accounts, ticker changes and "
                   "share exchanges are followed), so a holding split over two accounts shows the same IRR on both.")
        if SHOW:
            st.download_button("Download positions CSV", view.to_csv(index=False), "positions.csv", "text/csv")

# ======================= VALUATION =======================
if _tab == 'Valuation':
    if df.empty:
        st.info("No liquid holdings in the selected accounts.")
    else:
        stocks = df[df["asset_class"] == "Stock"]
        funds = df[df["asset_class"].isin(["ETF", "Fund"])]
        if st.button("Refresh company data now", key="refresh_fund_btn"):
            st.session_state["refresh_fund"] = True
            st.rerun()
        st.subheader("Aggregate (value-weighted)")
        st.caption("P/E aggregates use total value ÷ total look-through earnings (harmonic mean), excluding "
                   "loss-makers. Stocks only.")
        c = st.columns(6)
        c[0].metric("Trailing P/E", num(market.harmonic_pe(stocks, "pe")))
        c[1].metric("Forward P/E", num(market.harmonic_pe(stocks, "fwd_pe")))
        c[2].metric("EV/EBITDA", num(market.harmonic_pe(stocks, "ev_ebitda")))
        c[3].metric("P/B", num(market.harmonic_pe(stocks, "pb")))
        c[4].metric("PEG", num(market.weighted(stocks, "peg"), 2))
        c[5].metric("Profit margin", pct(market.weighted(stocks, "profit_margin")).lstrip("+"))

        st.subheader("Stocks")
        st.dataframe(
            stocks.sort_values("market_value", ascending=False)[[
                "ticker", "name", "sector", "weight", "market_cap", "pe", "fwd_pe", "peg", "pb", "ev_ebitda",
                "ps", "div_yield", "beta", "profit_margin", "roe", "rev_growth", "debt_to_equity"]],
            hide_index=True, width="stretch",
            column_config={
                "ticker": "Ticker", "name": "Name", "sector": "Sector",
                "weight": st.column_config.NumberColumn("Weight", format="percent"),
                "market_cap": st.column_config.NumberColumn("Mkt cap", format="compact"),
                "pe": st.column_config.NumberColumn("P/E", format="%.1f"),
                "fwd_pe": st.column_config.NumberColumn("Fwd P/E", format="%.1f"),
                "peg": st.column_config.NumberColumn("PEG", format="%.2f"),
                "pb": st.column_config.NumberColumn("P/B", format="%.1f"),
                "ev_ebitda": st.column_config.NumberColumn("EV/EBITDA", format="%.1f"),
                "ps": st.column_config.NumberColumn("P/S", format="%.1f"),
                "div_yield": st.column_config.NumberColumn("Div yld", format="percent"),
                "beta": st.column_config.NumberColumn("Beta", format="%.2f"),
                "profit_margin": st.column_config.NumberColumn("Net margin", format="percent"),
                "roe": st.column_config.NumberColumn("ROE", format="percent"),
                "rev_growth": st.column_config.NumberColumn("Rev growth", format="percent"),
                "debt_to_equity": st.column_config.NumberColumn("D/E", format="%.0f"),
            })
        s = stocks.dropna(subset=["fwd_pe", "rev_growth"])
        s = s[(s["fwd_pe"] > 0) & (s["market_value"] > 0)]
        if not s.empty:
            fig = px.scatter(s, x="rev_growth", y="fwd_pe", size="market_value", text="ticker", color="sector",
                             hover_data={"market_value": SHOW},
                             labels={"rev_growth": "Revenue growth (YoY)", "fwd_pe": "Forward P/E"},
                             title="Growth vs. valuation (bubble = position size)")
            fig.update_traces(textposition="top center")
            fig.update_xaxes(tickformat=".0%")
            fig.update_layout(height=450)
            st.plotly_chart(fig)

        if not funds.empty:
            st.subheader("ETFs & funds")
            st.metric("Weighted expense ratio", pct(market.weighted(funds, "expense_ratio"), 2).lstrip("+"))
            st.dataframe(
                funds.sort_values("market_value", ascending=False)[
                    ["ticker", "name", "weight", "pe", "pb", "div_yield", "expense_ratio", "from_52w_high"]],
                hide_index=True, width="stretch",
                column_config={
                    "weight": st.column_config.NumberColumn("Weight", format="percent"),
                    "pe": st.column_config.NumberColumn("P/E", format="%.1f"),
                    "pb": st.column_config.NumberColumn("P/B", format="%.1f"),
                    "div_yield": st.column_config.NumberColumn("Yield", format="percent"),
                    "expense_ratio": st.column_config.NumberColumn("Expense ratio", format="percent"),
                    "from_52w_high": st.column_config.NumberColumn("vs 52w high", format="percent"),
                })

        bonds = df[df["asset_class"] == "Bond"].copy()
        if not bonds.empty:
            st.subheader("Bonds")
            st.dataframe(
                bonds.assign(price=bonds["price"] * 100).sort_values("market_value", ascending=False)[
                    ["account", "name", "weight", "price", "price_source", "price_as_of"]],
                hide_index=True, width="stretch",
                column_config={
                    "name": "Bond", "weight": st.column_config.NumberColumn("Weight", format="percent"),
                    "price": st.column_config.NumberColumn("Price (per 100)", format="%.3f"),
                    "price_source": "Price source",
                    "price_as_of": st.column_config.DateColumn("Price date", format="DD MMM YYYY"),
                })
            st.caption("UK gilts are priced from Hargreaves Lansdown's public gilt table; other bonds use a mapped "
                       "Yahoo ticker or the statement price.")

# ======================= EARNINGS & ANALYSTS =======================
if _tab == 'Earnings & Analysts':
    if df.empty:
        st.info("No liquid holdings in the selected accounts.")
    else:
        stocks = df[df["asset_class"] == "Stock"].copy()
        st.subheader("Upcoming earnings")
        e = stocks.dropna(subset=["earnings_date"]).copy()
        if e.empty:
            st.caption("No earnings dates available.")
        else:
            e["earnings_date"] = pd.to_datetime(e["earnings_date"])
            e["days_until"] = (e["earnings_date"] - pd.Timestamp(dt.date.today())).dt.days
            st.dataframe(
                e.sort_values("earnings_date")[["earnings_date", "days_until", "ticker", "name", "weight", "eps_estimate"]],
                hide_index=True, width="stretch",
                column_config={
                    "earnings_date": st.column_config.DateColumn("Date", format="ddd D MMM YYYY"),
                    "days_until": st.column_config.NumberColumn("In (days)"),
                    "weight": st.column_config.NumberColumn("Weight", format="percent"),
                    "eps_estimate": st.column_config.NumberColumn("EPS est. (reporting ccy)", format="%.2f"),
                })
        st.subheader("Analyst consensus")
        a = stocks.dropna(subset=["target_mean"])
        if a.empty:
            st.caption("No analyst coverage available.")
        else:
            c = st.columns(3)
            c[0].metric("Weighted upside to mean target", pct(market.weighted(a, "upside")))
            c[1].metric("Weighted rating (1=Strong Buy, 5=Sell)", num(market.weighted(a, "rating_score"), 2))
            c[2].metric("Covered positions", f"{len(a)} / {len(stocks)}")
            st.dataframe(
                a.sort_values("upside", ascending=False)[[
                    "ticker", "name", "weight", "price", "target_low", "target_mean", "target_high", "upside",
                    "rating", "rating_score", "n_analysts"]],
                hide_index=True, width="stretch",
                column_config={
                    "weight": st.column_config.NumberColumn("Weight", format="percent"),
                    "price": st.column_config.NumberColumn("Price", format="%.2f"),
                    "target_low": st.column_config.NumberColumn("Target low", format="%.2f"),
                    "target_mean": st.column_config.NumberColumn("Target mean", format="%.2f"),
                    "target_high": st.column_config.NumberColumn("Target high", format="%.2f"),
                    "upside": st.column_config.NumberColumn("Upside", format="percent"),
                    "rating": "Consensus", "rating_score": st.column_config.NumberColumn("Score", format="%.2f"),
                    "n_analysts": st.column_config.NumberColumn("# analysts", format="%d"),
                })
            fig = px.bar(a.sort_values("upside"), x="upside", y="ticker", orientation="h", color="upside",
                         color_continuous_scale="RdYlGn", color_continuous_midpoint=0,
                         title="Upside to mean analyst target", labels={"upside": "", "ticker": ""})
            fig.update_xaxes(tickformat=".0%")
            fig.update_layout(height=max(300, 28 * len(a)), coloraxis_showscale=False)
            st.plotly_chart(fig)

# ======================= OPTIONS =======================
if _tab == 'Options':
    opt = df[df["asset_class"] == "Option"].copy() if not df.empty else pd.DataFrame()
    live = opt[opt["strike"].notna()] if "strike" in opt else pd.DataFrame()
    if live.empty:
        st.info("No option positions in the selected accounts. Options come from your imported statements.")
    else:
        tot_pf = df["market_value"].sum()
        fxb = live["fx_to_base"]
        dexp = (live["delta_exposure"] * fxb).sum()
        c = st.columns(5)
        c[0].metric("Options value", money(live["market_value"].sum()),
                    pct(live["market_value"].sum() / tot_pf).lstrip("+") + " of portfolio" if tot_pf else None,
                    delta_color="off")
        c[1].metric("Day change", money(live["day_change"].sum()))
        c[2].metric("Net delta exposure", money(dexp), pct(dexp / tot_pf) + " of portfolio" if tot_pf else None,
                    delta_color="off", help="Equivalent exposure to the underlying: how much the options behave like "
                                            "owning (or being short) it. Negative = protection against a fall.")
        c[3].metric("Time decay per day", money((live["theta_day"] * fxb).sum(), 1),
                    help="Change in value per calendar day if the underlying and volatility stay unchanged (theta).")
        c[4].metric("Per +1 vol point", money((live["vega"] * fxb).sum(), 1),
                    help="Change in value if implied volatility rises by one point (vega).")

        st.subheader("Positions")
        v = live.sort_values(["expiry", "opt_type", "strike"]).copy()
        v["value_k"] = v["market_value"] / 1000
        v["dexp_k"] = v["delta_exposure"] * v["fx_to_base"] / 1000
        v["theta_b"] = v["theta_day"] * v["fx_to_base"]
        v = v[["account", "underlying", "expiry", "days_to_expiry", "opt_type", "strike", "contracts", "spot",
               "moneyness", "price", "value_k", "day_change_pct", "mtd_pct", "delta", "iv", "dexp_k", "theta_b",
               "price_source"]]
        txt = (lambda label: st.column_config.TextColumn(label)) if not SHOW else None
        st.dataframe(
            mask_cols(v, ["contracts", "value_k", "dexp_k", "theta_b"]), hide_index=True, width="stretch",
            column_config={
                "account": "Account", "underlying": "Underlying",
                "expiry": st.column_config.DateColumn("Expiry", format="D MMM YYYY"),
                "days_to_expiry": st.column_config.NumberColumn("Days", format="%d"),
                "opt_type": "Type", "strike": st.column_config.NumberColumn("Strike", format="%.0f"),
                "contracts": txt("Contracts") if txt else st.column_config.NumberColumn("Contracts", format="%+.0f"),
                "spot": st.column_config.NumberColumn("Underlying", format="%.0f"),
                "moneyness": st.column_config.NumberColumn("Underlying vs strike", format="percent"),
                "price": st.column_config.NumberColumn("Price (per unit)", format="%.2f"),
                "value_k": txt(f"Value ({sym}k)") if txt else st.column_config.NumberColumn(f"Value ({sym}k)", format="%.1f"),
                "day_change_pct": st.column_config.NumberColumn("Day", format="percent"),
                "mtd_pct": st.column_config.NumberColumn(f"MTD ({base})", format="percent"),
                "delta": st.column_config.NumberColumn("Delta", format="%.2f"),
                "iv": st.column_config.NumberColumn("Implied vol", format="percent"),
                "dexp_k": txt(f"Delta exp. ({sym}k)") if txt else st.column_config.NumberColumn(f"Delta exp. ({sym}k)", format="%.0f"),
                "theta_b": txt(f"Theta/day ({sym})") if txt else st.column_config.NumberColumn(f"Theta/day ({sym})", format="%.0f"),
                "price_source": "Price source",
            })

        st.subheader("Payoff at expiry")
        for und, grp_u in live.groupby("underlying"):
            spot = float(grp_u["spot"].dropna().iloc[0]) if grp_u["spot"].notna().any() else None
            if not spot:
                continue
            lo, hi = spot * 0.7, spot * 1.3
            xs = [lo + (hi - lo) * i / 200 for i in range(201)]
            fig = go.Figure()
            for exp, grp in grp_u.groupby("expiry"):
                legs = [(r.opt_type == "Call", float(r.strike), float(r.units or 0) * float(r.fx_to_base or 0))
                        for r in grp.itertuples()]
                ys = [sum((max(x - k, 0) if call else max(k - x, 0)) * w for call, k, w in legs) / 1000 for x in xs]
                fig.add_trace(go.Scatter(x=[x / spot - 1 for x in xs], y=ys, mode="lines", name=f"{exp:%b %Y}"))
            fig.add_vline(x=0, line_dash="dot", annotation_text="today", annotation_position="top")
            fig.update_xaxes(title=f"{und} move from today", tickformat="+.0%")
            fig.update_yaxes(title=f"Payoff ({sym}k)" if SHOW else "Payoff", showticklabels=SHOW, tickformat=",.0f")
            fig.update_layout(height=380, margin=dict(t=30, b=0), separators=".'", legend=dict(orientation="h", y=1.1),
                              title=und)
            st.plotly_chart(fig)
        st.caption("Value of each expiry's legs at expiry for a given level of the underlying (excludes premium paid). "
                   "Prices: Yahoo mid when quoted, else Black-Scholes with the volatility implied by your statement.")

# ======================= ILLIQUID HOLDINGS =======================
if _tab == 'Illiquid holdings':
    il = il_all
    liquid_total = df["market_value"].sum() if not df.empty else 0.0
    if il.empty:
        st.info("No illiquid holdings yet. Add them on the **Other holdings** page.")
    else:
        net = il["net"].sum()
        wealth = liquid_total + net
        c = st.columns(5)
        c[0].metric("Illiquid", money(net), pct(net / wealth).lstrip("+") + " of net worth" if wealth else None,
                    delta_color="off", help="Latest valuations you entered on Other holdings.")
        c[1].metric("Liquid holdings", money(liquid_total))
        c[2].metric("Net worth", money(wealth))
        c[3].metric("Paid in", money(il["paid_in_base"].sum()), help="From payments and manual entries.")
        c[4].metric("Distributions", money(il["distributions_base"].sum()))
        stale = il[il["stale"]]
        if not stale.empty:
            st.caption(f"⚠️ {len(stale)} holding(s) have no valuation date or one older than "
                       f"{dashframe.STALE_DAYS} days: " + ", ".join(stale["name"]) + ".")
        g = st.columns(2)
        agg = il.groupby("category")["net"].sum().reset_index()
        agg = agg[agg["net"] > 0]
        if not agg.empty:
            agg["net_k"] = agg["net"] / 1000
            fig = px.pie(agg, names="category", values="net_k", title="By category", hole=0.55)
            fig.update_traces(textinfo="percent", hovertemplate="%{label}<br>"
                              + (sym + "%{value:,.0f}k" if SHOW else "%{percent}") + "<extra></extra>")
            fig.update_layout(height=320, margin=dict(t=40, b=0, l=0, r=0), separators=".'")
            g[0].plotly_chart(fig)
        split = pd.DataFrame({"part": ["Liquid", "Illiquid"], "v": [liquid_total / 1000, max(net, 0) / 1000]})
        fig = px.pie(split, names="part", values="v", title="Liquid vs illiquid", hole=0.55)
        fig.update_traces(textinfo="percent", hovertemplate="%{label}<br>"
                          + (sym + "%{value:,.0f}k" if SHOW else "%{percent}") + "<extra></extra>")
        fig.update_layout(height=320, margin=dict(t=40, b=0, l=0, r=0), separators=".'")
        g[1].plotly_chart(fig)

        st.subheader("Positions")
        v = il.sort_values(["category", "net"], ascending=[True, False]).copy()
        v["net_k"] = v["net"] / 1000
        v["paid_k"] = v["paid_in_base"] / 1000
        v["dist_k"] = v["distributions_base"] / 1000
        v = v[["category", "name", "account", "tax_scheme", "currency", "net_k", "weight", "paid_k", "dist_k", "tvpi",
               "dpi", "valuation_date", "notes"]]
        txt = (lambda label: st.column_config.TextColumn(label)) if not SHOW else None
        num_k = lambda label: txt(label) if txt else st.column_config.NumberColumn(label, format="%.0f")  # noqa: E731
        st.dataframe(
            mask_cols(v, ["net_k", "paid_k", "dist_k"]), hide_index=True, width="stretch",
            column_config={
                "category": "Category", "name": "Name", "account": "Account", "tax_scheme": "Tax", "currency": "Ccy",
                "net_k": num_k(f"Value ({sym}k)"), "paid_k": num_k(f"Paid in ({sym}k)"),
                "dist_k": num_k(f"Distributions ({sym}k)"),
                "weight": st.column_config.NumberColumn("Share of illiquid", format="percent"),
                "tvpi": st.column_config.NumberColumn("TVPI", format="%.2fx", help="(Value + distributions) ÷ paid-in"),
                "dpi": st.column_config.NumberColumn("DPI", format="%.2fx", help="Distributions ÷ paid-in"),
                "valuation_date": st.column_config.DateColumn("Valued on", format="D MMM YYYY"),
                "notes": "Notes",
            })
        st.caption("Paid in and distributions count payments in the holding's own currency. Categories are guessed "
                   "from the name and account (EIS/SEIS/VCT = Venture).")
    st.subheader("Currency & marks")
    st.caption("Pick each holding's currency and revalue it: type a **value**, or set a **mark** as a multiple of its "
               "cost. Commitment funds are marked on the **Private funds** page.")
    from core import marks_ui  # noqa: E402
    marks_ui.editor(eng, "dash_marks_ed", only_ids=set(manual["id"]) if "id" in manual else None)
    c_ = st.columns(2)
    c_[0].page_link("views/funds.py", label="Private funds (commitments)", icon="🏛️")
    c_[1].page_link("views/manual.py", label="All other holdings", icon="🏠")

# ======================= HOLDINGS (data) =======================
if _tab == 'Holdings':
    st.markdown("Holdings come from your imported statements. Add or correct them on these pages:")
    c = st.columns(5)
    c[0].page_link("views/import_statement.py", label="Import statement", icon="📥")
    c[1].page_link("views/accounts.py", label="Accounts", icon="🏦")
    c[2].page_link("views/mapping.py", label="Mapping & overrides", icon="🔗")
    c[3].page_link("views/lots.py", label="Opening lots", icon="📜")
    c[4].page_link("views/manual.py", label="Other holdings", icon="🏠")
    st.markdown("#### By account")
    parts = [x[["bank", "account", "value", "day_change"]] for x in (vp, vc) if x is not None and not x.empty]
    total_all = sum(x["value"].sum() for x in (vp, vc) if x is not None and not x.empty)
    by_bank = (pd.concat(parts).assign(account=lambda d: d["account"].fillna(""))
               .groupby(["bank", "account"], as_index=False).sum().sort_values("value", ascending=False))
    by_bank["share"] = by_bank["value"] / total_all if total_all else 0
    hist = db.list_imports(eng)
    last_stmt = (pd.to_datetime(hist["period_end"]).groupby(hist["account_name"]).max().dt.date.to_dict()
                 if not hist.empty else {})
    _tx_dates = _tx_all[["trade_date", "account_name"]] if not _tx_all.empty else _tx_all
    last_tx = (pd.to_datetime(_tx_dates["trade_date"]).groupby(_tx_dates["account_name"]).max().dt.date.to_dict()
               if not _tx_dates.empty else {})
    if not vc.empty:
        for a_, g in vc[vc["bank"] == "Other"].groupby("account"):
            d_ = pd.to_datetime(g["as_of"], errors="coerce").max()
            if pd.notna(d_):
                last_stmt[a_] = d_.date()
    by_bank["latest statement"] = by_bank["account"].map(last_stmt)
    by_bank["last transaction"] = by_bank["account"].map(last_tx)
    today_d = pd.Timestamp.today().normalize()
    by_bank["days since"] = by_bank["latest statement"].map(
        lambda d: (today_d - pd.Timestamp(d)).days if isinstance(d, dt.date) else None)
    shown = by_bank.rename(columns={"day_change": "today"})
    if not SHOW:
        shown = mask_cols(shown, ["value", "today"])
    table(shown, whole=("value", "today", "days since") if SHOW else ("days since",), pct=("share",), keep=("days since",),
          pl=("today",) if SHOW else (),
          column_config={"latest statement": st.column_config.DateColumn(format="DD MMM YYYY"),
                         "last transaction": st.column_config.DateColumn(format="DD MMM YYYY")})
    st.caption("Latest statement = end date of the newest statement imported for the account (for other holdings, "
               "the latest valuation date).")
    tx = _tx_all
    if not tx.empty and SHOW:
        with st.expander("Realised P&L (from statement transactions)"):
            r = tx.dropna(subset=["realized_pnl"])
            r = r[r.realized_pnl != 0]
            if r.empty:
                st.caption("No realised P&L in imported transactions.")
            else:
                table(r.groupby(["bank", "currency"], as_index=False)["realized_pnl"].sum(), pl=("realized_pnl",))
                st.caption("In each trade's currency, as reported by the bank.")

# ======================= NET WORTH (first tab; rendered last so all parts are computed) =======================
CLASS_ORDER = ["Cash", "Cash equivalent", "Stock", "ETF", "Fund", "Bond", "Crypto", "Option", "Other", "Loan"]
if _tab == 'Net worth':
    liq = df if not df.empty else pd.DataFrame(columns=["asset_class", "market_value", "quote_ccy"])
    ilq = il_all if not il_all.empty else pd.DataFrame(columns=["category", "net", "currency"])
    liquid_total = liq["market_value"].sum()
    illiquid_total = ilq["net"].sum()
    nw = liquid_total + illiquid_total
    cash_total = liq.loc[liq["asset_class"].isin(["Cash", "Cash equivalent"]), "market_value"].sum()
    share = lambda x: (pct(x / nw).lstrip("+") + " of net worth") if nw else None  # noqa: E731
    c = st.columns(5)
    c[0].metric("Net worth", money(nw))
    c[1].metric("Liquid holdings", money(liquid_total), share(liquid_total), delta_color="off")
    c[2].metric("Illiquid holdings", money(illiquid_total), share(illiquid_total), delta_color="off")
    c[3].metric("of which cash & equivalents", money(cash_total), share(cash_total), delta_color="off")
    if not df.empty:
        c[4].metric("Liquid: today / MTD", pct(liquid_day_pct), f"{pct(liquid_mtd_pct)} month to date",
                    help="Performance of the liquid holdings. Illiquid holdings move only when you update a valuation.")
        c[4].caption(f"of which FX: {pct(liquid_day_fx_pct)} today, {pct(liquid_mtd_fx_pct)} MTD")
    if period:
        c = st.columns(5)
        period_metrics(c[:2], 1, "Net worth: ")
        period_metrics(c[2:4], 0, "Liquid: ")
        with c[4]:
            period_note()
        period_breakdown(("net_worth", "liquid"))
        period_by_account()
    if not df.empty:
        monthly_section("net_worth")

    if not df.empty:
        with st.container(border=True):
            st.markdown("##### Market commentary")
            from core.commentary import wires_markdown  # noqa: E402
            hk = _hk
            with st.spinner("Writing market commentary…"):
                try:
                    mk_, wires, (narrative, nsrc, nerr) = _commentary.result()
                except Exception:                   # fetch again here, where any error shows as before
                    mk_, wires, (narrative, nsrc, nerr) = (market.fetch_market_snapshot(), wire_summaries(hk),
                                                           written_commentary(hk))
            if wires:
                st.markdown(f"**From the wires** · as at {hk[-5:]} UK time\n\n" + wires_markdown(wires))
            if narrative:
                st.markdown("**What's happening in markets**" + ("" if wires else f" · as at {hk[-5:]} UK time"))
                for para in narrative:
                    st.markdown(para)
            drivers = market_drivers(mk_) if mk_ else []
            if drivers:
                st.markdown("**Main market drivers**\n\n" + "\n".join(drivers))
            st.markdown("**Your portfolio**")
            for para in portfolio_commentary(df, liquid_day_pct, liquid_mtd_pct):
                st.markdown(para.replace("$", "\\$"))
            who = "Written by Claude (Anthropic)" if nsrc == "claude" else "Written automatically"
            st.caption("Wire summaries from the public FT, WSJ, Bloomberg, CNBC and Investing.com feeds. "
                       f"{who} from Yahoo Finance prices and Google News headlines, rebuilt each full hour (last: {hk} "
                       "UK time). Only market data is ever sent to Claude, never your holdings. Not investment advice."
                       + (f" Claude was unavailable ({nerr}), so the automatic version is shown." if nerr else ""))

    rows = []
    for cls, v in liq.groupby("asset_class")["market_value"].sum().items():
        rows.append({"group": "Liquid", "part": cls, "value": v})
    for cat, v in ilq.groupby("category")["net"].sum().items():
        rows.append({"group": "Illiquid", "part": cat, "value": v})
    comp = pd.DataFrame(rows)
    if not comp.empty:
        comp["order"] = comp.apply(lambda r: (0 if r.group == "Liquid" else 1,
                                              CLASS_ORDER.index(r.part) if r.part in CLASS_ORDER else 99, -r.value),
                                   axis=1)
        comp = comp.sort_values("order").drop(columns="order")
        comp["share"] = comp["value"] / nw if nw else 0.0
        g = st.columns([3, 2])
        tm = comp[comp["value"] > 0].assign(value_k=lambda d: d["value"] / 1000)
        fig = px.treemap(tm, path=[px.Constant("Net worth"), "group", "part"], values="value_k", title="What you own")
        fig.update_traces(texttemplate="%{label}<br>%{percentRoot:.1%}",
                          hovertemplate="%{label}<br>" + (sym + "%{value:,.0f}k · " if SHOW else "")
                          + "%{percentRoot:.1%}<extra></extra>")
        fig.update_layout(height=380, margin=dict(t=40, b=0, l=0, r=0), separators=".'")
        g[0].plotly_chart(fig)
        view = comp.assign(value_k=comp["value"] / 1000)[["group", "part", "value_k", "share"]]
        g[1].dataframe(
            mask_cols(view, ["value_k"]), hide_index=True, width="stretch", height=380,
            column_config={"group": "", "part": "Asset type",
                           "value_k": st.column_config.TextColumn(f"Value ({sym}k)") if not SHOW
                           else st.column_config.NumberColumn(f"Value ({sym}k)", format="%.0f"),
                           "share": st.column_config.ProgressColumn("Share", format="percent", min_value=0,
                                                                    max_value=float(max(comp["share"].max(), 0.01)))})
        ccy = pd.concat([liq[["quote_ccy", "market_value"]].rename(columns={"quote_ccy": "ccy", "market_value": "v"}),
                         ilq[["currency", "net"]].rename(columns={"currency": "ccy", "net": "v"})])
        ccy = ccy.groupby("ccy")["v"].sum().reset_index()
        ccy = ccy[ccy["v"] > 0].assign(v_k=lambda d: d["v"] / 1000)
        if not ccy.empty:
            fig = px.pie(ccy, names="ccy", values="v_k", title="Net worth by currency", hole=0.55)
            fig.update_traces(textinfo="percent+label", hovertemplate="%{label}<br>"
                              + (sym + "%{value:,.0f}k" if SHOW else "%{percent}") + "<extra></extra>")
            fig.update_layout(height=320, margin=dict(t=40, b=0, l=0, r=0), separators=".'", showlegend=False)
            st.plotly_chart(fig)

_lap("rest of page")
if _DEBUG:
    _S1, prev = db.cache_stats(), _T0
    parts = []
    for name, t in _laps:
        parts.append(f"{name} {t - prev:.2f}s")
        prev = t
    st.caption(f"debug · total {_time.perf_counter() - _T0:.2f}s · " + " · ".join(parts)
               + f" · data version {_V0}→{db.data_version()} · reads from the database {_S1['misses'] - _S0['misses']}"
               + f", from memory {_S1['hits'] - _S0['hits']} · last writes: {' | '.join(_S1['writes']) or 'none'}")
