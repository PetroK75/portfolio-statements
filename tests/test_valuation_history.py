from datetime import date

import pandas as pd
from sqlalchemy import insert, update

from core import db


def _eng(tmp_path):
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    db.init_schema(eng)
    with eng.begin() as c:
        c.execute(insert(db.manual_items).values(kind="illiquid", label="A painting", holder="Home", currency="EUR",
                                                 value=1000.0, valued_on=date(2026, 6, 30), active=True))
    return eng


def test_current_values_are_kept_in_the_history(tmp_path):
    eng = _eng(tmp_path)
    assert db.record_valuations(eng) == 1
    assert db.record_valuations(eng) == 0                       # nothing new
    with eng.begin() as c:
        c.execute(update(db.manual_items).values(value=1200.0, valued_on=date(2026, 12, 1)))
    assert db.record_valuations(eng) == 1
    h = db.read_table(eng, db.valuation_history).sort_values("valued_on")
    assert list(h["value"]) == [1000.0, 1200.0]


def test_saving_a_history_replaces_it_one_value_per_day(tmp_path):
    eng = _eng(tmp_path)
    db.record_valuations(eng)
    rows = pd.DataFrame({"valued_on": [date(2024, 12, 31), date(2025, 12, 31), date(2025, 12, 31), None],
                         "value": [700.0, 850.0, 900.0, 5.0], "notes": ["appraisal", None, None, None]})
    assert db.save_valuation_history(eng, 1, rows) == (date(2025, 12, 31), 900.0)
    h = db.read_table(eng, db.valuation_history).sort_values("valued_on")
    assert list(h["value"]) == [700.0, 900.0]
    assert h["notes"].iloc[0] == "appraisal"
