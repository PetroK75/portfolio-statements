import copy

from core import db
from core.parsers import saxo
from tests import saxo_fixture as fx


def test_identical_rows_in_one_file_are_both_kept(tmp_path):
    engine = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    fee = fx.row("03-10-2026", fx.EUR, "Client Custody Fee", -3)
    st = saxo.parse(fx.build(fx.ROWS + [fee]))          # now two identical custody fees on 03-10
    r = db.save_statement(engine, st, "a.xlsx", "a" * 64, saxo.NAME)
    assert r["transactions_new"] == 16
    again = saxo.parse(fx.build(fx.ROWS + [fee]))
    assert db.preview_transactions(engine, again)["duplicates"] == 16


def test_find_and_remove_cross_import_duplicates(tmp_path):
    engine = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    st = saxo.parse(fx.build())
    db.save_statement(engine, st, "a.xlsx", "a" * 64, saxo.NAME)
    # same bookings arriving via a differently shaped export (descriptions differ → fingerprints differ)
    other = copy.deepcopy(st)
    for t in other.transactions:
        t.description = "other export: " + t.description
    db.save_statement(engine, other, "b.xlsx", "b" * 64, saxo.NAME)
    assert len(db.all_transactions(engine)) == 30
    d = db.find_duplicate_transactions(engine)
    assert len(d) == 30 and d["keep"].sum() == 15
    removed = db.remove_transactions(engine, d.loc[~d["keep"], "id"])
    assert removed == 15 and len(db.all_transactions(engine)) == 15
    assert db.find_duplicate_transactions(engine).empty
