"""Hand-worked examples for the UK share-matching rules (same day, 30 day, S104)."""
from datetime import date

import pandas as pd
import pytest

from core.tax import Trade, match_security, summarise, tax_year, to_gbp


def D(s):
    return date.fromisoformat(s)


def test_tax_year_boundaries():
    assert tax_year(D("2024-04-05")) == "2023/24"
    assert tax_year(D("2024-04-06")) == "2024/25"
    assert tax_year(D("2025-01-15")) == "2024/25"


def test_section_104_average_cost():
    # pool: 1,000 for £2,000 + 500 for £1,500 = 1,500 for £3,500; sell 600 -> cost 600/1500 x 3,500 = £1,400
    res, pool = match_security("X", [Trade(D("2020-01-10"), 1000, 2000), Trade(D("2021-06-01"), 500, 1500)],
                               [Trade(D("2022-03-01"), 600, 2400)])
    d = res[0]
    assert d.cost == pytest.approx(1400) and d.gain == pytest.approx(1000) and d.tax_year == "2021/22"
    assert [p.rule for p in d.parts] == ["S104 pool"]
    assert pool.qty == pytest.approx(900) and pool.cost == pytest.approx(2100)


def test_same_day_rule_first():
    # pool 1,000 @ £1; same day: buy 200 for £400, sell 300 for £900 -> 200 same-day (£400) + 100 pool (£100)
    res, pool = match_security("X", [Trade(D("2020-01-01"), 1000, 1000), Trade(D("2023-07-03"), 200, 400)],
                               [Trade(D("2023-07-03"), 300, 900)])
    d = res[0]
    assert [(p.rule, p.qty) for p in d.parts] == [("same day", 200), ("S104 pool", 100)]
    assert d.cost == pytest.approx(500) and d.gain == pytest.approx(400)
    assert pool.qty == pytest.approx(900) and pool.cost == pytest.approx(900)


def test_thirty_day_rule_bed_and_breakfast():
    # sell 500 for £1,500 on 1 May; buy back 500 for £1,400 on 20 May -> matched, gain £100; pool untouched
    res, pool = match_security("X", [Trade(D("2020-01-01"), 1000, 1000), Trade(D("2023-05-20"), 500, 1400)],
                               [Trade(D("2023-05-01"), 500, 1500)])
    assert [p.rule for p in res[0].parts] == ["30 day"] and res[0].gain == pytest.approx(100)
    assert pool.qty == pytest.approx(1000) and pool.cost == pytest.approx(1000)


def test_thirty_day_window_ends_on_day_30():
    # 31 May is day 30 after 1 May (matched); 1 June is day 31 (goes to the pool)
    inside, _ = match_security("X", [Trade(D("2020-01-01"), 100, 100), Trade(D("2023-05-31"), 100, 300)],
                               [Trade(D("2023-05-01"), 100, 250)])
    outside, pool = match_security("X", [Trade(D("2020-01-01"), 100, 100), Trade(D("2023-06-01"), 100, 300)],
                                   [Trade(D("2023-05-01"), 100, 250)])
    assert inside[0].parts[0].rule == "30 day" and inside[0].cost == pytest.approx(300)
    assert outside[0].parts[0].rule == "S104 pool" and outside[0].cost == pytest.approx(100)
    assert pool.qty == pytest.approx(100) and pool.cost == pytest.approx(300)


def test_earlier_disposal_has_priority_for_30_day_acquisitions():
    # sell 300 (10 Jan) and 200 (20 Jan); buy 400 for £1,200 on 25 Jan
    # -> first disposal takes 300 (£900); second takes 100 (£300) + 100 from the pool (£100)
    res, pool = match_security("X", [Trade(D("2020-01-01"), 1000, 1000), Trade(D("2024-01-25"), 400, 1200)],
                               [Trade(D("2024-01-10"), 300, 600), Trade(D("2024-01-20"), 200, 500)])
    a, b = res
    assert [(p.rule, p.qty) for p in a.parts] == [("30 day", 300)] and a.cost == pytest.approx(900)
    assert [(p.rule, p.qty) for p in b.parts] == [("30 day", 100), ("S104 pool", 100)]
    assert b.cost == pytest.approx(400)
    assert pool.qty == pytest.approx(900) and pool.cost == pytest.approx(900)


def test_same_day_beats_an_earlier_disposals_30_day_claim():
    # sell 100 on 10 Jan; on 20 Jan buy 100 and sell 100 -> the 20 Jan purchase matches its own day first
    res, _ = match_security("X", [Trade(D("2020-01-01"), 100, 100), Trade(D("2024-01-20"), 100, 500)],
                            [Trade(D("2024-01-10"), 100, 400), Trade(D("2024-01-20"), 100, 450)])
    first, second = res
    assert first.parts[0].rule == "S104 pool" and first.cost == pytest.approx(100)
    assert second.parts[0].rule == "same day" and second.cost == pytest.approx(500)


def test_rebased_opening_lot():
    # opening lot: 1,000 shares at a 5 Apr 2017 value of £20,000; sold in full for £30,000 on 1 May 2024
    res, pool = match_security("EXAMPLE", [Trade(D("2017-04-05"), 1000, 20000.0, "opening lot (rebased 5 Apr 2017)")],
                               [Trade(D("2024-05-01"), 1000, 30000)])
    assert res[0].gain == pytest.approx(10000) and res[0].tax_year == "2024/25"
    assert pool.qty == pytest.approx(0)


def test_selling_more_than_known_is_flagged():
    res, _ = match_security("X", [Trade(D("2022-01-01"), 100, 100)], [Trade(D("2023-01-01"), 150, 300)])
    assert res[0].unmatched_qty == pytest.approx(50) and res[0].cost == pytest.approx(100)


def test_summarise_by_year():
    res, _ = match_security("X", [Trade(D("2020-01-01"), 300, 300)],
                            [Trade(D("2023-06-01"), 100, 250), Trade(D("2024-03-01"), 100, 50), Trade(D("2024-05-01"), 100, 300)])
    s = summarise(res)
    assert list(s) == ["2023/24", "2024/25"]
    assert s["2023/24"].gains == pytest.approx(150) and s["2023/24"].losses == pytest.approx(-50)
    assert s["2023/24"].net == pytest.approx(100) and s["2024/25"].net == pytest.approx(200)


def test_to_gbp_uses_rate_on_or_before_date():
    rates = {"USD": pd.Series([0.80, 0.78], index=pd.to_datetime(["2024-01-02", "2024-01-05"]))}
    assert to_gbp(100, "USD", D("2024-01-04"), rates) == pytest.approx(80)    # weekend/holiday -> last rate
    assert to_gbp(100, "USD", D("2024-01-05"), rates) == pytest.approx(78)
    assert to_gbp(100, "GBP", D("2024-01-05"), rates) == 100
    assert to_gbp(100, "USD", D("2023-12-01"), rates) is None


# --------------------------------------------------------------- report builder
from core.tax_report import build  # noqa: E402


def _tx(rows):
    return pd.DataFrame(rows, columns=["account_id", "trade_date", "tx_type", "instrument_key", "quantity",
                                       "amount", "currency", "symbol", "description"])


RATES = {"USD": pd.Series([0.8], index=pd.to_datetime(["2020-01-01"])),
         "EUR": pd.Series([0.85], index=pd.to_datetime(["2020-01-01"]))}


def test_report_gains_income_and_exclusions():
    tx = _tx([
        (1, "2023-05-01", "buy", "US0000000001", 100, -1000, "USD", "AAA", ""),     # cost £800
        (1, "2024-06-01", "sell", "US0000000001", -100, 1500, "USD", "AAA", ""),    # proceeds £1,200
        (1, "2024-06-15", "dividend", None, None, 50, "USD", None, ""),
        (1, "2024-06-15", "withholding_tax", None, None, -7.5, "USD", None, ""),
        (2, "2024-07-01", "sell", "US0000000002", -10, 999, "USD", "ISA", ""),      # ISA account -> excluded
        (1, "2024-08-01", "buy", None, None, -500, "EUR", None, "Saxo PDF trade"),  # not linked
    ])
    wrappers = pd.DataFrame({"account_id": [1, 2], "wrapper": ["taxable", "ISA"]})
    rep = build(tx, pd.DataFrame(), pd.DataFrame(), wrappers, RATES)
    assert len(rep.disposals) == 1 and rep.disposals[0].gain == pytest.approx(400)
    assert rep.years["2024/25"].net == pytest.approx(400)
    inc = rep.income.groupby("kind")["gbp"].sum()
    assert inc["Dividends"] == pytest.approx(40) and inc["Foreign tax withheld"] == pytest.approx(-6)
    assert any("ISA" in n for n in rep.notes) and any("couldn't be linked" in n for n in rep.notes)


def test_report_opening_lot_quantity_inferred():
    # transferred holding: rebased lot without quantity; 300 sold later, 200 still held -> 500 inferred
    tx = _tx([(1, "2024-06-01", "sell", "JE0000000001", -300, 3000, "GBP", "EXM", "")])
    pos = pd.DataFrame([{"account_id": 1, "instrument_key": "JE0000000001", "quantity": 200,
                         "description": "Example Mining", "symbol": "EXM:xlon"}])
    lots = pd.DataFrame([{"instrument_key": "JE0000000001", "description": "5'000 OLDCO",
                          "lot_date": "2017-04-05", "quantity": None, "gbp_cost": 5000.0, "basis": "rebased"}])
    rep = build(tx, pos, lots, pd.DataFrame(), RATES)
    d = rep.disposals[0]
    assert d.cost == pytest.approx(3000) and d.gain == pytest.approx(0)    # 300/500 x £5,000
    assert rep.pools["JE0000000001"][0] == pytest.approx(200) and rep.pools["JE0000000001"][1] == pytest.approx(2000)


def test_transfer_in_takes_quantity_from_statement_and_cost_from_lot():
    tx = _tx([
        (1, "2022-12-21", "transfer_in", "JE0000000001", 15250, 0.0, "GBP", "Example Mining", ""),
        (1, "2024-06-01", "sell", "JE0000000001", -5000, 20000, "GBP", "Example Mining", ""),
        (1, "2023-01-23", "transfer_in", "CA0000000002", 1400, 0.0, "USD", "Example Uranium", ""),   # no lot
    ])
    lots = pd.DataFrame([{"instrument_key": "JE0000000001", "description": "5'000 OLDCO", "lot_date": "2017-04-05",
                          "quantity": None, "gbp_cost": 45750.0, "basis": "rebased"}])
    rep = build(tx, pd.DataFrame(), lots, pd.DataFrame(), RATES)
    d = rep.disposals[0]
    assert d.cost == pytest.approx(45750 * 5000 / 15250) and d.parts[0].rule == "S104 pool"
    assert rep.transfers_needing_cost == ["Example Uranium"]


# --------------------------------------------------------------- detailed workings
from core.tax import losses_carried_forward, YearSummary  # noqa: E402
from core.tax_report import disposals_table, matching_table, pool_table, proceeds_table, workbook  # noqa: E402


def _rep():
    rates = {"USD": pd.Series([0.80, 0.75], index=pd.to_datetime(["2020-01-01", "2024-06-01"]))}
    tx = _tx([
        (1, "2023-05-01", "buy", "US0000000001", 100, -1000, "USD", "AAA", "[1] buy"),     # 0.80 -> £800
        (1, "2024-06-03", "sell", "US0000000001", -60, 900, "USD", "AAA", "[2] sell"),     # 0.75 -> £675
        (1, "2024-06-20", "buy", "US0000000001", 20, -320, "USD", "AAA", "[3] buy"),       # 30-day: £240
        (1, "2024-07-01", "dividend", None, None, 10, "USD", "AAA", "div"),
    ])
    return build(tx, pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), rates)


def test_disposal_and_proceeds_tables_show_currency_and_rate():
    rep = _rep()
    d = disposals_table(rep, "2024/25").iloc[0]
    assert d["currency"] == "USD" and d["proceeds (ccy)"] == 900 and d["rate GBP/ccy"] == pytest.approx(0.75)
    assert d["proceeds £"] == pytest.approx(675) and d["rules"] == "30 day + S104 pool"
    # cost: 20 from the 30-day purchase (£240) + 40 from the pool at £8/share (£320) = £560
    assert d["allowable cost £"] == pytest.approx(560) and d["gain/loss £"] == pytest.approx(115)
    p = proceeds_table(rep, "2024/25").iloc[0]
    assert p["net proceeds (ccy)"] == 900 and p["rate GBP/ccy"] == pytest.approx(0.75)


def test_matching_table_lines():
    m = matching_table(_rep(), "2024/25")
    thirty = m[m["rule"] == "30 day"].iloc[0]
    assert thirty["currency"] == "USD" and thirty["cost (ccy)"] == pytest.approx(320)
    assert thirty["rate GBP/ccy"] == pytest.approx(0.75) and thirty["cost £"] == pytest.approx(240)
    pool = m[m["rule"] == "S104 pool"].iloc[0]
    assert pool["quantity"] == 40 and pool["average £/share"] == pytest.approx(8) and pool["cost £"] == pytest.approx(320)


def test_pool_history_running_totals():
    t = pool_table(_rep(), "US0000000001")
    assert list(t["event"]) == ["acquisition", "disposal"]
    assert t.iloc[0]["pool quantity"] == 100 and t.iloc[0]["pool cost £"] == pytest.approx(800)
    assert t.iloc[1]["pool quantity"] == 60 and t.iloc[1]["pool cost £"] == pytest.approx(480)


def test_income_lines_have_rate():
    inc = _rep().income
    r = inc.iloc[0]
    assert r["currency"] == "USD" and r["fx"] == pytest.approx(0.75) and r["gbp"] == pytest.approx(7.5)


def test_losses_carried_forward():
    ys = {"2022/23": YearSummary("2022/23", losses=-1000), "2023/24": YearSummary("2023/24", gains=300),
          "2024/25": YearSummary("2024/25", gains=2000)}
    lc = losses_carried_forward(ys)
    assert lc["2022/23"]["losses_cf"] == 1000
    assert lc["2023/24"]["used"] == 300 and lc["2023/24"]["losses_cf"] == 700
    assert lc["2024/25"]["net_after_losses"] == 1300 and lc["2024/25"]["losses_cf"] == 0


def test_workbook_has_all_sheets():
    import io, openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(workbook(_rep(), "2024/25")))
    assert wb.sheetnames == ["All years", "Summary", "Disposals", "Proceeds", "Cost matching", "S104 pools", "Options (closed)",
                             "Option cash flows", "Commissions", "Sales to your company", "Income", "Income summary"]
    assert wb["Disposals"].max_row == 2 and wb["Cost matching"].max_row == 3



def test_options_recognised_when_closed():
    rates = {"USD": pd.Series([0.8, 0.75], index=pd.to_datetime(["2020-01-01", "2025-01-01"]))}
    tx = _tx([
        # short put: write 2 on 1 Mar 2025 (+$800 @0.75 = +£600), buy back 1 on 1 May 2025 (-$300 @0.75 = -£225),
        # the other 1 expires worthless on 20 Jun 2025 -> both closes fall in 2025/26
        (1, "2025-03-01", "sell", "Saxo:OPTION", -2, 800, "USD", "Option SPX 5000P", "write"),
        (1, "2025-05-01", "buy", "Saxo:OPTION", 1, -300, "USD", "Option SPX 5000P", "buy back"),
        (1, "2025-06-20", "buy", "Saxo:OPTION", 1, 0, "USD", "Option SPX 5000P", "expiry"),
        # long call bought in 2024/25 (-$100 @0.8 = -£80), sold in 2025/26 (+$250 @0.75 = +£187.50)
        (1, "2024-12-02", "buy", "Saxo:OPTION", 1, -100, "USD", "Option SPX 6000C", "buy"),
        (1, "2025-04-10", "sell", "Saxo:OPTION", -1, 250, "USD", "Option SPX 6000C", "sell"),
        # still open at the end: written in 2025/26, not yet closed
        (1, "2025-09-01", "sell", "Saxo:OPTION", -1, 500, "USD", "Option SPX 5500P", "write"),
    ])
    rep = build(tx, pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), rates)
    oc = rep.option_closes
    assert list(oc["close type"]) == ["sold / settled", "bought back", "expiry (no cash)"]
    assert set(oc["tax_year"]) == {"2025/26"}                      # nothing recognised when opened
    bb = oc[oc["close type"] == "bought back"].iloc[0]
    assert bb["open cash £"] == pytest.approx(300) and bb["close cash £"] == pytest.approx(-225)
    assert bb["gain/loss £"] == pytest.approx(75)
    ex = oc[oc["close type"] == "expiry (no cash)"].iloc[0]
    assert ex["gain/loss £"] == pytest.approx(300)                 # half the premium kept on expiry
    lc = oc[oc["contract"] == "Option SPX 6000C"].iloc[0]
    assert lc["open rate"] == pytest.approx(0.8) and lc["gain/loss £"] == pytest.approx(107.5)
    o = rep.option_years["2025/26"]
    assert o["net"] == pytest.approx(75 + 300 + 107.5) and "2024/25" not in rep.option_years
    assert len(rep.options_open) == 1 and rep.options_open.iloc[0]["quantity"] == -1
    assert len(rep.options) == 5                                   # cash-flow detail (expiry has no cash)


def test_transfer_between_own_accounts_keeps_original_cost():
    # bought 100 in account 1 for £1,000, moved to account 2, sold there for £1,500 -> gain £500, no notes about cost
    tx = _tx([
        (1, "2022-09-01", "buy", "IE0000000001", 100, -1000, "GBP", "Fund", ""),
        (1, "2023-03-14", "transfer_out", "IE0000000001", -100, 0, "GBP", "Fund", ""),
        (2, "2023-03-14", "transfer_in", "IE0000000001", 100, 0, "GBP", "Fund", ""),
        (2, "2024-06-01", "sell", "IE0000000001", -100, 1500, "GBP", "Fund", ""),
    ])
    rep = build(tx, pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), RATES)
    assert rep.disposals[0].cost == pytest.approx(1000) and rep.disposals[0].gain == pytest.approx(500)
    assert rep.transfers_needing_cost == []
    assert any("between your own accounts" in n for n in rep.notes)


# --------------------------------------------------------------- moves, staking, corporate actions
def test_move_out_of_closed_account_carries_cost_and_hides_old_holding():
    from core.transfers import drop_moved
    tx = _tx([
        (1, "2022-10-01", "buy", "CRYPTO:BTC", 1, -15000, "GBP", "BTC", ""),
        (2, "2023-03-09", "transfer_in", "CRYPTO:BTC", 1, 0, "GBP", "BTC", "Crypto Deposit: 1 BTC"),
        (2, "2024-06-01", "sell", "CRYPTO:BTC", -1, 50000, "GBP", "BTC", ""),
    ])
    # the old account's last statement (3 Apr 2023) still shows the BTC
    pos = pd.DataFrame([{"account_id": 1, "instrument_key": "CRYPTO:BTC", "quantity": 1.0, "as_of": "2023-04-03",
                         "description": "BTC", "symbol": "BTC"}])
    rep = build(tx, pos, pd.DataFrame(), pd.DataFrame(), RATES)
    assert rep.disposals[0].cost == pytest.approx(15000) and rep.transfers_needing_cost == []
    assert drop_moved(pos, tx).empty


def test_staking_credits_are_zero_cost():
    tx = _tx([
        (1, "2023-01-01", "transfer_in", "CRYPTO:SOL", 10, 0, "USD", "SOL", "Crypto Deposit: 10 SOL"),
        (1, "2024-06-01", "sell", "CRYPTO:SOL", -10, 1000, "USD", "SOL", ""),
    ])
    rep = build(tx, pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), RATES)
    assert rep.disposals[0].cost == 0 and rep.disposals[0].gain == pytest.approx(800)
    assert rep.transfers_needing_cost == [] and any("staking" in n for n in rep.notes)


def test_corporate_actions_rename_split_rights():
    tx = _tx([
        (1, "2021-05-01", "buy", "US_OLD", 100, -10000, "GBP", "Old name", ""),
        (1, "2022-06-11", "corporate_action", "US_OLD", -100, 0, "GBP", "Old name", "Corporate Action: 100 FB"),
        (1, "2022-06-11", "corporate_action", "US_NEW", 100, 0, "GBP", "New name", "Corporate Action: 100 META"),
        (1, "2023-01-10", "corporate_action", "US_NEW", -100, 0, "GBP", "New name", "Split: 100 META"),
        (1, "2023-01-10", "corporate_action", "US_NEW", 1000, 0, "GBP", "New name", "Split: 1000 META"),
        (1, "2024-06-01", "sell", "US_NEW", -500, 8000, "GBP", "New name", ""),
        (1, "2024-05-01", "corporate_action", "RIGHT1", 2000, 0, "GBP", "Rights", "Rights Distribution: 2000 R"),
        (1, "2024-05-20", "sell", "RIGHT1", -2000, 0, "GBP", "Rights", "Worthless Liquidation: 2000 R"),
    ])
    rep = build(tx, pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), RATES)
    d = {x.security: x for x in rep.disposals}
    # rename carries the £10,000 cost; split makes 1,000 shares; selling 500 uses half the pool
    assert d["US_NEW"].cost == pytest.approx(5000) and d["US_NEW"].gain == pytest.approx(3000)
    assert d["RIGHT1"].gain == 0 and d["RIGHT1"].unmatched_qty == 0
    assert not any("no known acquisition" in n for n in rep.notes)


def test_reversal_cancels_earlier_stock_dividend():
    tx = _tx([
        (1, "2025-01-01", "buy", "US_B", 100, -1000, "GBP", "B", ""),
        (1, "2025-09-05", "corporate_action", "US_B", 140, 0, "GBP", "B", "Stock dividend: 140 B"),
        (1, "2025-09-15", "corporate_action", "US_B", -140, 0, "GBP", "B", "Reversal (Corporate Action): 140 B"),
        (1, "2025-09-15", "corporate_action", "US_B", 9, 0, "GBP", "B", "Stock dividend: 9 B"),
        (1, "2025-12-01", "sell", "US_B", -109, 2180, "GBP", "B", ""),
    ])
    rep = build(tx, pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), RATES)
    d = rep.disposals[0]
    assert d.qty == 109 and d.unmatched_qty == 0 and d.cost == pytest.approx(1000)
    assert not any("consolidation" in n for n in rep.notes)


def test_buckets_pivot():
    from core.tax_report import buckets_pivot
    rep = _rep()
    pv = buckets_pivot(rep)
    assert list(pv.columns) == ["2024/25"]
    assert pv.loc[("Capital gains", "Shares – gains"), "2024/25"] == pytest.approx(115)
    assert pv.loc[("Income", "Dividends (gross)"), "2024/25"] == pytest.approx(7.5)
    assert pv.loc[("Capital gains", "Net chargeable gain (before annual exempt amount)"), "2024/25"] == pytest.approx(115)


def test_crypto_dust_withdrawals_not_flagged():
    tx = _tx([
        (1, "2022-07-19", "transfer_out", "CRYPTO:DOT", -0.003009, 0, "USD", "DOT", "Crypto Withdrawal: 0.003009 DOT"),
        (1, "2023-01-16", "transfer_out", "CRYPTO:SOL", -2.5, 0, "USD", "SOL", "Crypto Withdrawal: 2.5 SOL"),
    ])
    rep = build(tx, pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), RATES)
    note = [n for n in rep.notes if "no matching transfer in" in n]
    assert len(note) == 1 and note[0].startswith("1 transfer")


def test_commissions_from_payments_reduce_gains():
    from core.tax_report import tax_years, year_buckets
    rates = {"USD": pd.Series([0.80], index=pd.to_datetime(["2020-01-01"]))}
    tx = _tx([
        (1, "2023-05-01", "buy", "US0000000001", 100, -1000, "USD", "AAA", ""),    # £800
        (1, "2024-06-01", "sell", "US0000000001", -100, 1500, "USD", "AAA", ""),   # £1,200 -> gain £400
    ])
    comm = pd.DataFrame([
        dict(account_id=1, trade_date="2024-09-01", currency="USD", amount=-100.0, label="Example Adviser",
             account_name="SQ main"),                                               # -£80, 2024/25
        dict(account_id=1, trade_date="2025-05-01", currency="GBP", amount=-50.0, label="Example Adviser",
             account_name="SQ main"),                                               # -£50, 2025/26 (no disposals)
        dict(account_id=2, trade_date="2024-09-01", currency="GBP", amount=-999.0, label="ISA fee",
             account_name="ISA"),                                                   # exempt account: left out
    ])
    wr = pd.DataFrame([{"account_id": 1, "wrapper": "taxable"}, {"account_id": 2, "wrapper": "ISA"}])
    rep = build(tx, pd.DataFrame(), pd.DataFrame(), wr, rates, commissions=comm)
    b = year_buckets(rep, "2024/25")
    assert b["Commissions (from Payments)"] == pytest.approx(-80)
    assert b["Net gain / loss for the year"] == pytest.approx(320)
    b2 = year_buckets(rep, "2025/26")
    assert b2["Commissions (from Payments)"] == pytest.approx(-50) and b2["Losses carried forward"] == pytest.approx(50)
    assert "2025/26" in tax_years(rep) and len(rep.commissions) == 2
