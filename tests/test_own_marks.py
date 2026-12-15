import datetime as dt

import pandas as pd
import pytest
from sqlalchemy import create_engine

from core import db, own_marks

D = dt.date


@pytest.fixture
def eng():
    e = create_engine("sqlite://")
    db.init_schema(e)
    return e


def test_record_keeps_one_mark_per_day_and_a_manual_one(eng):
    own_marks.record(eng, {"G": 0.25}, D(2026, 11, 30))
    own_marks.record(eng, {"G": 0.26}, D(2026, 11, 30))          # later the same day: replaces
    own_marks.save(eng, [("G", D(2026, 12, 1), 0.30, own_marks.MANUAL)])
    own_marks.record(eng, {"G": 0.27}, D(2026, 12, 1))           # a hand-entered mark stays
    s = own_marks.series(eng)["G"]
    assert list(s.round(2)) == [0.26, 0.30]
    assert list(s.index.date) == [D(2026, 11, 30), D(2026, 12, 1)]


def test_parse_dates_names_and_bad_lines():
    known = ["HL:TREASURY 0.5% 22/10/2061 GILT", "HL:TREASURY 0.625% 22/10/2050 GILT"]
    rows, bad = own_marks.parse("31/12/2025, TREASURY 0.5% 22/10/2061, 0.247\n"
                                "2025-11-30; 2050 GILT; 0.33\n"
                                "31/12/2025, TREASURY, 0.1\n"            # matches both: refused
                                "rubbish", known)
    assert rows == [(known[0], D(2025, 12, 31), 0.247), (known[1], D(2025, 11, 30), 0.33)]
    assert len(bad) == 2


def test_model_marks_reprice_with_the_statement_vol():
    from core.options import bs_price, years_to_expiry
    exp, k = D(2027, 4, 16), 7100.0
    spot = pd.Series([6000.0, 6500.0], index=pd.to_datetime(["2025-12-31", "2026-11-27"]))
    t = years_to_expiry(exp, dt.datetime(2026, 11, 27, 21, tzinfo=dt.timezone.utc))
    px0 = bs_price(6500.0, k, t, 0.04, 0.015, 0.2, "P")
    out = own_marks.model_marks("X", exp, k, "P", [D(2025, 12, 31)], spot, (px0, D(2026, 11, 27)))
    t0 = years_to_expiry(exp, dt.datetime(2025, 12, 31, 21, tzinfo=dt.timezone.utc))
    assert out[0][1] == pytest.approx(bs_price(6000.0, k, t0, 0.04, 0.015, 0.2, "P"), rel=1e-4)


def test_saxo_option_trades_get_their_contract_key():
    from core.automap import saxo_option_key
    assert saxo_option_key("[6581616240] Option Sep20266850P — S&P500Index Buy1@300.30 Sep20266850") \
        == "Saxo:OPT:SPX:2026-09-18:6850:P"
    assert saxo_option_key("[1] Option May20267100C — S&P500Index Buy1@0.00") == "Saxo:OPT:SPX:2026-05-15:7100:C"
    assert saxo_option_key("[2] Option Apr20277750P — S&P500Index Sell-1@") == "Saxo:OPT:SPX:2027-04-16:7750:P"
    assert saxo_option_key("Stock PayPal Cashdividend") is None


def test_stored_option_trades_are_renamed(eng):
    from sqlalchemy import insert, select
    with eng.begin() as c:
        c.execute(insert(db.accounts).values(id=1, bank="Saxo", account_ref="X"))
        c.execute(insert(db.imports).values(id=1, account_id=1, period_end=D(2026, 11, 30), file_sha256="s"))
        c.execute(insert(db.transactions).values(import_id=1, account_id=1, trade_date=D(2026, 2, 6), tx_type="buy",
                                                 instrument_key="Saxo:OPTION", quantity=1, amount=-300.0, currency="USD",
                                                 description="[1] Option Sep20266850P — S&P500Index Buy1@3.00",
                                                 fingerprint="a"))
    assert db.fix_saxo_option_keys(eng) == 1
    with eng.connect() as c:
        assert c.execute(select(db.transactions.c.instrument_key)).scalar() == "Saxo:OPT:SPX:2026-09-18:6850:P"


def test_a_closed_option_counts_100_per_contract():
    from core.period_return import lines_at
    k = "Saxo:OPT:SPX:2026-09-18:6850:P"
    now = pd.DataFrame([["A", None, "Cash", 1000.0, 1000.0, "USD", 1000.0]],
                       columns=["account", "instrument_key", "asset_class", "units", "quantity", "quote_ccy", "market_value"])
    t = pd.DataFrame([["A", k, "buy", "2026-02-06", 1, -30000.0, "USD"], ["A", k, "sell", "2026-06-01", -1, 40000.0, "USD"]],
                     columns=["account_name", "instrument_key", "tx_type", "trade_date", "quantity", "amount", "currency"])
    marks = pd.Series([350.0], index=pd.to_datetime(["2026-03-31"]))
    at = lines_at(now, t, D(2026, 3, 31), D(2026, 12, 14), lambda x: (marks, "USD") if x == k else (None, None),
                  lambda c, d: 1.0)
    opt = at[at["instrument_key"] == k].iloc[0]
    assert opt["units"] == pytest.approx(100)
    assert opt["market_value"] == pytest.approx(35000)


def test_takeover_without_share_count_gets_it_from_the_own_mark():
    from core.own_marks import fill_takeover_units
    tx = pd.DataFrame([
        {"trade_date": "2025-10-16", "tx_type": "sell", "instrument_key": "HL:ACME PLC", "quantity": None,
         "price": None, "amount": 1800.0, "description": "Takeover (whole holding): Acme plc"},
        {"trade_date": "2025-10-16", "tx_type": "sell", "instrument_key": "HL:OTHER PLC", "quantity": None,
         "price": None, "amount": 500.0, "description": "Takeover (whole holding): Other plc"}])
    marks = {"HL:ACME PLC": pd.Series([1.5, 1.8], index=pd.to_datetime(["2025-09-30", "2025-10-16"]))}
    out = fill_takeover_units(tx, marks)
    assert out.loc[0, "quantity"] == -1000.0 and out.loc[0, "price"] == 1.8
    assert pd.isna(out.loc[1, "quantity"])                 # no mark: left as it was


def test_marks_are_kept_in_memory_and_follow_every_save():
    import datetime as dt
    from sqlalchemy import create_engine, event
    from core import db, own_marks
    eng = create_engine("sqlite://")
    db.init_schema(eng)
    own_marks.save(eng, [("K1", dt.date(2025, 1, 31), 10.0, own_marks.MANUAL)])
    assert own_marks.series(eng)["K1"].iloc[-1] == 10.0
    reads = []
    event.listen(eng, "before_cursor_execute", lambda *a: reads.append(a[2]))
    assert own_marks.record(eng, {"K1": 11.0}, dt.date(2025, 1, 31)) == 0     # a manual mark that day is kept
    assert own_marks.record(eng, {"K1": 12.0}, dt.date(2025, 2, 28)) == 1
    assert own_marks.record(eng, {"K1": 12.0}, dt.date(2025, 2, 28)) == 0     # unchanged: nothing written
    assert not [q for q in reads if q.lstrip().upper().startswith("SELECT")]  # no reads: all from memory
    s = own_marks.series(eng)["K1"]
    assert list(s.values) == [10.0, 12.0]
    own_marks._forget(eng)
    assert list(own_marks.series(eng)["K1"].values) == [10.0, 12.0]          # and the database agrees
