from datetime import date, timedelta

import pandas as pd

from core import dashframe


def test_classify():
    c = dashframe.classify
    assert c("", "Acme Widgets", "ACME", {"quoteType": "EQUITY"}, False, False) == "Stock"
    assert c("", "Some ETF", "XYZ.L", {"quoteType": "ETF"}, False, False) == "ETF"
    assert c("", "Example Ultrashort Bond UCITS ETF", "ULTR.L", {"quoteType": "ETF"}, False, False) == "Cash equivalent"
    assert c("Stocks", "Unmapped Co", None, {}, False, False) == "Stock"
    assert c("", "Treasury 1% 2030", None, {}, False, True) == "Bond"
    assert c("", "BTP 3% 01/08/2029", None, {}, False, False) == "Bond"
    assert c("", "anything", None, {}, True, False) == "Option"
    assert c("", "Mystery Holding", None, {}, False, False) == "Other"


def _vp():
    return pd.DataFrame([dict(
        bank="BankA", account="Main", instrument_key="ACME", symbol="ACME", description="Acme Widgets",
        asset_class="", ticker="ACME", price_source="live", currency="USD", quantity=10.0, price=110.0,
        value=1000.0, day_change=20.0, day_pct=0.01, mtd_change=50.0, cost=800.0, unrealised=200.0,
        cost_overridden=False, as_of=date(2026, 1, 1), price_as_of=date(2026, 1, 2), stale=False, pricing="",
        units=10.0, fx_now=0.9, value_prev=980.0, value_m0=950.0, day_fx=5.0, mtd_fx=10.0, mtd_pct_local=0.04,
        price_m0=105.0)])


def test_build_splits_price_and_fx():
    md = {"ACME": {"info": {"quoteType": "EQUITY", "trailingPE": 20.0, "targetMeanPrice": 132.0, "sector": "Tech"}}}
    df = dashframe.build(_vp(), pd.DataFrame(), md, {}, set())
    r = df.iloc[0]
    assert r["asset_class"] == "Stock" and r["sector"] == "Tech"
    assert abs(r["day_price"] - 15.0) < 1e-9          # 20 change, 5 of it currency
    assert abs(r["mtd_pct"] - 50 / 950) < 1e-9
    assert abs(r["upside"] - 0.2) < 1e-9               # 132 / 110 - 1
    assert abs(r["unrealized_pct"] - 0.25) < 1e-9
    assert abs(r["cost_basis"] - 800 / 0.9 / 10) < 1e-9


def test_option_greeks_present():
    vp = _vp().assign(instrument_key="Saxo:OPT:SPX:2027-06-18:5000:P", ticker="", units=100.0, quantity=1.0)
    marks = {"Saxo:OPT:SPX:2027-06-18:5000:P": {"inputs": {"spot": 5500.0, "vol": 0.2, "rate": 0.04, "div_yield": 0.01,
                                                       "T_years": 0.5}}}
    df = dashframe.build(vp, pd.DataFrame(), {}, marks, set())
    r = df.iloc[0]
    assert r["asset_class"] == "Option"
    assert r["delta"] < 0 and r["theta_day"] < 0 and r["vega"] > 0


def test_illiquid_paid_in_and_multiples():
    manual = pd.DataFrame([
        dict(kind="illiquid", label="Example Feeder SCSp", holder="Funds", currency="USD", value=150.0,
             cost_basis=100.0, valued_on=date.today() - timedelta(days=10), notes="", active=True, tax_scheme=None),
        dict(kind="illiquid", label="Startup Ltd", holder="Private", currency="GBP", value=50.0, cost_basis=40.0,
             valued_on=None, notes="", active=True, tax_scheme="EIS"),
        dict(kind="cash", label="Cash elsewhere", holder="Bank", currency="EUR", value=10.0, cost_basis=None,
             valued_on=None, notes="", active=True, tax_scheme=None),
    ])
    flows = pd.DataFrame([dict(label="example feeder  scsp", currency="USD", amount=-100.0),
                          dict(label="Example Feeder SCSp", currency="USD", amount=20.0)])
    il = dashframe.illiquid(manual, flows, {"USD": 0.9, "GBP": 1.15})
    assert list(il["name"]) == ["Example Feeder SCSp", "Startup Ltd"]
    f = il.iloc[0]
    assert f["category"] == "Private equity" and f["paid_in"] == 100.0 and f["distributions"] == 20.0
    assert abs(f["tvpi"] - 1.7) < 1e-9 and abs(f["dpi"] - 0.2) < 1e-9 and not f["stale"]
    s = il.iloc[1]
    assert s["category"] == "Venture" and s["paid_in"] == 40.0 and s["stale"]
