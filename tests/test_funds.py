from datetime import date

import pandas as pd

from core import funds
from core.payments import fund_key


def _x():
    return pd.DataFrame([
        dict(trade_date=date(2024, 1, 10), currency="USD", amount=-30000.0, label="Example Feeder Z1 SCSp", tx_type="withdrawal"),
        dict(trade_date=date(2024, 6, 10), currency="EUR", amount=-9000.0, label="Example Feeder Z1 SCSp", tx_type="manual"),
        dict(trade_date=date(2025, 3, 1), currency="USD", amount=2000.0, label="Example Feeder Z1 SCSp", tx_type="deposit"),
        dict(trade_date=date(2024, 2, 1), currency="EUR", amount=-5000.0, label="Some Loan", tx_type="withdrawal"),
    ])


def _items():
    return [{"key": fund_key("Example Feeder Z1 SCSp"), "label": "Example Feeder Z1 SCSp", "currency": "USD"},
            {"key": fund_key("Some Loan"), "label": "Some Loan", "currency": "EUR"}]


conv = lambda a, frm, to, d: a if frm == to else a * 1.1  # noqa: E731  EUR->USD at 1.1


def test_unmarked_fund_at_cost_and_non_funds_skipped():
    f, pays = funds.figures(_x(), _items(), conv, {}, set())
    assert list(f["label"]) == ["Example Feeder Z1 SCSp"]       # the loan is not a commitment fund
    r = f.iloc[0]
    assert abs(r["paid_in"] - 39900) < 1e-9                      # 30,000 + 9,000 x 1.1
    assert abs(r["cost"] - 37900) < 1e-9 and r["net_value"] == r["cost"] and not r["marked"]
    assert set(pays["kind"]) == {"call", "capital back"}


def test_marked_fund_net_value_and_gain_flag():
    k = fund_key("Example Feeder Z1 SCSp")
    sets = {k: {"commitment": 100000.0, "mark": 0.9, "unfunded_override": None, "display_name": "Example Fund I"}}
    f, _ = funds.figures(_x(), _items(), conv, sets, set())
    r = f.iloc[0]
    assert r["fund"] == "Example Fund I"
    assert abs(r["outstanding"] - 60100) < 1e-9                  # 100,000 - 39,900
    assert abs(r["net_value"] - (90000 - 60100)) < 1e-9
    # the 2,000 received was a gain: cost isn't reduced, gain counts it
    f2, pays = funds.figures(_x(), _items(), conv, sets, {(k, date(2025, 3, 1), 2000.0)})
    r2 = f2.iloc[0]
    assert abs(r2["cost"] - 39900) < 1e-9 and r2["gains_received"] == 2000
    assert abs(r2["gain"] - (r2["net_value"] - 39900 + 2000)) < 1e-9
    # the manager's unfunded figure wins over the statements' one
    sets[k]["unfunded_override"] = 60000.0
    f3, _ = funds.figures(_x(), _items(), conv, sets, set())
    assert f3.iloc[0]["outstanding"] == 60000.0 and abs(f3.iloc[0]["fees_or_gap"] - 100) < 1e-9
