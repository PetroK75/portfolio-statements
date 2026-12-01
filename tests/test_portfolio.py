import pytest
import numpy as np
import pandas as pd

from core.portfolio import value_cash, value_positions

IDX = pd.to_datetime(["2026-10-30", "2026-11-25", "2026-11-26"])


def _pos():
    return pd.DataFrame([
        dict(bank="IBKR", account_ref="U0", account_id=1, instrument_key="DE0005933931", symbol="EXS1",
             description="DAX", asset_class="Stocks", currency="EUR", quantity=100, multiplier=1,
             cost_basis=15000, close_price=170, market_value=17000, as_of="2026-09-30"),
        dict(bank="HL", account_ref="X", account_id=2, instrument_key="IE00B3F81R35", symbol="SLXX",
             description="Corp bond", asset_class="ETF", currency="GBP", quantity=10, multiplier=1,
             cost_basis=1000, close_price=100, market_value=1000, as_of="2026-09-30"),
        dict(bank="IBKR", account_ref="U0", account_id=1, instrument_key="IBKR:SPX P", symbol="SPX P",
             description="opt", asset_class="Options", currency="USD", quantity=-2, multiplier=100,
             cost_basis=0, close_price=40, market_value=-8000, as_of="2026-09-30"),
    ])


def test_live_statement_pence_fx_and_override():
    tmap = pd.DataFrame(dict(instrument_key=["DE0005933931", "IE00B3F81R35"],
                             yahoo_ticker=["EXS1.DE", "SLXX.L"], price_divisor=[1.0, 1.0]))
    ovr = pd.DataFrame(dict(id=[1], account_id=[np.nan], instrument_key=["IBKR:SPX P"],
                            field=["cost_basis"], value=[-5000.0], active=[1]))
    closes = pd.DataFrame({
        "EXS1.DE": [160, 175, 180],
        "SLXX.L": [11000, 11500, 12000],     # pence
        "GBPEUR=X": [1.15, 1.20, 1.20],
        "USDEUR=X": [0.90, 0.92, 0.92],
    }, index=IDX)
    v = value_positions(_pos(), tmap, ovr, "EUR", closes, {"EXS1.DE": "EUR", "SLXX.L": "GBp"},
                        today=pd.Timestamp("2026-11-27")).set_index("symbol")
    assert v.loc["EXS1", "value"] == 18000 and v.loc["EXS1", "day_change"] == 500
    assert v.loc["EXS1", "mtd_change"] == 2000 and v.loc["EXS1", "unrealised"] == 3000
    assert np.isclose(v.loc["SLXX", "value"], 10 * 120 * 1.20)          # pence → GBP → EUR
    assert v.loc["SPX P", "price_source"] == "statement"
    assert np.isclose(v.loc["SPX P", "value"], -8000 * 0.92)
    assert v.loc["SPX P", "cost_overridden"] and np.isclose(v.loc["SPX P", "cost"], -5000 * 0.92)


def test_cash_and_manual():
    closes = pd.DataFrame({"USDGBP=X": [0.78, 0.79, 0.80]}, index=IDX)
    cash = pd.DataFrame([dict(bank="IBKR", account_ref="U0", currency="USD", amount=1000, as_of="2026-09-30")])
    manual = pd.DataFrame([dict(kind="illiquid", label="Flat", holder="", currency="GBP", value=200000,
                                cost_basis=150000, valued_on=None, active=1)])
    v = value_cash(cash, manual, "GBP", closes)
    assert np.isclose(v["value"].sum(), 800 + 200000)
    assert np.isclose(v["day_change"].sum(), 1000 * 0.01)


def test_value_only_position_scaled_by_price_change():
    """Saxo-style holding: value but no quantity. Live value = statement value × price change since as_of."""
    pos = pd.DataFrame([dict(bank="Saxo", account_ref="1", account_id=3, instrument_key="Saxo:101",
                             symbol="EXS1:xetr", description="DAX", asset_class="Etf", currency="EUR",
                             quantity=None, multiplier=1, cost_basis=15010, close_price=None,
                             market_value=15500, as_of="2026-10-30")])
    tmap = pd.DataFrame(dict(instrument_key=["Saxo:101"], yahoo_ticker=["EXS1.DE"], price_divisor=[1.0]))
    closes = pd.DataFrame({"EXS1.DE": [155.0, 165.0, 170.5]}, index=IDX)   # 30 Oct close = 155
    v = value_positions(pos, tmap, pd.DataFrame(), "EUR", closes, {"EXS1.DE": "EUR"}).iloc[0]
    assert v.price_source == "live"
    assert np.isclose(v.value, 15500 * 170.5 / 155)
    assert np.isclose(v.day_change, 15500 * (170.5 - 165) / 155)
    assert np.isclose(v.unrealised, v.value - 15010)


def test_value_only_unmapped_uses_statement_value():
    pos = pd.DataFrame([dict(bank="Saxo", account_ref="1", account_id=3, instrument_key="Saxo:303",
                             symbol="SPXW:xcbf", description="opt", asset_class="StockIndexOption",
                             currency="USD", quantity=None, multiplier=1, cost_basis=-798,
                             close_price=None, market_value=-600, as_of="2026-10-30")])
    closes = pd.DataFrame({"USDEUR=X": [0.9, 0.92, 0.92]}, index=IDX)
    v = value_positions(pos, pd.DataFrame(), pd.DataFrame(), "EUR", closes, {}).iloc[0]
    assert v.price_source == "statement" and np.isclose(v.value, -600 * 0.92)
    assert pd.isna(v.price) and pd.isna(v.day_pct)


def test_statement_value_used_when_unit_price_is_in_pence():
    """No live price: value comes from the statement's market value, not qty x a pence price."""
    pos = pd.DataFrame([dict(bank="Saxo", account_ref="1", account_id=3, instrument_key="GB00BH4HKS39",
                             symbol="LSE1:xlon", description="Some London Plc", asset_class="", currency="GBP",
                             quantity=1000, multiplier=1, cost_basis=2500, close_price=300.0,
                             market_value=3000, as_of="2026-10-30")])
    closes = pd.DataFrame({"GBPEUR=X": [1.15, 1.2, 1.2]}, index=IDX)
    v = value_positions(pos, pd.DataFrame(), pd.DataFrame(), "EUR", closes, {}).iloc[0]
    assert np.isclose(v.value, 3000 * 1.2) and np.isclose(v.price, 3.0)


def test_display_name_from_ticker_map():
    pos = _pos().iloc[[0]]
    tmap = pd.DataFrame(dict(instrument_key=["DE0005933931"], yahoo_ticker=["EXS1.DE"], price_divisor=[1.0],
                             display_name=["iShares Core DAX UCITS ETF (DE)"]))
    closes = pd.DataFrame({"EXS1.DE": [160, 175, 180]}, index=IDX)
    v = value_positions(pos, tmap, pd.DataFrame(), "EUR", closes, {"EXS1.DE": "EUR"}).iloc[0]
    assert v.description == "iShares Core DAX UCITS ETF (DE)"


def test_price_as_of_and_stale_flag():
    """A ticker whose Yahoo data stopped days ago is flagged; a fresh one isn't."""
    idx = pd.to_datetime(["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-25", "2026-11-26"])
    closes = pd.DataFrame({
        "EXS1.DE": [150, 151, 152, 160, 161],                 # fresh to 26 Nov
        "AAPL":    [220, 221, 222, np.nan, np.nan],           # nothing since 4 Nov
        "USDEUR=X": [0.9, 0.9, 0.9, 0.92, 0.92],
    }, index=idx)
    tmap = pd.DataFrame(dict(instrument_key=["DE0005933931", "US0378331005"], yahoo_ticker=["EXS1.DE", "AAPL"],
                             price_divisor=[1.0, 1.0]))
    pos = _pos()
    pos.loc[1, ["instrument_key", "symbol", "currency"]] = ["US0378331005", "AAPL", "USD"]
    v = value_positions(pos.iloc[:2], tmap, pd.DataFrame(), "EUR", closes, {"EXS1.DE": "EUR", "AAPL": "USD"},
                        today=pd.Timestamp("2026-11-27")).set_index("symbol")
    assert str(v.loc["EXS1", "price_as_of"]) == "2026-11-26" and not v.loc["EXS1", "stale"]
    assert str(v.loc["AAPL", "price_as_of"]) == "2026-11-04" and v.loc["AAPL", "stale"]
    assert np.isclose(v.loc["AAPL", "price"], 222)            # last real close, not forward-filled


def test_statement_priced_carries_statement_date():
    pos = _pos().iloc[[2]]                                     # option, no ticker
    closes = pd.DataFrame({"USDEUR=X": [0.9, 0.92, 0.92]}, index=IDX)
    v = value_positions(pos, pd.DataFrame(), pd.DataFrame(), "EUR", closes, {}).iloc[0]
    assert str(v.price_as_of) == "2026-09-30" and not v.stale


def test_gbp_cost_override_converted_to_reporting_currency():
    pos = _pos().iloc[[0]]                                       # EUR holding, statement cost 15,000 EUR
    ovr = pd.DataFrame(dict(id=[1], account_id=[np.nan], instrument_key=["DE0005933931"], field=["cost_basis"],
                            value=[10000.0], currency=["GBP"], active=[1]))
    closes = pd.DataFrame({"GBPEUR=X": [1.15, 1.2, 1.2]}, index=IDX)
    v = value_positions(pos, pd.DataFrame(), ovr, "EUR", closes, {}).iloc[0]
    assert v.cost_overridden and np.isclose(v.cost, 10000 * 1.2)


def test_merge_latest_tops_up_lagging_daily_history():
    from core.prices import merge_latest
    daily = pd.DataFrame({"IGD.MI": [4.70, 4.75], "TSM": [353.34, 365.06]},
                         index=pd.to_datetime(["2026-11-26", "2026-11-27"]))
    daily.loc[pd.Timestamp("2026-11-30"), "TSM"] = 365.37            # US daily bar already there
    intr = pd.DataFrame({"IGD.MI": [4.74, 4.735], "TSM": [365.0, 365.37]},
                        index=pd.to_datetime(["2026-11-30 16:00", "2026-11-30 17:00"]).tz_localize("Europe/Rome"))
    out = merge_latest(daily, intr)
    assert out.loc[pd.Timestamp("2026-11-30"), "IGD.MI"] == pytest.approx(4.735)   # topped up
    assert out.loc[pd.Timestamp("2026-11-30"), "TSM"] == pytest.approx(365.37)     # unchanged
    assert out["IGD.MI"].dropna().index.max() == pd.Timestamp("2026-11-30")


def test_merge_latest_prefers_official_close():
    from core.prices import merge_latest
    daily = pd.DataFrame({"IGD.MI": [4.75]}, index=pd.to_datetime(["2026-11-27"]))
    intr = pd.DataFrame({"IGD.MI": [4.75]}, index=pd.to_datetime(["2026-11-30 17:00"]).tz_localize("Europe/Rome"))
    out = merge_latest(daily, intr, official=lambda t, d: 4.735)
    assert out.loc[pd.Timestamp("2026-11-30"), "IGD.MI"] == pytest.approx(4.735)
