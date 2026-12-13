"""Assets sold to a company you control (connected person): made-up figures."""
import pandas as pd
import pytest

from core.tax_report import build, year_buckets

RATES = {}


def _tx(rows):
    return pd.DataFrame(rows, columns=["account_id", "trade_date", "tx_type", "instrument_key", "quantity",
                                       "amount", "currency", "symbol", "description"])


def _sales(rows):
    return pd.DataFrame(rows, columns=["id", "sold_on", "asset", "instrument_key", "company", "proceeds_gbp",
                                       "cost_gbp", "acquired_on", "notes"])


LOT = pd.DataFrame([{"instrument_key": "XX:FOOD", "description": "Foodco (private)", "lot_date": "2014-04-29",
                     "quantity": None, "gbp_cost": 1000.0, "basis": "purchased", "currency": "GBP", "cost_ccy": 1000.0}])
TAKEOVER = _tx([(1, "2025-10-16", "sell", "XX:FOOD", None, 9000.0, "GBP", "Foodco", "Takeover (whole holding): Foodco")])


def test_without_a_company_sale_the_takeover_is_yours():
    rep = build(TAKEOVER, pd.DataFrame(), LOT, pd.DataFrame(), RATES)
    assert rep.disposals[0].gain == pytest.approx(8000)


def test_sale_to_company_replaces_the_later_takeover():
    sales = _sales([(1, "2025-04-17", "Foodco shares", "XX:FOOD", "Acme Ltd", 7000.0, None, None, "")])
    rep = build(TAKEOVER, pd.DataFrame(), LOT, pd.DataFrame(), RATES, company_sales=sales)
    assert rep.disposals == []                                  # the takeover is the company's
    assert rep.company["gain/loss £"].tolist() == [pytest.approx(6000)]
    b = year_buckets(rep, "2025/26")
    assert b["Sales to your company – net gain counted"] == pytest.approx(6000)
    assert b["Net gain / loss for the year"] == pytest.approx(6000)


def test_company_sale_loss_only_offsets_gains_on_company_sales():
    tx = pd.concat([TAKEOVER, _tx([(1, "2025-05-01", "buy", "XX:OTHER", 10, -1000.0, "GBP", "Other", ""),
                                   (1, "2025-08-01", "sell", "XX:OTHER", -10, 3000.0, "GBP", "Other", "")])],
                   ignore_index=True)
    sales = _sales([(1, "2025-04-17", "Foodco shares", "XX:FOOD", "Acme Ltd", 7000.0, None, None, ""),
                    (2, "2025-06-19", "Painting (1/3)", None, "Acme Ltd", 2000.0, 10000.0, "2007-09-13", "")])
    rep = build(tx, pd.DataFrame(), LOT, pd.DataFrame(), RATES, company_sales=sales)
    b = year_buckets(rep, "2025/26")
    assert b["Sales to your company – gains"] == pytest.approx(6000)
    assert b["Sales to your company – losses"] == pytest.approx(-8000)
    assert b["Sales to your company – net gain counted"] == 0
    assert b["Sales to your company – losses carried forward"] == pytest.approx(2000)
    # the ordinary gain on the other shares is not reduced by the company-sale loss
    assert b["Shares – gains"] == pytest.approx(2000)
    assert b["Net gain / loss for the year"] == pytest.approx(2000)


def test_company_losses_carry_forward_against_later_company_gains_only():
    sales = _sales([(1, "2025-06-19", "Painting", None, "Acme Ltd", 2000.0, 10000.0, "2007-09-13", ""),
                    (2, "2026-07-01", "Villa share", None, "Acme Ltd", 15000.0, 9000.0, "2007-09-13", ""),
                    (3, "2026-08-01", "Boat", None, "Other Co", 5000.0, 1000.0, "2010-01-01", "")])
    rep = build(_tx([]), pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), RATES, company_sales=sales)
    b = year_buckets(rep, "2026/27")
    assert b["Sales to your company – earlier losses used"] == pytest.approx(6000)   # Acme: 8,000 b/f, 6,000 used
    assert b["Sales to your company – net gain counted"] == pytest.approx(4000)       # Other Co's gain, untouched
    assert b["Sales to your company – losses carried forward"] == pytest.approx(2000)


def test_accounts_owned_by_your_company_are_left_out():
    tx = _tx([(1, "2025-05-01", "buy", "XX:A", 10, -1000.0, "GBP", "A", ""),
              (1, "2025-08-01", "sell", "XX:A", -10, 3000.0, "GBP", "A", ""),
              (7, "2025-05-01", "buy", "XX:B", 10, -1000.0, "GBP", "B", ""),
              (7, "2025-08-01", "sell", "XX:B", -10, 9000.0, "GBP", "B", "")])
    rep = build(tx, pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), RATES, company_accounts={7})
    assert [d.security for d in rep.disposals] == ["XX:A"]
    assert any("owned by your company" in n for n in rep.notes)
