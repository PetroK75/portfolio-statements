from datetime import date

import pandas as pd
import pytest

from core import gilts
from core.portfolio import value_positions

HTML = """<html><body><table><tr><th>Issuer ▲</th><th>Coupon (%)</th><th>Maturity</th><th>Price</th><th>YTM 0% tax</th></tr>
<tr><td><a>Treasury 0.5% 22/10/61</a> GBP | GB00XXXXXXX1 | XXXXXX1</td><td>0.500</td><td>22 October 2061</td><td>24.85</td><td>4.9</td></tr>
<tr><td>Treasury 4% 2036 GBP | GB00XXXXXXX2 | XXXXXX2</td><td>4.000</td><td>31 July 2036</td><td>95.10</td><td>4.6</td></tr>
<tr><td>UK Treasury Strip GBP | GB00XXXXXXX3 | XXXXXX3</td><td>n/a</td><td>7 December 2029</td><td>82.37</td><td>4.1</td></tr>
</table></body></html>"""


def test_parse_uses_coupon_and_maturity_columns():
    g = gilts.parse(HTML)
    assert set(g) == {(0.5, date(2061, 10, 22)), (4.0, date(2036, 7, 31))}      # strip skipped
    assert g[(0.5, date(2061, 10, 22))]["price"] == pytest.approx(24.85)
    assert gilts.gilt_id("HL:TREASURY 0.5% 22/10/2061 GILT") == (0.5, date(2061, 10, 22))
    assert gilts.gilt_id("Example Homes plc") is None


def test_gilt_valued_at_hl_price_per_100_nominal():
    pos = pd.DataFrame([dict(bank="HL", account_ref="HL 1", account_id=1, instrument_key="HL:TREASURY 0.5% 22/10/2061 GILT",
                             symbol="Treasury 0.5% 22/10/2061 Gilt", description="Treasury 0.5% 22/10/2061 Gilt",
                             asset_class="", currency="GBP", quantity=100000.0, multiplier=1.0, cost_basis=23000.0,
                             close_price=0.23, market_value=23000.0, as_of="2026-11-10")])
    marks = {"HL:TREASURY 0.5% 22/10/2061 GILT": {"price": 0.2485, "prev": None, "basis": "HL gilt price",
                                                  "as_of": date(2026, 12, 3), "source": "HL gilt price", "inputs": {}}}
    v = value_positions(pos, pd.DataFrame(), pd.DataFrame(columns=["active", "field", "id"]), "GBP", pd.DataFrame(), {},
                        today=pd.Timestamp("2026-12-03"), option_marks=marks).iloc[0]
    assert v.value == pytest.approx(24850) and v.price_source == "HL gilt price" and v.unrealised == pytest.approx(1850)
