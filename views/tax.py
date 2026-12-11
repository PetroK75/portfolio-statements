"""UK tax-year view: capital gains (HMRC share matching), options and income, in GBP."""
from __future__ import annotations

import io

import pandas as pd
import streamlit as st

from core import db, prices
from core.payments import COMMISSION, payments_with_defaults
from core.ui import amt, mask_frame, mask_note, shown
from core.state import engine
from core.tax_report import (BUCKETS, build, buckets_pivot, disposals_table, matching_table, pool_table,
                              proceeds_table, tax_years, workbook, year_buckets, year_end)

GREEN, RED = "#2da44e", "#e5534b"
MONEY = ("proceeds (ccy)", "proceeds £", "allowable cost £", "gain/loss £", "net proceeds (ccy)", "net proceeds £",
         "cost (ccy)", "cost £", "pool cost £", "amount_ccy", "amount (ccy)", "gbp", "£", "open cash (ccy)",
         "open cash £", "close cash (ccy)", "close cash £", "cash so far £", "GBP")
RATES = ("rate GBP/ccy", "fx", "average £/share", "open rate", "close rate")
PL = ("gain/loss £", "gbp", "£", "GBP")


def gbp(x: float) -> str:
    return amt(f"£{x:,.0f}" if x >= 0 else f"−£{abs(x):,.0f}")


QTY = ("quantity", "pool quantity")
RENAME = {"amount_ccy": "amount (ccy)", "fx": "rate GBP/ccy", "gbp": "£"}


def _num(s) -> bool:
    return pd.api.types.is_numeric_dtype(s)


def rows_height(n: int) -> int:
    """Exact height for n rows plus the header (no empty filler row)."""
    return 35 * (n + 1) + 3


def _qty(v):
    if not isinstance(v, (int, float)) or pd.isna(v):
        return ""
    return f"{v:,.6f}".rstrip("0").rstrip(".")


def show(df: pd.DataFrame, height: int = None):
    """Table with £ thousands separators, 6-dp rates, tidy quantities and gains green / losses red."""
    if df is None or df.empty:
        return
    df = df.rename(columns=RENAME)
    if not shown():                 # amounts and quantities hidden; rates and per-share prices stay
        df = mask_frame(df, keep=[c for c in df.columns if c in RATES])
    money = [c for c in df.columns if c in MONEY]
    rates = [c for c in df.columns if c in RATES]
    qty = [c for c in df.columns if c in QTY]
    pl = [c for c in df.columns if c in PL]
    sty = df.style.format({**{c: "{:,.2f}" for c in money if _num(df[c])}, **{c: "{:.6f}" for c in rates},
                           **{c: _qty for c in qty if _num(df[c])}}, na_rep="")
    if pl and shown():
        sty = sty.map(lambda v: f"color: {GREEN}" if isinstance(v, (int, float)) and v > 0
                      else (f"color: {RED}" if isinstance(v, (int, float)) and v < 0 else ""), subset=pl)
    st.dataframe(sty, hide_index=True, width="stretch", height=height or min(rows_height(len(df)), 420))


eng = engine()
pos = db.current_positions(eng)
tx = db.all_transactions(eng)
lots = db.read_table(eng, db.opening_lots)
wrappers = db.account_wrappers(eng)

# ------------------------------------------------------------------ compute
rep, years = None, []
if not (tx.empty and lots.empty):
    from core.lots import currencies as lot_ccys
    ccys = tuple(sorted((set(tx.get("currency", pd.Series(dtype=str)).dropna()) | lot_ccys(lots)) - {"GBP"}))
    first = pd.to_datetime(tx["trade_date"]).min() if not tx.empty else pd.Timestamp("2017-01-01")
    if not lots.empty:
        first = min(first, pd.to_datetime(lots["lot_date"]).min())
    rates = prices.gbp_rates(ccys, (first - pd.Timedelta(days=10)).strftime("%Y-%m-%d")) if ccys else {}
    pays = payments_with_defaults(eng)
    comm = pays[pays["category"] == COMMISSION] if not pays.empty else pays
    cc = set(comm["currency"].dropna()) - {"GBP"} - set(ccys) if not comm.empty else set()
    if cc:
        ccys = tuple(sorted(set(ccys) | cc))
        rates = prices.gbp_rates(ccys, (first - pd.Timedelta(days=10)).strftime("%Y-%m-%d"))
    # the calculation only changes when data does (db.data_version): keep the result until then
    _key = (db.data_version(), id(eng), tuple(sorted(ccys)))
    _memo = st.session_state.get("_tax_memo")
    if _memo and _memo[0] == _key:
        rep = _memo[1]
    else:
        rep = build(tx, pos, lots, wrappers, rates, commissions=comm)
        st.session_state["_tax_memo"] = (_key, rep)
    years = tax_years(rep)

st.title("Tax (UK)")
st.caption("Working figures for Self Assessment, by UK tax year (6 April – 5 April), in GBP at each transaction "
           "date's rate. Not tax advice — check them with your adviser.")
if rep is None or not years:
    st.info("Nothing taxable yet. Import statements first.")
else:
    if rep.notes:
        with st.expander(f"⚠️  Things to check ({len(rep.notes)})"):
            st.markdown("\n".join(f"- {mask_note(n)}" for n in rep.notes))

    # ------------------------------------------------------------- 1. all years
    st.subheader("All tax years")
    pv = buckets_pivot(rep).reset_index()
    pv.columns = ["section", "bucket"] + list(pv.columns[2:])
    ycols = [c for c in pv.columns if c not in ("section", "bucket")]
    pv.loc[pv["section"].duplicated(), "section"] = ""          # show each section name once
    if not shown():
        pv = mask_frame(pv, ycols)
    bold = {"Net gain / loss for the year", "Net chargeable gain (before annual exempt amount)"}
    sty = (pv.style.format({c: (lambda v: v if isinstance(v, str) else
                                ("–" if abs(v) < 0.005 else (f"{v:,.0f}" if v >= 0 else f"({abs(v):,.0f})")))
                            for c in ycols})
           .map(lambda v: f"color: {RED}" if isinstance(v, (int, float)) and v < -0.005 else "", subset=ycols)
           .apply(lambda r: ["font-weight: 700" if r["bucket"] in bold else "" for _ in r], axis=1))
    st.dataframe(sty, hide_index=True, width="stretch", height=rows_height(len(pv)),
                 column_config={"section": st.column_config.TextColumn("", width="small"),
                                "bucket": st.column_config.TextColumn("all figures in £", width="large")})
    st.caption("Negative amounts in brackets. Losses carry forward against later net gains; the annual exempt "
               "amount is not deducted.")

    # ------------------------------------------------------------- 2. one year
    st.divider()
    h1, h2 = st.columns([3, 2], vertical_alignment="bottom")
    with h1:
        st.subheader("Tax year")
        year = st.pills("Tax year", list(reversed(years)), default=years[-1], selection_mode="single",
                        label_visibility="collapsed") or years[-1]
    if shown():
        h2.download_button(f"⬇  Excel workings {year}", workbook(rep, year), file_name=f"tax_{year.replace('/', '-')}.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", type="primary",
                           width="stretch")
    b = year_buckets(rep, year)
    with st.container(border=True):
        a1, a2, a3, a4 = st.columns(4)
        a1.metric("Net chargeable gain", gbp(b["Net chargeable gain (before annual exempt amount)"]),
                  help="After losses, before the annual exempt amount.")
        a2.metric("Gains", gbp(b["Shares – gains"] + b["Options – gains"]))
        a3.metric("Losses", gbp(b["Shares – losses"] + b["Options – losses"] + b["Commissions (from Payments)"]),
                  help=f"Includes commissions from Payments: {gbp(b['Commissions (from Payments)'])}")
        a4.metric("Losses carried forward", gbp(b["Losses carried forward"]),
                  help=f"Brought forward: {gbp(b['Losses brought forward'])}; used: {gbp(b['Losses used'])}")
        i1, i2, i3, i4 = st.columns(4)
        i1.metric("Dividends (gross)", gbp(b["Dividends (gross)"]))
        i2.metric("Foreign tax withheld", gbp(b["Foreign tax withheld"]),
                  help="May be claimable as foreign tax credit relief.")
        i3.metric("Interest received", gbp(b["Interest received"]))
        i4.metric("Interest paid", gbp(b["Interest paid"]))

    # ------------------------------------------------------------- 3. bucket breakdowns
    inc = rep.income[rep.income["tax_year"] == year].drop(columns=["tax_year"]).sort_values("date")

    def income_section(title: str, kind: str):
        items = inc[inc["kind"] == kind].drop(columns=["kind"])
        st.markdown(f"##### {title}  ·  {gbp(items['gbp'].sum()) if not items.empty else '£0'}")
        if items.empty:
            st.caption("None in this tax year.")
        else:
            show(items)

    st.markdown("#### Breakdown")
    dt = disposals_table(rep, year)
    st.markdown(f"##### Shares – disposals  ·  net {gbp(b['Shares – gains'] + b['Shares – losses'])}")
    if dt.empty:
        st.caption("No share disposals in this tax year.")
    else:
        show(dt)
        with st.expander("Proceeds, sale by sale"):
            st.caption("Net of dealing costs, converted at the GBP rate on the sale date.")
            show(proceeds_table(rep, year))
        with st.expander("Allowable cost: how each sale was matched"):
            st.caption("Same-day and 30-day matches show the acquisitions used (original currency, rate on the "
                       "purchase date, GBP). Section 104 matches use the pool's average cost at the time.")
            show(matching_table(rep, year))
        with st.expander("Section 104 pool history"):
            sold = sorted({d_.security for d_ in rep.disposals if d_.tax_year == year},
                          key=lambda k: str(rep.names.get(k, k)))
            pick = st.selectbox("Security", sold, format_func=lambda k: str(rep.names.get(k, k)))
            show(pool_table(rep, pick, year_end(year)))

    oc = rep.option_closes
    oc_y = oc[oc["tax_year"] == year].drop(columns=["tax_year"]) if not oc.empty else pd.DataFrame()
    st.markdown(f"##### Options – closed positions  ·  net {gbp(b['Options – gains'] + b['Options – losses'])}")
    if oc_y.empty:
        st.caption("No option positions closed in this tax year.")
    else:
        show(oc_y)
    oy = rep.options[rep.options["tax_year"] == year].drop(columns=["tax_year"]) if not rep.options.empty \
        else pd.DataFrame()
    if not oy.empty:
        with st.expander("Option cash flows this tax year"):
            show(oy.sort_values("date"))
    if not rep.options_open.empty:
        with st.expander(f"Options still open ({len(rep.options_open)}) — not taxed until closed"):
            show(rep.options_open)

    cm = rep.commissions[rep.commissions["tax_year"] == year].drop(columns=["tax_year"]) \
        if not rep.commissions.empty else pd.DataFrame()
    st.markdown(f"##### Commissions (from Payments)  ·  {gbp(b['Commissions (from Payments)'])}")
    if cm.empty:
        st.caption("None in this tax year. Payments you categorise 'commission' on the Payments page are set "
                   "against capital gains in the tax year they were paid.")
    else:
        show(cm.sort_values("date"))

    income_section("Dividends (gross)", "Dividends")
    income_section("Foreign tax withheld", "Foreign tax withheld")
    income_section("Interest received", "Interest received")
    income_section("Interest paid", "Interest paid")

    with st.expander("ⓘ  How the figures are worked out"):
        st.markdown(
            "- **Shares:** each sale is matched in HMRC's order — same-day purchases, then purchases in the next "
            "30 days, then the Section 104 pool at average cost. Dealing costs are added to cost and taken off "
            "proceeds. Moves between your own accounts are not sales; renames, exchanges and splits keep the "
            "original cost; rights, stock dividends and spin-offs start at nil cost (spin-offs flagged).\n"
            "- **Options:** opening and closing trades matched per contract (first in, first out); the net cash "
            "is the gain or loss on the day the position closes (your chosen treatment).\n"
            "- **Crypto staking:** zero-cost acquisitions taxed on disposal (your chosen treatment).\n"
            "- **Commissions:** payments you categorise 'commission' on the Payments page are deducted from "
            "capital gains in the tax year paid (your chosen treatment; HMRC allows costs that are incidental to "
            "buying or selling a specific asset).\n"
            "- **Private holdings** on the Other holdings page (funds, loans, EIS/SEIS companies) aren't in these "
            "figures; holdings marked EIS, SEIS, VCT or exempt there are relieved by their scheme.\n"
            "- **Dividends** are gross; tax withheld abroad is shown separately. Each amount uses the GBP rate on "
            "its own date.")

    with st.expander("Section 104 pools today"):
        pools = pd.DataFrame([{"security": rep.names.get(k, k), "quantity": q, "pool cost £": c,
                               "average £/share": c / q if q else None}
                              for k, (q, c) in rep.pools.items() if abs(q) > 1e-9])
        show(pools.sort_values("security") if not pools.empty else pools)

# ------------------------------------------------------------------ settings
with st.expander("⚙️  Accounts and opening lots"):
    st.markdown("##### Accounts")
    st.caption("ISA, SIPP and other exempt accounts are left out of the tax figures. Set each account's "
               "treatment (and its name) on the **Accounts** page.")
    if not wrappers.empty:
        show(wrappers[["account_name", "wrapper"]].rename(columns={"account_name": "account",
                                                                   "wrapper": "treatment"}))

    st.markdown("##### Opening lots")
    st.caption("Costs of holdings brought in from elsewhere are kept on the **Opening lots** page.")
    if not lots.empty:
        show(lots.reindex(columns=["description", "lot_date", "quantity", "currency", "cost_ccy", "gbp_cost", "basis"])
             .rename(columns={"cost_ccy": "cost (ccy)", "gbp_cost": "fixed GBP"}).sort_values("lot_date"))
