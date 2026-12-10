from core import db, items_file

CSV = b"""account,label,kind,currency,value,intercompany,owner
Company,Example Loan,illiquid,EUR,1000,,Example Ltd
Company,Owed to owner,cash,EUR,-1000,yes,Example Ltd
Mine,Due from company,cash,EUR,1000,yes,
Mine,Bad row,stock,EUR,5,,
"""


def test_items_file_adds_updates_and_sets_owner(tmp_path):
    eng = db.make_engine(f"sqlite:///{tmp_path/'t.db'}")
    db.init_schema(eng)
    from sqlalchemy import insert
    with eng.begin() as c:
        c.execute(insert(db.manual_items).values(kind="illiquid", label="EXAMPLE  LOAN", holder="Loans",
                                                 currency="EUR", value=1000.0, active=True))
    assert items_file.is_items_file(CSV)
    p = items_file.plan(eng, items_file.read(CSV))
    assert list(p["action"]) == ["update", "add", "add", "invalid"]
    assert items_file.apply(eng, p) == 3
    m = db.read_table(eng, db.manual_items)
    assert m.loc[m["label"] == "Example Loan", "holder"].iloc[0] == "Company"
    assert bool(m.loc[m["label"] == "Owed to owner", "intercompany"].iloc[0])
    assert db.owner_map(eng)["Company"] == "Example Ltd" and "Mine" not in db.owner_map(eng)
