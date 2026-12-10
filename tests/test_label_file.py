from datetime import date

import pandas as pd

from core.payments import is_labels_file, match_labels, read_labels


def _p():
    rows = [
        # id, account, date, ccy, amount, label, category, auto
        (1, "Bank A", date(2024, 3, 1), "EUR", -500.00, None, None, False),
        (2, "Bank A", date(2024, 3, 1), "EUR", -500.00, None, None, False),
        (3, "Bank B", date(2024, 3, 2), "EUR", -500.00, None, None, False),
        (4, "Bank A", date(2024, 4, 10), "USD", 1200.00, "Acme Widgets", None, True),
        (5, "Bank A", date(2024, 5, 5), "CHF", -75.00, "My own label", "spending", False),
    ]
    return pd.DataFrame([{"id": i, "account_id": 10 if a == "Bank A" else 20, "fingerprint": f"fp{i}",
                          "account_name": a, "trade_date": d, "tx_type": "withdrawal" if amt < 0 else "deposit",
                          "currency": c, "amount": amt, "label": l, "category": cat, "auto": au}
                         for i, a, d, c, amt, l, cat, au in rows])


CSV = b"""date,account,currency,amount,label,category
2024-03-01,Bank A,EUR,-500,Rent,spending
2024-03-02,Bank A,EUR,-500,Rent,spending
2024-03-03,,EUR,-500,Gift to a friend,gift
2024-04-11,Bank A,USD,1200,Acme Widgets refund,other
2024-05-05,Bank A,CHF,-75,Something else,other
2024-06-01,Bank A,EUR,-1,Nothing,other
"""


def test_detects_and_reads():
    assert is_labels_file(CSV)
    assert not is_labels_file(b"date,holding,type,currency,amount\n")
    lab = read_labels(CSV)
    assert len(lab) == 6 and lab["category"].iloc[0] == "spending"


def test_matching_rules():
    m = match_labels(_p(), read_labels(CSV))
    st = list(m["status"])
    # two identical Bank A payments on the same day are each used once; third row falls to Bank B
    assert list(m["id"][:3]) == [1, 2, 3]
    assert st[:3] == ["new", "new", "new"]
    # a statement-given name (auto) is replaced; a date one day off still matches
    assert st[3] == "new" and m["id"].iloc[3] == 4
    # your own saved label is kept
    assert st[4] == "kept yours"
    assert st[5] == "no match"


def test_unknown_category_dropped():
    lab = read_labels(b"date,currency,amount,label,category\n2024-03-01,EUR,-500,Rent,bogus\n")
    assert lab["category"].iloc[0] is None


def test_replace_option_overrides_own_labels():
    m = match_labels(_p(), read_labels(CSV), replace=True)
    assert m["status"].iloc[4] == "new"
