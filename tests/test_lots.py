from datetime import date

import pandas as pd
import pytest

from core import db
from core.lots import fill_gbp, from_upload


def test_upload_reads_currency_from_explicit_or_named_columns():
    a = from_upload(pd.DataFrame({"currency": ["eur"], "cost_ccy": [5000.0]}))
    assert a.iloc[0].currency == "EUR" and a.iloc[0].cost_ccy == 5000
    b = from_upload(pd.DataFrame({"probate_value_eur": [1234.5]}))
    assert b.iloc[0].currency == "EUR" and b.iloc[0].cost_ccy == 1234.5
    c = from_upload(pd.DataFrame({"gbp_cost": [1.0]}))
    assert pd.isna(c.iloc[0].currency)


def test_gbp_filled_from_own_currency_at_lot_date_and_kept_when_given():
    lots = pd.DataFrame([dict(lot_date=date(2025, 7, 9), currency="EUR", cost_ccy=10000.0, gbp_cost=None),
                         dict(lot_date=date(2025, 7, 9), currency="EUR", cost_ccy=10000.0, gbp_cost=8500.0),
                         dict(lot_date=date(2025, 7, 9), currency="GBP", cost_ccy=700.0, gbp_cost=None)])
    out = fill_gbp(lots, lambda c, d: 0.8629 if (c, d) == ("EUR", date(2025, 7, 9)) else None)
    assert list(out.gbp_cost) == [pytest.approx(8629.0), 8500.0, 700.0]


def test_lot_currency_columns_saved(tmp_path):
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    db.replace_rows(eng, db.opening_lots, pd.DataFrame([dict(instrument_key="GEN:EXAMPLE", description="Example",
                                                             lot_date=date(2025, 7, 9), quantity=10.0, gbp_cost=862.9,
                                                             basis="inherited", notes=None, currency="EUR",
                                                             cost_ccy=1000.0)]))
    r = db.read_table(eng, db.opening_lots).iloc[0]
    assert r.currency == "EUR" and r.cost_ccy == 1000 and r.gbp_cost == pytest.approx(862.9)
