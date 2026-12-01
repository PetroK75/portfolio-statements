from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
import pytest

from core import automap
from core.options import Market, bs_price, interpolate_vol, mark, years_to_expiry
from core.portfolio import value_positions
from core.prices import occ_symbol, is_option_symbol

NOW = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)
EXP = date(2026, 12, 18)


# --------------------------------------------------------------- Black-Scholes
def test_bs_textbook_values():
    # Hull: S=100, K=100, T=1, r=5%, q=0, vol=20% -> call 10.4506, put 5.5735
    assert bs_price(100, 100, 1, 0.05, 0, 0.20, "C") == pytest.approx(10.4506, abs=1e-4)
    assert bs_price(100, 100, 1, 0.05, 0, 0.20, "P") == pytest.approx(5.5735, abs=1e-4)


def test_bs_put_call_parity_with_dividends():
    S, K, T, r, q, v = 6000, 5800, 0.3, 0.04, 0.013, 0.18
    c, p = bs_price(S, K, T, r, q, v, "C"), bs_price(S, K, T, r, q, v, "P")
    assert c - p == pytest.approx(S * np.exp(-q * T) - K * np.exp(-r * T), abs=1e-6)


def test_bs_at_expiry_is_intrinsic():
    assert bs_price(5000, 5100, 0, 0.04, 0, 0.2, "P") == 100
    assert bs_price(5000, 5100, 0, 0.04, 0, 0.2, "C") == 0


def test_years_to_expiry():
    assert years_to_expiry(EXP, NOW) == pytest.approx((18 * 86400 + 6 * 3600) / (365 * 86400))
    assert years_to_expiry(date(2026, 11, 1), NOW) == 0


def test_interpolate_vol():
    pts = [(4800, 0.25), (5000, 0.20), (5200, 0.16), (5400, 0.00001)]   # junk IV ignored
    assert interpolate_vol(pts, 5100) == pytest.approx(0.18)
    assert interpolate_vol(pts, 4000) == 0.25 and interpolate_vol(pts, 9000) == 0.16


# --------------------------------------------------------------- marks
def market(rows, spot=(6000.0, 5950.0), rate=0.04, vix=0.15):
    return Market(spot=lambda u: spot, chain=lambda u, e: rows, rate=lambda: rate, vix=lambda: vix)


def test_mark_uses_mid_when_quoted():
    rows = [{"contractSymbol": "SPXW261218P05000000", "strike": 5000.0, "type": "P", "bid": 4.0, "ask": 5.0,
             "impliedVolatility": 0.22}]
    m = mark("SPX", EXP, 5000, "P", None, "^SPX", market(rows), NOW)
    assert m["basis"] == "mid" and m["price"] == 4.5 and m["contract"] == "SPXW261218P05000000"
    assert m["prev"] is not None and m["prev"] > m["price"]      # spot rose since yesterday -> put was dearer


def test_mark_falls_back_to_bs_with_contract_iv():
    rows = [{"contractSymbol": "SPX261218P05000000", "strike": 5000.0, "type": "P", "bid": 0, "ask": 0,
             "impliedVolatility": 0.30}]
    m = mark("SPX", EXP, 5000, "P", "SPX261218P05000000", "^SPX", market(rows), NOW)
    T = years_to_expiry(EXP, NOW)
    assert m["basis"] == "black-scholes" and m["inputs"]["vol_source"] == "contract IV"
    assert m["price"] == pytest.approx(bs_price(6000, 5000, T, 0.04, 0.013, 0.30, "P"))


def test_mark_interpolates_then_vix():
    rows = [{"contractSymbol": "x", "strike": 4900.0, "type": "P", "bid": 0, "ask": 0, "impliedVolatility": 0.24},
            {"contractSymbol": "y", "strike": 5100.0, "type": "P", "bid": 0, "ask": 0, "impliedVolatility": 0.20}]
    m = mark("SPX", EXP, 5000, "P", None, "^SPX", market(rows), NOW)
    assert m["inputs"]["vol_source"] == "interpolated IV" and m["inputs"]["vol"] == pytest.approx(0.22)
    m2 = mark("SPX", EXP, 5000, "P", None, "^SPX", market([]), NOW)        # contract not listed at all
    assert m2["basis"] == "black-scholes" and m2["inputs"]["vol_source"] == "VIX"


def test_mark_none_without_spot_or_quote():
    assert mark("SPX", EXP, 5000, "P", None, "^SPX", market([], spot=None), NOW) is None


def test_american_flagged():
    m = mark("AAPL", EXP, 200, "C", None, "AAPL", market([], spot=(210.0, 208.0)), NOW)
    assert "approx" in m["basis"]


# --------------------------------------------------------------- valuation
def test_option_valued_from_mark():
    pos = pd.DataFrame([dict(bank="Saxo", account_ref="1", account_id=1, instrument_key="Saxo:OPT:SPX:2026-12-18:5000:P",
                             symbol="SPX 18DEC26 5000 P", description="SPX 18 Dec 2026 5000 Put", asset_class="Option",
                             currency="USD", quantity=-2, multiplier=100, cost_basis=-8000, close_price=30.0,
                             market_value=-6000, as_of="2026-11-27")])
    marks = {"Saxo:OPT:SPX:2026-12-18:5000:P": {"price": 25.0, "prev": 27.0, "basis": "black-scholes",
                                                 "as_of": date(2026, 11, 30), "inputs": {"spot": 6000, "vol": 0.2,
                                                 "vol_source": "VIX", "rate": 0.04, "T_years": 0.05}}}
    closes = pd.DataFrame({"USDEUR=X": [0.9, 0.92, 0.92]}, index=pd.to_datetime(["2026-11-25", "2026-11-26", "2026-11-27"]))
    v = value_positions(pos, pd.DataFrame(), pd.DataFrame(), "EUR", closes, {}, today=pd.Timestamp("2026-11-30"),
                        option_marks=marks).iloc[0]
    assert v.price_source == "model" and v.price == 25.0
    assert np.isclose(v.value, -2 * 100 * 25 * 0.92) and np.isclose(v.day_change, -2 * 100 * (25 - 27) * 0.92)
    assert np.isclose(v.mtd_change, -2 * 100 * (25 - 30) * 0.92)    # vs statement price this month
    assert "vol 20.0% (VIX)" in v.pricing and str(v.price_as_of) == "2026-11-30"


# --------------------------------------------------------------- auto-mapping
def lookups(valid=(), isin_map=None, contracts=None):
    return automap.Lookups(
        suggest=lambda s: {"EXS1:xetr": "EXS1.DE", "MSFT:xnas": "MSFT", "VOD:xlon": "VOD.L"}.get(s),
        check=lambda t, c: (t, c) in valid,
        search_isin=lambda i, c: (isin_map or {}).get((i, c)),
        resolve_option=lambda u, e, k, pc: (contracts or {}).get((u, e, k, pc)))


def test_find_ticker_paths():
    lk = lookups(valid={("MSFT", "USD"), ("AAPL", "USD")}, isin_map={("IE00B4L5Y983", "EUR"): "IWDA.AS"},
                 contracts={("SPX", EXP, 5000.0, "P"): "SPXW261218P05000000"})
    f = lambda **r: automap.find_ticker(r, lk)
    assert f(instrument_key="US5949181045", symbol="MSFT:xnas", isin="US5949181045", currency="USD") == ("MSFT", "exchange suggestion")
    # suggestion exists but wrong currency/no data -> ISIN search
    assert f(instrument_key="IE00B4L5Y983", symbol="IWDA:xlon", isin="IE00B4L5Y983", currency="EUR")[0] == "IWDA.AS"
    assert f(instrument_key="US0378331005", symbol="AAPL", isin="US0378331005", currency="USD") == ("AAPL", "bank symbol")
    assert f(instrument_key="Saxo:OPT:SPX:2026-12-18:5000:P", symbol="SPX", currency="USD") == ("SPXW261218P05000000", "option chain")
    t, why = f(instrument_key="Saxo:999", symbol="ZZZ:xetr", isin=None, currency="EUR")
    assert t is None and "EUR" in why


def test_option_parts():
    assert automap.option_parts("Saxo:OPT:SPX:2026-12-18:5000:P") == ("SPX", EXP, 5000.0, "P")
    assert automap.option_parts("IBKR:SPX 18DEC26 5000 P") == ("SPX", EXP, 5000.0, "P")
    assert automap.option_parts("DE0005933931") is None


def test_plan_skips_mapped():
    pos = pd.DataFrame([{"instrument_key": "A", "symbol": "MSFT:xnas", "isin": None, "currency": "USD"},
                        {"instrument_key": "B", "symbol": "EXS1:xetr", "isin": None, "currency": "EUR"}])
    tmap = pd.DataFrame({"instrument_key": ["B"], "yahoo_ticker": ["EXS1.DE"]})
    res = automap.plan(pos, tmap, lookups(valid={("MSFT", "USD")}))
    assert [r["instrument_key"] for r in res] == ["A"] and res[0]["ticker"] == "MSFT"


def test_occ_symbol():
    assert occ_symbol("SPXW", EXP, "P", 5000) == "SPXW261218P05000000"
    assert is_option_symbol("SPXW261218P05000000") and not is_option_symbol("MSFT")


def test_implied_vol_round_trip():
    from core.options import implied_vol
    p = bs_price(6000, 5800, 0.25, 0.04, 0.013, 0.23, "P")
    assert implied_vol(p, 6000, 5800, 0.25, 0.04, 0.013, "P") == pytest.approx(0.23, abs=1e-6)


def test_bs_vol_calibrated_from_quoted_neighbours():
    T = years_to_expiry(EXP, NOW)
    def quote(k, v):  # a quoted neighbour priced at vol v, tight market
        p = bs_price(6000, k, T, 0.04, 0.013, v, "P")
        return {"contractSymbol": f"n{k}", "strike": float(k), "type": "P", "bid": p - 0.05, "ask": p + 0.05,
                "impliedVolatility": 0.9}      # Yahoo's IV field deliberately wrong
    rows = [quote(5700, 0.26), quote(5900, 0.22),
            {"contractSymbol": "target", "strike": 5800.0, "type": "P", "bid": 0, "ask": 0, "impliedVolatility": 0.9}]
    m = mark("SPX", EXP, 5800, "P", "target", "^SPX", market(rows), NOW)
    assert m["basis"] == "black-scholes" and "quoted strikes" in m["inputs"]["vol_source"]
    assert m["inputs"]["vol"] == pytest.approx(0.24, abs=0.002)        # not Yahoo's 90%


def test_crypto_maps_to_yahoo_pair_not_plain_symbol():
    lk = lookups(valid={("BTC-USD", "USD"), ("ETH-USD", "USD"), ("BTC", "USD")})   # plain BTC is a fund on Yahoo
    f = lambda **r: automap.find_ticker(r, lk)
    assert f(instrument_key="SQ:BTC", symbol="BTC", isin=None, currency="USD") == ("BTC-USD", "crypto pair")
    assert f(instrument_key="SQ:ETH", symbol="ETH", isin=None, currency="USD")[0] == "ETH-USD"


def test_rights_get_no_price_ticker():
    t, why = automap.find_ticker({"instrument_key": "NL0000000009", "symbol": "MTX",
                                  "description": "EXAMPLE DRIP RTS 26 TECHNICAL FOR SETTL", "isin": "NL0000000009",
                                  "currency": "EUR"}, lookups())
    assert t == automap.NO_PRICE and "valued at 0" in why


def test_no_price_ticker_values_at_zero_and_is_not_flagged():
    pos = pd.DataFrame([dict(bank="SQ", account_ref="A", account_id=1, instrument_key="NL0000000009", symbol="MTX",
                             description="rights", asset_class="", currency="EUR", quantity=2000, multiplier=1,
                             cost_basis=None, close_price=0.5, market_value=1000, as_of="2026-11-25")])
    tmap = pd.DataFrame(dict(instrument_key=["NL0000000009"], yahoo_ticker=["-"], price_divisor=[1.0]))
    closes = pd.DataFrame(index=pd.to_datetime(["2026-11-25"]))
    v = value_positions(pos, tmap, pd.DataFrame(), "EUR", closes, {}).iloc[0]
    assert v.value == 0 and v.price_source == "none (value 0)" and not v.stale


def test_statement_price_anchors_vol_when_no_live_quotes():
    """Overnight: no bids/asks, and stale junk quotes on other strikes. The statement's own
    price for the contract sets the vol, so the mark stays close to the bank's."""
    T0 = years_to_expiry(EXP, datetime(2026, 11, 27, 21, tzinfo=timezone.utc))
    stmt = bs_price(5900.0, 5800, T0, 0.04, 0.013, 0.18, "P")
    junk = [{"contractSymbol": "n5700", "strike": 5700.0, "type": "P", "bid": 400.0, "ask": 410.0,
             "impliedVolatility": 0.0}]
    mkt = Market(spot=lambda u: (6000.0, 5950.0), chain=lambda u, e: junk, rate=lambda: 0.04,
                 vix=lambda: 0.3, close_on=lambda u, d: 5900.0)
    now = datetime(2026, 12, 1, 1, tzinfo=timezone.utc)
    m = mark("SPX", EXP, 5800, "P", None, "^SPX", mkt, now, anchor=(stmt, "2026-11-27"))
    assert "statement price" in m["inputs"]["vol_source"]
    assert m["inputs"]["vol"] == pytest.approx(0.18, abs=1e-4)
    assert m["price"] == pytest.approx(bs_price(6000.0, 5800, years_to_expiry(EXP, now), 0.04, 0.013, 0.18, "P"))
    # an old statement (over a month) doesn't anchor
    old = mark("SPX", EXP, 5800, "P", None, "^SPX", mkt, now, anchor=(stmt, "2026-09-01"))
    assert "statement" not in (old["inputs"]["vol_source"] or "")
