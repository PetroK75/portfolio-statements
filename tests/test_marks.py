from datetime import date

from sqlalchemy import insert

from core import db, marks


def _eng(tmp_path):
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    db.init_schema(eng)
    with eng.begin() as c:
        for lab, cost in [("Startup Ltd", 20000.0), ("Property Fund", 100000.0), ("Example Feeder Z1 SCSp", 50000.0)]:
            c.execute(insert(db.manual_items).values(kind="illiquid", label=lab, holder="Private", currency="EUR",
                                                     value=cost, cost_basis=cost, active=True))
    return eng


def test_marks_table_skips_commitment_funds(tmp_path):
    t = marks.table(_eng(tmp_path))
    assert sorted(t["label"]) == ["Property Fund", "Startup Ltd"]


def test_mark_sets_value_and_follows_cost(tmp_path):
    eng = _eng(tmp_path)
    ids = dict(zip(marks.table(eng)["label"], marks.table(eng)["id"]))
    marks.save(eng, int(ids["Startup Ltd"]), 2.0, date(2026, 12, 10))
    marks.save(eng, int(ids["Property Fund"]), 0.0, date(2026, 12, 10))
    m = db.read_table(eng, db.manual_items).set_index("label")
    assert m.loc["Startup Ltd", "value"] == 40000.0 and m.loc["Property Fund", "value"] == 0.0
    from sqlalchemy import update
    with eng.begin() as c:     # more paid in: cost rises, the marked value follows
        c.execute(update(db.manual_items).where(db.manual_items.c.label == "Startup Ltd").values(cost_basis=25000.0))
    assert marks.apply(eng) == 1
    assert db.read_table(eng, db.manual_items).set_index("label").loc["Startup Ltd", "value"] == 50000.0
    marks.save(eng, int(ids["Startup Ltd"]), None)      # cleared: value stays as last set
    import pandas as pd
    row = db.read_table(eng, db.manual_items).set_index("label").loc["Startup Ltd"]
    assert pd.isna(row["mark"]) and row["value"] == 50000.0


def test_set_currency_keeps_amounts(tmp_path):
    eng = _eng(tmp_path)
    i = int(marks.table(eng).set_index("label").loc["Property Fund", "id"])
    marks.set_currency(eng, i, "gbp")
    r = db.read_table(eng, db.manual_items).set_index("label").loc["Property Fund"]
    assert r["currency"] == "GBP" and r["value"] == 100000.0


def test_parse_history_reads_pasted_rows():
    import datetime as dt
    from core.marks import parse_history
    rows, bad = parse_history("2026-11-30\t1000.50\n31/03/2026; 2,500.25; q1\nnot a row\n2025-12-31, 750")
    assert [r["valued_on"] for r in rows] == [dt.date(2026, 11, 30), dt.date(2026, 3, 31), dt.date(2025, 12, 31)]
    assert [r["value"] for r in rows] == [1000.50, 2500.25, 750.0]
    assert rows[1]["notes"] == "q1" and bad == ["not a row"]
