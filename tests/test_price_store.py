import datetime as dt

import pandas as pd
import sqlalchemy as sa

from core import db
from core.price_store import stored_closes

TODAY = dt.date(2026, 12, 13)


def make_download(calls):
    def download(tickers, start):
        calls.append((tuple(tickers), start))
        idx = pd.date_range(start, TODAY, freq="B")
        return pd.DataFrame({t: [100.0 + i for i in range(len(idx))] for t in tickers}, index=idx)
    return download


def test_history_is_downloaded_once_then_only_recent_days():
    eng = sa.create_engine("sqlite://")
    db.init_schema(eng)
    calls = []
    first = stored_closes(eng, ("AAA", "EURGBP=X"), "2024-01-01", make_download(calls), today=TODAY)
    assert [c[1] for c in calls] == ["2026-11-03", "2024-01-01"]          # recent weeks, then the history once
    assert first.index.min() == pd.Timestamp("2024-01-01")
    calls.clear()
    again = stored_closes(eng, ("AAA", "EURGBP=X"), "2024-01-01", make_download(calls), today=TODAY)
    assert len(calls) == 1 and calls[0][1] >= "2026-11-01"                 # only the recent weeks
    assert len(again) == len(first)
    calls.clear()
    stored_closes(eng, ("AAA", "BBB"), "2024-01-01", make_download(calls), today=TODAY)
    assert calls[1] == (("BBB",), "2024-01-01")                            # a new symbol: its history once


def test_a_short_window_skips_the_store():
    eng = sa.create_engine("sqlite://")
    db.init_schema(eng)
    calls = []
    stored_closes(eng, ("AAA",), "2026-12-01", make_download(calls), today=TODAY)
    assert calls == [(("AAA",), "2026-12-01")]


def test_a_new_split_adjusts_the_stored_history():
    eng = sa.create_engine("sqlite://")
    db.init_schema(eng)
    calls = []
    stored_closes(eng, ("AAA",), "2024-01-01", make_download(calls), today=TODAY)
    split_day = dt.date(2026, 12, 1)

    def with_split(tickers, start):
        out = make_download([])(tickers, start)
        out.loc[out.index < pd.Timestamp(split_day)] /= 2.0        # Yahoo's closes are adjusted for the split
        out.attrs["splits"] = {"AAA": {split_day: 2.0}}
        return out
    got = stored_closes(eng, ("AAA",), "2024-01-01", with_split, today=TODAY)
    assert got.loc["2024-01-01", "AAA"] == 50.0                     # was 100 before the 2-for-1 split
    with eng.connect() as c:
        assert c.execute(sa.text("select close from price_history where day = '2024-01-01'")).scalar() == 50.0
    again = stored_closes(eng, ("AAA",), "2024-01-01", with_split, today=TODAY)
    assert again.loc["2024-01-01", "AAA"] == 50.0                   # applied once only
