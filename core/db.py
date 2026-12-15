"""Database schema and access.

One schema definition (SQLAlchemy Core) works on both Supabase Postgres in the
cloud and SQLite for local development/tests. Tables are created on first run;
on Postgres, Row Level Security is switched on with no policies, so Supabase's
public REST API (anon key) can read nothing. The app connects directly as the
database owner, which RLS does not restrict.

Model
-----
accounts        one row per bank account (IBKR U123..., Saxo client id, ...)
imports         one row per confirmed statement upload (sha256 prevents re-import)
positions       holdings snapshot per import; "current" = latest import per account
cash_balances   cash per currency per import
transactions    deduplicated by fingerprint across overlapping statements
ticker_map      instrument_key (ISIN or BANK:symbol) -> Yahoo ticker
overrides       manual corrections, e.g. cost basis of zero-cost option structures
notes           free-text notes + tags per instrument
manual_items    "Other" cash and illiquid holdings with manual valuations
"""
from __future__ import annotations

import hashlib
import re
import json
from datetime import datetime, timezone
from typing import Dict, List, Optional

import pandas as pd
from sqlalchemy import (
    Boolean, Column, Date, DateTime, Float, ForeignKey, Integer, MetaData,
    String, Table, Text, UniqueConstraint, create_engine, select, text, func,
    insert, update, delete, and_,
)
from sqlalchemy.engine import Engine

from core.models import ParsedStatement

metadata = MetaData()


def _now():
    return datetime.now(timezone.utc)


accounts = Table(
    "accounts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("bank", String(20), nullable=False),
    Column("account_ref", String(64), nullable=False),
    Column("base_currency", String(3)),
    Column("label", String(100)),
    UniqueConstraint("bank", "account_ref", name="uq_account"),
)

ledger = Table(                            # closed accounts' cash history (e.g. from a tax workbook): tracing only
    "ledger", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("tr_id", Integer, nullable=False, unique=True),     # the workbook's own row id (re-imports update)
    Column("bank", String(40)),
    Column("account", String(80)),
    Column("currency", String(3)),
    Column("trade_date", Date, index=True),
    Column("value_date", Date),
    Column("description", Text),
    Column("amount", Float),
    Column("balance", Float),
    Column("gbp_amount", Float),
    Column("bucket", String(40)),
    Column("desc1", String(60)),
    Column("desc2", String(60)),
    Column("to_from", String(60)),
    Column("include", String(20)),
    Column("complete", String(20)),
    Column("comment", Text),
    Column("tax_year", String(12)),
    Column("status", String(12)),
    Column("source", String(255)),
)

snapshot_positions = Table(               # holdings as a bank's month-end report shows them (e.g. Saxo options)
    "snapshot_positions", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("account", String(80), nullable=False),
    Column("day", Date, nullable=False, index=True),
    Column("instrument_key", String(80), nullable=False),
    Column("description", String(255)),
    Column("quantity", Float),                 # contracts for options, signed (short negative)
    Column("price", Float),                    # per unit (an option's price per share), quote currency
    Column("currency", String(3)),
    Column("market_value", Float),             # as the report gives it, in the report's currency
    Column("report_currency", String(3)),
    Column("source", String(255)),
    Column("kind", String(20)),                # security | crypto | option | cash | cash total | accruals | total …
    UniqueConstraint("account", "day", "instrument_key", name="uq_snapshot_position"),
)

ledger_links = Table(                      # a move between your own accounts: two sides that belong together
    "ledger_links", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("ledger_id", Integer, ForeignKey("ledger.id", ondelete="CASCADE"), index=True),
    Column("other_ledger_id", Integer, ForeignKey("ledger.id", ondelete="CASCADE")),
    Column("tx_id", Integer, ForeignKey("transactions.id", ondelete="CASCADE")),
    Column("kind", String(20)),            # 'transfer' (own accounts) | 'origin' note
    Column("confirmed", Boolean, default=False),
    Column("note", Text),
)

imports = Table(
    "imports", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("account_id", Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False),
    Column("period_start", Date),
    Column("period_end", Date, nullable=False),
    Column("file_name", String(255)),
    Column("file_sha256", String(64), nullable=False, unique=True),
    Column("parser", String(40)),
    Column("totals_json", Text),          # statement-reported totals + check results
    Column("storage_path", String(255)),  # optional copy in a private Supabase bucket
    Column("imported_at", DateTime(timezone=True), default=_now),
)

positions = Table(
    "positions", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("import_id", Integer, ForeignKey("imports.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("account_id", Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("as_of", Date, nullable=False),
    Column("instrument_key", String(80), nullable=False, index=True),
    Column("symbol", String(80)),
    Column("isin", String(12)),
    Column("description", String(255)),
    Column("asset_class", String(40)),
    Column("currency", String(3), nullable=False),
    Column("quantity", Float),               # NULL when the statement gives only a value (Saxo)
    Column("multiplier", Float, default=1.0),
    Column("cost_basis", Float),
    Column("close_price", Float),
    Column("market_value", Float),
)

cash_balances = Table(
    "cash_balances", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("import_id", Integer, ForeignKey("imports.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("account_id", Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False),
    Column("as_of", Date, nullable=False),
    Column("currency", String(3), nullable=False),
    Column("amount", Float, nullable=False),
)

transactions = Table(
    "transactions", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("account_id", Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("import_id", Integer, ForeignKey("imports.id", ondelete="SET NULL")),
    Column("fingerprint", String(32), nullable=False),
    Column("trade_date", Date, nullable=False, index=True),
    Column("settle_date", Date),
    Column("tx_type", String(20), nullable=False),
    Column("instrument_key", String(80), index=True),
    Column("symbol", String(80)),
    Column("description", String(255)),
    Column("currency", String(3), nullable=False),
    Column("quantity", Float),
    Column("price", Float),
    Column("amount", Float, nullable=False),
    Column("fees", Float, default=0.0),
    Column("realized_pnl", Float),
    UniqueConstraint("account_id", "fingerprint", name="uq_tx_fingerprint"),
)

ticker_map = Table(
    "ticker_map", metadata,
    Column("instrument_key", String(80), primary_key=True),
    Column("yahoo_ticker", String(40)),
    Column("display_name", String(255)),
    # Yahoo quotes some London lines in pence (GBp); divide by this to get GBP.
    Column("price_divisor", Float, default=1.0),
    Column("source", String(40)),          # "manual", "excel-seed", ...
    Column("updated_at", DateTime(timezone=True), default=_now, onupdate=_now),
)

overrides = Table(
    "overrides", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("account_id", Integer, ForeignKey("accounts.id", ondelete="CASCADE")),  # NULL = all accounts
    Column("instrument_key", String(80), nullable=False, index=True),
    Column("field", String(40), nullable=False),     # "cost_basis" for now
    Column("value", Float, nullable=False),
    Column("currency", String(3)),
    Column("reason", Text),
    Column("active", Boolean, default=True, nullable=False),
    Column("created_at", DateTime(timezone=True), default=_now),
)

notes = Table(
    "notes", metadata,
    Column("instrument_key", String(80), primary_key=True),
    Column("note", Text),
    Column("tags", String(255)),            # comma-separated
    Column("updated_at", DateTime(timezone=True), default=_now, onupdate=_now),
)

manual_items = Table(
    "manual_items", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("kind", String(20), nullable=False),      # "cash" | "illiquid"
    Column("label", String(255), nullable=False),
    Column("holder", String(100)),                   # where it's held
    Column("currency", String(3), nullable=False),
    Column("value", Float, nullable=False),
    Column("cost_basis", Float),
    Column("valued_on", Date),
    Column("notes", Text),
    Column("active", Boolean, default=True, nullable=False),
    Column("tax_scheme", String(10)),                # from its manual entries: EIS | SEIS | VCT | exempt
    Column("intercompany", Boolean),                 # a balance between you and your company: left out when consolidated
    Column("mark", Float),                           # value as a multiple of cost (e.g. 2 = worth twice what it cost)
)

valuation_history = Table(
    "valuation_history", metadata,                     # past values of an illiquid holding (Other holdings)
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("item_id", Integer, ForeignKey("manual_items.id", ondelete="CASCADE"), nullable=False),
    Column("valued_on", Date, nullable=False),
    Column("value", Float, nullable=False),            # in the holding's own currency
    Column("notes", Text),
    UniqueConstraint("item_id", "valued_on", name="uq_valuation_day"),
)

manual_flows = Table(
    "manual_flows", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("holding", String(255), nullable=False),        # the illiquid holding (e.g. a fund), by name
    Column("holder", String(100)),                         # its account / bucket on Other holdings
    Column("flow_date", Date, nullable=False),
    Column("kind", String(20), nullable=False),            # "paid in" | "received" | "exit"
    Column("currency", String(3), nullable=False),
    Column("amount", Float, nullable=False),               # positive; the kind gives the direction
    Column("quantity", Float),                             # e.g. shares bought (optional)
    Column("notes", Text),
    Column("tax_scheme", String(10)),                      # EIS | SEIS | VCT | exempt | blank = taxable
)

opening_lots = Table(
    "opening_lots", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("instrument_key", String(80), index=True),      # set when mapped to a held/traded instrument
    Column("description", String(255)),                   # as given (e.g. previous broker's name)
    Column("lot_date", Date, nullable=False),              # acquisition date, or 2017-04-05 when rebased
    Column("quantity", Float),                             # blank = infer from later sales + current holding
    Column("gbp_cost", Float),          # optional: a fixed GBP cost; blank = cost_ccy converted at the lot date
    Column("basis", String(20), nullable=False),           # "purchased" | "rebased" | "inherited"
    Column("notes", Text),
    Column("currency", String(3)),                         # the lot's own currency (e.g. EUR) ...
    Column("cost_ccy", Float),                             # ... and its cost in it, kept alongside the GBP cost
)

account_settings = Table(
    "account_settings", metadata,
    Column("account_id", Integer, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True),
    Column("wrapper", String(20), nullable=False, default="taxable"),   # taxable | ISA | SIPP | other-exempt
    Column("display_name", String(100)),     # your name for the account; the bank's reference stays the key
    Column("base_currency", String(3)),      # your setting; overrides what the statement implies
    Column("owner", String(100)),            # who owns the account (blank = you personally), e.g. your company
)

other_accounts = Table(
    "other_accounts", metadata,
    Column("name", String(100), primary_key=True),   # the 'account' you give rows on Other holdings
    Column("base_currency", String(3)),              # totals for that account are shown in it
    Column("owner", String(100)),                    # who owns it (blank = you personally)
)

fund_settings = Table(
    "fund_settings", metadata,
    Column("fund_key", String(255), primary_key=True),      # fund name, normalised (see payments.fund_key)
    Column("display_name", String(255)),                   # e.g. the underlying fund behind a feeder
    Column("commitment", Float),                           # in the fund's currency
    Column("unfunded_override", Float),                    # still to pay, as the manager reports it
    Column("mark", Float),                                 # value as a multiple of the commitment
    Column("mark_date", Date),
    Column("updated_at", DateTime(timezone=True), default=_now, onupdate=_now),
)

fund_gains = Table(
    "fund_gains", metadata,                                # distributions that were gains, not capital back
    Column("fund_key", String(255), primary_key=True),
    Column("flow_date", Date, primary_key=True),
    Column("amount", Float, primary_key=True),
)

market_cache = Table(
    "market_cache", metadata,                           # last good company data per Yahoo ticker
    Column("ticker", String(40), primary_key=True),
    Column("data", Text),                               # JSON: info, earnings date, EPS estimate
    Column("fetched_at", DateTime),                     # last successful fetch (UTC)
    Column("tried_at", DateTime),                       # last attempt, successful or not (UTC)
)

price_history = Table(
    "price_history", metadata,                          # daily closes from Yahoo, kept once final (market data only)
    Column("symbol", String(40), primary_key=True),
    Column("day", Date, primary_key=True),
    Column("close", Float, nullable=False),
)

price_splits = Table(
    "price_splits", metadata,                           # splits Yahoo has adjusted price_history for
    Column("symbol", String(40), primary_key=True),
    Column("day", Date, primary_key=True),
    Column("ratio", Float, nullable=False),             # new shares per old share (2 = two-for-one)
)

own_marks = Table(
    "own_marks", metadata,                              # our own price per unit for holdings with no market history
    Column("instrument_key", String(80), primary_key=True),
    Column("day", Date, primary_key=True),
    Column("price", Float, nullable=False),             # per unit, in the holding's quote currency
    Column("source", String(40)),                       # app mark | model | funds master | manual
)

price_history_from = Table(
    "price_history_from", metadata,                     # how far back each symbol's history has been fetched
    Column("symbol", String(40), primary_key=True),
    Column("checked_from", Date, nullable=False),
)

tx_labels = Table(
    "tx_labels", metadata,
    Column("account_id", Integer, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True),
    Column("fingerprint", String(32), primary_key=True),       # survives re-imports of the same statement
    Column("label", String(255)),                              # who / what, in your words
    Column("category", String(40)),                            # own transfer | income | spending | tax | other
    Column("updated_at", DateTime(timezone=True), default=_now, onupdate=_now),
)

company_sales = Table(
    "company_sales", metadata,                          # personal assets sold to a company you control
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("sold_on", Date, nullable=False),
    Column("asset", String(255), nullable=False),
    Column("instrument_key", String(80)),               # a security in your statements: its later sales are the company's
    Column("company", String(100), nullable=False),
    Column("proceeds_gbp", Float, nullable=False),
    Column("cost_gbp", Float),                          # blank for a statement security: cost comes from its purchases / lots
    Column("acquired_on", Date),
    Column("notes", Text),
)

ALL_TABLES = [t.name for t in metadata.sorted_tables]


# --------------------------------------------------------------------------- #
# Engine
# --------------------------------------------------------------------------- #
def normalize_url(url: str) -> str:
    """Pin the Postgres driver to psycopg2 (what requirements.txt installs).

    Newer SQLAlchemy releases default plain `postgresql://` to psycopg v3, so
    leaving the driver implicit breaks when the cloud installs a newer version.
    Supabase hands out `postgresql://` (or legacy `postgres://`) strings.
    """
    url = url.strip()
    for prefix in ("postgres://", "postgresql://", "postgresql+psycopg://"):
        if url.startswith(prefix):
            return "postgresql+psycopg2://" + url[len(prefix):]
    return url


def make_engine(url: str) -> Engine:
    url = normalize_url(url)
    kwargs = {"pool_pre_ping": True}
    if url.startswith("postgresql"):
        kwargs["connect_args"] = {"sslmode": "require"}
    engine = create_engine(url, **kwargs)
    init_schema(engine)
    return engine


def _add_missing_columns(engine: Engine) -> None:
    """New (nullable) columns added to existing tables: create_all only creates tables."""
    from sqlalchemy import inspect
    insp = inspect(engine)
    with engine.begin() as conn:
        for t in metadata.sorted_tables:
            have = {c["name"] for c in insp.get_columns(t.name)}
            for c in t.columns:
                if c.name not in have and c.nullable:
                    typ = c.type.compile(dialect=engine.dialect)
                    conn.execute(text(f'alter table "{t.name}" add column "{c.name}" {typ}'))


# bump when init_schema gains a migration (e.g. a column becoming optional), so a running app
# opens a fresh engine and applies it without a reboot (see core/state.SCHEMA_VERSION)
MIGRATIONS = 2


def _pg_schema_current(engine: Engine) -> bool:
    """One query instead of dozens: every table and column exists, optional columns are optional and
    row level security is on. When anything differs, init_schema does the full (slow) check and fixes it."""
    q = text("""select c.table_name, c.column_name, c.is_nullable, cl.relrowsecurity
                from information_schema.columns c
                join pg_class cl on cl.relname = c.table_name and cl.relnamespace = 'public'::regnamespace
                where c.table_schema = 'public'""")
    with engine.connect() as conn:
        rows = conn.execute(q).all()
    cols, rls = {}, {}
    for t, col, nullable, secured in rows:
        cols.setdefault(t, {})[col] = nullable == "YES"
        rls[t] = bool(secured)
    for t in metadata.sorted_tables:
        have = cols.get(t.name)
        if have is None or not rls.get(t.name):
            print(f"[db] schema check: table {t.name} missing or not secured, running the full check")
            return False
        for c in t.columns:
            if c.name not in have or (c.nullable and not c.primary_key and not have[c.name]):
                print(f"[db] schema check: column {t.name}.{c.name} differs, running the full check")
                return False
    return True


def fix_saxo_option_keys(engine: Engine) -> int:
    """Saxo option trades get their own contract key, read from the description, so the history knows which
    contracts were held when: trades stored under the shared key 'Saxo:OPTION', and keys worked out with an
    older rule (e.g. the third Friday when that was an exchange holiday and the contract expired on the
    Thursday). Renamed keys are renamed in saved marks and tickers too. Idempotent."""
    from core.automap import saxo_option_key
    n, renamed = 0, {}
    with engine.begin() as conn:
        rows = conn.execute(select(transactions.c.id, transactions.c.instrument_key, transactions.c.description)
                            .where((transactions.c.instrument_key == "Saxo:OPTION")
                                   | transactions.c.instrument_key.like("Saxo:OPT:%"))).all()
        for i, old, d in rows:
            k = saxo_option_key(d or "")
            if k and k != old:
                conn.execute(update(transactions).where(transactions.c.id == i).values(instrument_key=k))
                n += 1
                if old != "Saxo:OPTION":
                    renamed[old] = k
        for old, k in renamed.items():
            for tbl in (own_marks, ticker_map):
                taken = {r[0] for r in conn.execute(select(tbl.c.instrument_key).where(tbl.c.instrument_key == k))}
                if tbl is ticker_map and taken:
                    conn.execute(delete(tbl).where(tbl.c.instrument_key == old))
                    continue
                if tbl is own_marks:
                    days = [r[0] for r in conn.execute(select(own_marks.c.day).where(own_marks.c.instrument_key == k))]
                    if days:
                        conn.execute(delete(own_marks).where(own_marks.c.instrument_key == old,
                                                             own_marks.c.day.in_(days)))
                conn.execute(update(tbl).where(tbl.c.instrument_key == old).values(instrument_key=k))
    return n


REPAIRED = " (repaired)"


def holding_withdrawal_plan(engine: Engine) -> list:
    """For each holding withdrawal still stored as a cash movement of 0 ('Withdrawal: BTC'): the holding
    it moves and how many units (all held in the account that day), or why it can't be worked out."""
    t = transactions
    moves = ("buy", "sell", "transfer_in", "transfer_out", "corporate_action")
    out = []
    with engine.connect() as conn:
        rows = conn.execute(select(t.c.id, t.c.account_id, t.c.trade_date, t.c.description)
                            .where(t.c.tx_type == "withdrawal", t.c.amount == 0, t.c.instrument_key.is_(None),
                                   t.c.description.like("Withdrawal: %"))).all()
        for i, acct, d, desc in rows:
            sym = desc.split(": ", 1)[1].strip()
            keys = {k for (k,) in conn.execute(select(t.c.instrument_key).distinct()
                                               .where(t.c.account_id == acct, t.c.symbol == sym,
                                                      t.c.instrument_key.isnot(None)))}
            rec = dict(id=i, account_id=acct, trade_date=d, symbol=sym, key=None, units=None, reason="")
            if len(keys) != 1:
                rec["reason"] = f"{len(keys)} holdings called {sym} in this account"
            else:
                rec["key"] = next(iter(keys))
                rec["units"] = sum(q or 0.0 for (q,) in conn.execute(
                    select(t.c.quantity).where(t.c.account_id == acct, t.c.instrument_key == rec["key"],
                                               t.c.trade_date <= d, t.c.tx_type.in_(moves))))
                if rec["units"] <= 1e-12:
                    rec["reason"] = f"no {sym} held in this account on that day"
            out.append(rec)
    return out


def fix_holding_withdrawals(engine: Engine) -> int:
    """A Swissquote 'Withdrawal' (or 'Deposit') of a holding with no money — e.g. crypto sent to your other
    account — used to be stored as a cash movement of 0 ('Withdrawal: BTC'), so the coins never left the
    account. Turn each into the holding moving out of the account: all the units of that symbol held in
    the account that day. If the same move was imported since by the fixed reader, the repaired copy is
    dropped instead. Idempotent; returns the number of rows changed."""
    n = 0
    t = transactions
    plan = [p for p in holding_withdrawal_plan(engine) if not p["reason"]]
    with engine.begin() as conn:
        for p in plan:
            conn.execute(update(t).where(t.c.id == p["id"]).values(
                tx_type="transfer_out", instrument_key=p["key"], symbol=p["symbol"], quantity=-p["units"],
                description=f"Withdrawal: {p['units']:g} {p['symbol']}{REPAIRED}"))
            n += 1
        # a later re-import of the same statement brings the move in again: keep that one
        rep = conn.execute(select(t.c.id, t.c.account_id, t.c.trade_date, t.c.instrument_key, t.c.quantity)
                           .where(t.c.tx_type == "transfer_out", t.c.description.like(f"%{REPAIRED}"))).all()
        for i, acct, d, key, q in rep:
            twin = conn.execute(select(t.c.id).where(
                t.c.account_id == acct, t.c.trade_date == d, t.c.instrument_key == key, t.c.id != i,
                t.c.tx_type == "transfer_out", t.c.description.like("Withdrawal: %"),
                t.c.description.notlike(f"%{REPAIRED}"))).first()
            if twin is not None:
                conn.execute(delete(t).where(t.c.id == i))
                n += 1
    return n


def fix_ibkr_fx(engine: Engine) -> int:
    """IBKR currency conversions read from PDFs before the fix kept one side only (and, where the
    Forex table has no C. Price column, the commission as that side's amount). Rebuild each from its
    stored quantity and rate: the other side's amount (−quantity × rate), the bought/sold currency's
    side and the commission, with the ids today's reader gives, so a later re-read matches them.
    Runs once per row: a row whose bought/sold side is already there is left alone. Returns rows changed."""
    from core.models import Transaction
    from core.parsers.ibkr_pdf import fx_legs
    with engine.begin() as conn:
        rows = conn.execute(
            select(transactions.c.id, transactions.c.account_id, transactions.c.import_id, transactions.c.trade_date,
                   transactions.c.currency, transactions.c.quantity, transactions.c.price, transactions.c.amount,
                   transactions.c.fees, transactions.c.description, transactions.c.fingerprint,
                   accounts.c.account_ref, accounts.c.base_currency)
            .select_from(transactions.join(accounts, accounts.c.id == transactions.c.account_id)
                         .join(imports, imports.c.id == transactions.c.import_id))
            .where(and_(accounts.c.bank == "IBKR", transactions.c.tx_type == "fx",
                        imports.c.parser == "ibkr_activity_pdf"))
            .order_by(transactions.c.id)).fetchall()
        if not rows:
            return 0
        have = {}
        for r in conn.execute(select(transactions.c.account_id, transactions.c.fingerprint)
                              .where(transactions.c.account_id.in_({r.account_id for r in rows}))):
            have.setdefault(r.account_id, set()).add(r.fingerprint)
        seen, changed = {}, 0
        for r in rows:
            sym = (r.description or "")[3:] if (r.description or "").startswith("FX ") else ""
            if len(sym) != 7 or sym[3] != "." or r.currency != sym[4:7] or r.quantity is None or r.price is None:
                continue                                    # not an old one-sided row (or a side already split off)
            qty, price, old = float(r.quantity), float(r.price), float(r.amount or 0)
            proceeds = round(-qty * price, 2)
            comm = old if abs(old - proceeds) > 0.05 else float(r.fees or 0)
            legs = fx_legs(r.trade_date, sym, qty, price, proceeds, comm, r.base_currency or "GBP")
            fps = []
            for t in legs:                                  # same occurrence count as statement_fingerprints
                base_fp = t.fingerprint(r.account_ref)
                n = seen.get((r.import_id, base_fp), 0)
                seen[(r.import_id, base_fp)] = n + 1
                fps.append(base_fp if n == 0 else hashlib.sha256(f"{base_fp}#{n}".encode()).hexdigest()[:32])
            mine = have.setdefault(r.account_id, set())
            if fps[1] in mine:
                continue                                    # already repaired
            conn.execute(update(transactions).where(transactions.c.id == r.id)
                         .values(amount=proceeds, fees=None, fingerprint=fps[0]))
            conn.execute(update(tx_labels).where(and_(tx_labels.c.account_id == r.account_id,
                                                      tx_labels.c.fingerprint == r.fingerprint))
                         .values(fingerprint=fps[0]))
            mine.discard(r.fingerprint)
            mine.add(fps[0])
            for t, fp in zip(legs[1:], fps[1:]):
                conn.execute(insert(transactions).values(
                    account_id=r.account_id, import_id=r.import_id, fingerprint=fp, trade_date=r.trade_date,
                    tx_type=t.tx_type, description=t.description, currency=t.currency, amount=t.amount))
                mine.add(fp)
            changed += 1
        return changed


def fix_split_prices(engine: Engine) -> int:
    from core.price_store import fix_double_split_adjustments
    return fix_double_split_adjustments(engine)


def _repairs(engine: Engine) -> dict:
    """Run every repair; {repair: rows changed, or the error}."""
    out = {}
    for fix in (fix_saxo_option_keys, fix_holding_withdrawals, fix_ibkr_fx, fix_split_prices):
        try:
            out[fix.__name__] = fix(engine)
        except Exception as e:  # noqa: BLE001 - a repair never stops the app
            out[fix.__name__] = f"failed: {type(e).__name__}: {e}"
            print(f"[db] {fix.__name__} failed: {e!r}")
    try:                                            # repairs may rename marks: read them again
        from core import own_marks
        own_marks._forget(engine)
    except Exception:  # noqa: BLE001
        pass
    return out


run_repairs = _repairs


def init_schema(engine: Engine) -> None:
    if engine.dialect.name == "postgresql":
        try:
            if _pg_schema_current(engine):
                _repairs(engine)             # cheap, and must run even when the schema is already current
                return
        except Exception as e:  # noqa: BLE001 - the full check below is always safe
            print(f"[db] quick schema check failed ({type(e).__name__}), running the full check")
    metadata.create_all(engine)
    _add_missing_columns(engine)
    _repairs(engine)
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            for name in ALL_TABLES:
                conn.execute(text(f'alter table public."{name}" enable row level security'))
            # migrations (idempotent)
            conn.execute(text('alter table public.positions alter column quantity drop not null'))
            conn.execute(text('alter table public.opening_lots alter column gbp_cost drop not null'))


# --------------------------------------------------------------------------- #
# Import a confirmed statement
# --------------------------------------------------------------------------- #
class DuplicateImport(Exception):
    pass


def get_or_create_account(conn, bank: str, account_ref: str, base_currency: Optional[str]) -> int:
    row = conn.execute(
        select(accounts.c.id).where(and_(accounts.c.bank == bank, accounts.c.account_ref == account_ref))
    ).first()
    if row:
        if base_currency:     # refresh what the latest statement implies (your own setting overrides it)
            conn.execute(update(accounts).where(accounts.c.id == row.id).values(base_currency=base_currency))
        return row.id
    return conn.execute(
        insert(accounts).values(bank=bank, account_ref=account_ref, base_currency=base_currency)
        .returning(accounts.c.id)
    ).scalar_one()


def statement_fingerprints(st: ParsedStatement):
    """(transaction, fingerprint) pairs. Identical rows within one statement are
    real repeats (e.g. two equal fills on one day), so the 2nd, 3rd... copy gets
    an occurrence suffix. Re-importing the same rows later yields the same
    fingerprints, which is what marks them as duplicates."""
    seen = {}
    out = []
    for t in st.transactions:
        base = t.fingerprint(st.account_ref)
        n = seen.get(base, 0)
        seen[base] = n + 1
        fp = base if n == 0 else hashlib.sha256(f"{base}#{n}".encode()).hexdigest()[:32]
        out.append((t, fp))
    return out


def _legacy_fp(t, account_ref: str) -> Optional[str]:
    """The fingerprint an earlier version of the parser gave this transaction."""
    if not t.legacy_external_id:
        return None
    import dataclasses
    return dataclasses.replace(t, external_id=t.legacy_external_id).fingerprint(account_ref)


def _content_key(trade_date, tx_type, currency, amount, instrument_key, quantity) -> tuple:
    return (str(pd.Timestamp(trade_date).date()), tx_type, currency, round(float(amount or 0), 2),
            instrument_key or "", round(float(quantity or 0), 6))


def _match_legacy(conn, account_id: Optional[int], st: ParsedStatement, fps, existing: set) -> list:
    """Rows saved by an earlier version of the parser (different fingerprint) that are the
    same transactions as rows in this file: (new fingerprint, saved fingerprint) pairs.
    Matched on content — date, type, currency, amount, security, quantity — one to one, and
    only against saved rows this file doesn't already match, so nothing gets cross-wired
    even if rows moved in the file. Prefers the saved row with the old-style id."""
    if account_id is None:
        return []
    todo = [(t, fp) for t, fp in fps if fp not in existing and t.legacy_external_id]
    if not todo:
        return []
    current = {fp for _, fp in fps}
    pool = {}
    for r in conn.execute(select(transactions.c.fingerprint, transactions.c.trade_date, transactions.c.tx_type,
                                 transactions.c.currency, transactions.c.amount, transactions.c.instrument_key,
                                 transactions.c.quantity).where(transactions.c.account_id == account_id)
                          .order_by(transactions.c.id)):
        if r.fingerprint in current:
            continue
        k = _content_key(r.trade_date, r.tx_type, r.currency, r.amount, r.instrument_key, r.quantity)
        pool.setdefault(k, []).append(r.fingerprint)
    pairs = []
    for t, fp in todo:
        cands = pool.get(_content_key(t.trade_date, t.tx_type, t.currency, t.amount, t.instrument_key, t.quantity))
        if not cands:
            continue
        old = _legacy_fp(t, st.account_ref)
        pick = old if old in cands else cands[0]
        cands.remove(pick)
        pairs.append((fp, pick))
    return pairs


def _remap_legacy(conn, account_id: int, st: ParsedStatement, fps, existing: set) -> int:
    """Move matched earlier-version rows (and their labels) to the current fingerprint, so
    they're recognised as already imported. Returns rows moved."""
    pairs = _match_legacy(conn, account_id, st, fps, existing)
    for fp, old in pairs:
        conn.execute(update(transactions).where(and_(transactions.c.account_id == account_id,
                                                     transactions.c.fingerprint == old)).values(fingerprint=fp))
        lw = and_(tx_labels.c.account_id == account_id, tx_labels.c.fingerprint == old)
        if conn.execute(select(tx_labels.c.fingerprint).where(lw)).first():
            if conn.execute(select(tx_labels.c.fingerprint).where(and_(tx_labels.c.account_id == account_id,
                                                                      tx_labels.c.fingerprint == fp))).first():
                conn.execute(delete(tx_labels).where(lw))
            else:
                conn.execute(update(tx_labels).where(lw).values(fingerprint=fp))
        existing.discard(old)
        existing.add(fp)
    return len(pairs)


def _notes_plan(conn, account_id: Optional[int], fps) -> dict:
    """What your comments in the file would do: become labels (no label yet / same text),
    or be skipped because you've set a different label in the app."""
    labels = {}
    if account_id is not None:
        labels = {r.fingerprint: r.label for r in conn.execute(
            select(tx_labels.c.fingerprint, tx_labels.c.label).where(tx_labels.c.account_id == account_id))}
    add, same, differ = [], 0, 0
    for t, fp in fps:
        if not t.note:
            continue
        cur = labels.get(fp)
        if cur is None or not str(cur).strip():
            add.append((fp, t.note))
        elif str(cur).strip() == t.note.strip():
            same += 1
        else:
            differ += 1
    return {"add": add, "same": same, "differ": differ}


def _existing_fingerprints(conn, account_id: Optional[int]) -> set:
    if account_id is None:
        return set()
    return {r.fingerprint for r in conn.execute(
        select(transactions.c.fingerprint).where(transactions.c.account_id == account_id))}


def preview_transactions(engine: Engine, st: ParsedStatement) -> dict:
    """How many of this statement's transactions are new vs already imported."""
    with engine.connect() as conn:
        row = conn.execute(select(accounts.c.id).where(
            and_(accounts.c.bank == st.bank, accounts.c.account_ref == st.account_ref))).first()
        existing = _existing_fingerprints(conn, row.id if row else None)
        fps = statement_fingerprints(st)
        pairs = _match_legacy(conn, row.id if row else None, st, fps, existing)
        moved = {fp: old for fp, old in pairs}
        dup = sum(1 for _, fp in fps if fp in existing or fp in moved)
        # comments are planned against labels saved under either fingerprint
        notes = _notes_plan(conn, row.id if row else None, [(t, moved.get(fp, fp)) for t, fp in fps])
    return {"total": len(fps), "duplicates": dup, "new": len(fps) - dup,
            "notes": sum(1 for t, _ in fps if t.note), "notes_to_labels": len(notes["add"]),
            "notes_same": notes["same"], "notes_differ": notes["differ"]}


def find_duplicate_transactions(engine: Engine) -> pd.DataFrame:
    """Transactions that look the same (account, date, type, currency, amount,
    instrument) but came from DIFFERENT imports, e.g. the same trade in two
    differently shaped exports. Repeats within one import are real and ignored.
    Returns all rows of each such group; `keep` marks the copy that stays."""
    df = all_transactions(engine)
    if df.empty:
        return df
    df["amount_r"] = df["amount"].round(2)
    key = ["account_id", "trade_date", "tx_type", "currency", "amount_r", "instrument_key"]
    df["instrument_key"] = df["instrument_key"].fillna("")
    g = df.groupby(key, dropna=False)
    df["n_imports"] = g["import_id"].transform("nunique")
    dup = df[df["n_imports"] > 1].copy()
    if dup.empty:
        return dup
    # within a group keep as many rows as the largest single import has; the rest are extra
    dup["rank_in_import"] = dup.groupby(key + ["import_id"], dropna=False).cumcount()
    dup = dup.sort_values(["import_id", "id"])
    dup["keep"] = ~dup.duplicated(key + ["rank_in_import"], keep="first")
    return dup.sort_values(key + ["id"]).drop(columns=["amount_r", "n_imports", "rank_in_import"])


def remove_transactions(engine: Engine, ids) -> int:
    ids = [int(i) for i in ids]
    if not ids:
        return 0
    with engine.begin() as conn:
        return conn.execute(delete(transactions).where(transactions.c.id.in_(ids))).rowcount


def save_statement(engine: Engine, st: ParsedStatement, file_name: str, file_sha256: str,
                   parser: str, storage_path: Optional[str] = None) -> dict:
    """Write a parsed + confirmed statement in one transaction.

    Returns counts. Raises DuplicateImport if this exact file was saved before.
    Transactions already present (overlapping statement periods) are skipped.
    """
    with engine.begin() as conn:
        if conn.execute(select(imports.c.id).where(imports.c.file_sha256 == file_sha256)).first():
            raise DuplicateImport(file_name)

        is_new = conn.execute(select(accounts.c.id).where(
            and_(accounts.c.bank == st.bank, accounts.c.account_ref == st.account_ref))).first() is None
        account_id = get_or_create_account(conn, st.bank, st.account_ref, st.base_currency)
        if is_new and getattr(st, "wrapper", None):      # e.g. an HL ISA: tax treatment from the file
            conn.execute(insert(account_settings).values(account_id=account_id, wrapper=st.wrapper))
        totals = {
            "statement": st.totals,
            "fx_to_base": st.fx_to_base,
            "checks": [
                {"name": c.name, "expected": c.expected, "actual": c.actual, "status": c.status}
                for c in st.checks
            ],
            "warnings": st.warnings,
            "rebuild_from_history": bool(getattr(st, "rebuild_from_history", False)),
            "files": getattr(st, "files", []),
            "file_shas": getattr(st, "file_shas", []),
        }
        import_id = conn.execute(
            insert(imports).values(
                account_id=account_id, period_start=st.period_start, period_end=st.period_end,
                file_name=file_name, file_sha256=file_sha256, parser=parser,
                totals_json=json.dumps(totals, default=str), storage_path=storage_path,
            ).returning(imports.c.id)
        ).scalar_one()

        if st.positions:
            conn.execute(insert(positions), [
                dict(import_id=import_id, account_id=account_id, as_of=st.period_end,
                     instrument_key=p.instrument_key, symbol=p.symbol, isin=p.isin,
                     description=p.description, asset_class=p.asset_class, currency=p.currency,
                     quantity=p.quantity, multiplier=p.multiplier, cost_basis=p.cost_basis,
                     close_price=p.close_price, market_value=p.market_value)
                for p in st.positions
            ])
        if st.cash:
            conn.execute(insert(cash_balances), [
                dict(import_id=import_id, account_id=account_id, as_of=st.period_end,
                     currency=c.currency, amount=c.amount)
                for c in st.cash
            ])

        existing = _existing_fingerprints(conn, account_id)
        fps = statement_fingerprints(st)
        remapped = _remap_legacy(conn, account_id, st, fps, existing)
        new_tx = []
        for t, fp in fps:
            if fp in existing:
                continue
            existing.add(fp)
            new_tx.append(dict(
                account_id=account_id, import_id=import_id, fingerprint=fp,
                trade_date=t.trade_date, settle_date=t.settle_date, tx_type=t.tx_type,
                instrument_key=t.instrument_key, symbol=t.symbol, description=t.description,
                currency=t.currency, quantity=t.quantity, price=t.price, amount=t.amount,
                fees=t.fees, realized_pnl=t.realized_pnl,
            ))
        if new_tx:
            conn.execute(insert(transactions), new_tx)

        if getattr(st, "rebuild_from_history", False):
            _rebuild_account(conn, account_id)

        # your comments in the file become labels where you haven't set one in the app
        notes = _notes_plan(conn, account_id, fps)
        for fp, text in notes["add"]:
            w = and_(tx_labels.c.account_id == account_id, tx_labels.c.fingerprint == fp)
            if conn.execute(select(tx_labels.c.fingerprint).where(w)).first():
                conn.execute(update(tx_labels).where(w).values(label=text, updated_at=_now()))
            else:
                conn.execute(insert(tx_labels).values(account_id=account_id, fingerprint=fp, label=text))

    return {
        "import_id": import_id,
        "positions": len(st.positions),
        "cash": len(st.cash),
        "transactions_new": len(new_tx),
        "transactions_skipped": len(st.transactions) - len(new_tx),
        "transactions_rematched": remapped,
        "labels_from_comments": len(notes["add"]),
        "comments_kept_app_label": notes["differ"],
    }


def _rebuild_account(conn, account_id: int) -> None:
    """Holdings and cash rebuilt from the account's full saved history (for exports that
    don't give them, e.g. HL). Written to the account's latest import."""
    from core.models import Transaction
    from core.parsers.hl import rebuild
    rows = conn.execute(select(transactions).where(transactions.c.account_id == account_id)).mappings().all()
    txs = [Transaction(r["trade_date"], r["tx_type"], r["currency"], r["amount"] or 0.0,
                       instrument_key=r["instrument_key"], symbol=r["symbol"], quantity=r["quantity"],
                       price=r["price"]) for r in rows]
    latest = conn.execute(select(imports.c.id, imports.c.period_end).where(imports.c.account_id == account_id)
                          .order_by(imports.c.period_end.desc(), imports.c.id.desc())).first()
    if latest is None:
        return
    pos, cash, _ = rebuild(txs)
    as_of = max((t.trade_date for t in txs), default=latest.period_end)
    conn.execute(delete(positions).where(positions.c.account_id == account_id))
    conn.execute(delete(cash_balances).where(cash_balances.c.account_id == account_id))
    if pos:
        conn.execute(insert(positions), [
            dict(import_id=latest.id, account_id=account_id, as_of=as_of, instrument_key=p.instrument_key,
                 symbol=p.symbol, isin=None, description=p.description, asset_class="", currency=p.currency,
                 quantity=p.quantity, multiplier=1.0, cost_basis=p.cost_basis, close_price=p.close_price,
                 market_value=p.market_value) for p in pos])
    ccy = rows[0]["currency"] if rows else "GBP"
    conn.execute(insert(cash_balances).values(import_id=latest.id, account_id=account_id, as_of=as_of,
                                              currency=ccy, amount=cash))


def delete_import(engine: Engine, import_id: int) -> None:
    """Undo an import: its positions/cash go (cascade); its transactions too."""
    with engine.begin() as conn:
        acc = conn.execute(select(imports.c.account_id, imports.c.totals_json).where(imports.c.id == import_id)).first()
        conn.execute(delete(transactions).where(transactions.c.import_id == import_id))
        conn.execute(delete(positions).where(positions.c.import_id == import_id))
        conn.execute(delete(cash_balances).where(cash_balances.c.import_id == import_id))
        conn.execute(delete(imports).where(imports.c.id == import_id))
        if acc and '"rebuild_from_history": true' in (acc.totals_json or ""):
            _rebuild_account(conn, acc.account_id)


# --------------------------------------------------------------------------- #
# Reads
# --------------------------------------------------------------------------- #
def _latest_import_ids(conn):
    """Latest import (by statement end date, then id) for each account."""
    sub = (
        select(imports.c.account_id, func.max(imports.c.period_end).label("pe"))
        .group_by(imports.c.account_id).subquery()
    )
    rows = conn.execute(
        select(imports.c.account_id, func.max(imports.c.id).label("iid"))
        .join(sub, and_(imports.c.account_id == sub.c.account_id, imports.c.period_end == sub.c.pe))
        .group_by(imports.c.account_id)
    ).all()
    return [r.iid for r in rows]


def account_name():
    """Your name for the account if set, else '<bank> <reference>'. Needs account_settings joined."""
    from sqlalchemy import case
    default = case((accounts.c.account_ref.like("Swissquote%"), accounts.c.account_ref),
                   else_=accounts.c.bank + " " + accounts.c.account_ref)
    return func.coalesce(func.nullif(func.trim(account_settings.c.display_name), ""), default).label("account_name")


def _acc(join_from, fk):
    """join_from ⋈ accounts ⟕ account_settings."""
    return (join_from.join(accounts, fk == accounts.c.id)
            .outerjoin(account_settings, account_settings.c.account_id == accounts.c.id))


def current_positions(engine: Engine) -> pd.DataFrame:
    with engine.connect() as conn:
        ids = _latest_import_ids(conn)
        if not ids:
            return pd.DataFrame()
        q = (
            select(positions, accounts.c.bank, accounts.c.account_ref, account_name())
            .select_from(_acc(positions, positions.c.account_id))
            .where(positions.c.import_id.in_(ids))
        )
        return pd.read_sql(q, conn)


def current_cash(engine: Engine) -> pd.DataFrame:
    with engine.connect() as conn:
        ids = _latest_import_ids(conn)
        if not ids:
            return pd.DataFrame()
        q = (
            select(cash_balances, accounts.c.bank, accounts.c.account_ref, account_name())
            .select_from(_acc(cash_balances, cash_balances.c.account_id))
            .where(cash_balances.c.import_id.in_(ids))
        )
        return pd.read_sql(q, conn)


def read_table(engine: Engine, table: Table) -> pd.DataFrame:
    with engine.connect() as conn:
        return pd.read_sql(select(table), conn)


def list_imports(engine: Engine) -> pd.DataFrame:
    with engine.connect() as conn:
        q = (
            select(imports.c.id, accounts.c.bank, accounts.c.account_ref, account_name(), imports.c.period_start,
                   imports.c.period_end, imports.c.file_name, imports.c.imported_at)
            .select_from(_acc(imports, imports.c.account_id))
            .order_by(imports.c.imported_at.desc())
        )
        return pd.read_sql(q, conn)


def all_transactions(engine: Engine) -> pd.DataFrame:
    with engine.connect() as conn:
        q = (
            select(transactions, accounts.c.bank, accounts.c.account_ref, account_name())
            .select_from(_acc(transactions, transactions.c.account_id))
            .order_by(transactions.c.trade_date)
        )
        return pd.read_sql(q, conn)


# --------------------------------------------------------------------------- #
# Writes for user-maintained tables (mapping, overrides, notes, manual items)
# --------------------------------------------------------------------------- #
def upsert_ticker(engine: Engine, instrument_key: str, yahoo_ticker: Optional[str],
                  display_name: Optional[str] = None, price_divisor: float = 1.0,
                  source: str = "manual") -> None:
    values = dict(yahoo_ticker=yahoo_ticker or None, display_name=display_name,
                  price_divisor=price_divisor or 1.0, source=source, updated_at=_now())
    with engine.begin() as conn:
        exists = conn.execute(
            select(ticker_map.c.instrument_key).where(ticker_map.c.instrument_key == instrument_key)
        ).first()
        if exists:
            conn.execute(update(ticker_map).where(ticker_map.c.instrument_key == instrument_key).values(**values))
        else:
            conn.execute(insert(ticker_map).values(instrument_key=instrument_key, **values))


def upsert_note(engine: Engine, instrument_key: str, note: str, tags: str) -> None:
    with engine.begin() as conn:
        exists = conn.execute(select(notes.c.instrument_key).where(notes.c.instrument_key == instrument_key)).first()
        values = dict(note=note or None, tags=tags or None, updated_at=_now())
        if exists:
            conn.execute(update(notes).where(notes.c.instrument_key == instrument_key).values(**values))
        else:
            conn.execute(insert(notes).values(instrument_key=instrument_key, **values))


def record_valuations(engine: Engine) -> int:
    """Keep each illiquid holding's current value in its valuation history (one value per day: a later
    mark on the same day replaces it). Returns the number of values written."""
    n = 0
    with engine.begin() as conn:
        items = conn.execute(select(manual_items.c.id, manual_items.c.value, manual_items.c.valued_on)
                             .where(and_(manual_items.c.kind == "illiquid", manual_items.c.valued_on.isnot(None)))
                             ).all()
        have = {(r.item_id, pd.Timestamp(r.valued_on).date()): r.value for r in conn.execute(
            select(valuation_history.c.item_id, valuation_history.c.valued_on, valuation_history.c.value)).all()}
        for it in items:
            if it.value is None:
                continue
            k = (it.id, pd.Timestamp(it.valued_on).date())
            if k not in have:
                conn.execute(insert(valuation_history).values(item_id=k[0], valued_on=k[1], value=float(it.value)))
                n += 1
            elif abs(float(have[k]) - float(it.value)) > 0.005:
                conn.execute(update(valuation_history).where(and_(valuation_history.c.item_id == k[0],
                                                                  valuation_history.c.valued_on == k[1]))
                             .values(value=float(it.value)))
                n += 1
    return n


def save_valuation_history(engine: Engine, item_id: int, rows: pd.DataFrame):
    """Replace one holding's valuation history with these rows (valued_on, value, notes). Returns the
    latest (date, value), or None."""
    clean = []
    for r in rows.to_dict("records"):
        d, v = r.get("valued_on"), r.get("value")
        if d is None or v is None or pd.isna(d) or pd.isna(v):
            continue
        clean.append(dict(item_id=int(item_id), valued_on=pd.Timestamp(d).date(), value=float(v),
                          notes=r.get("notes") if isinstance(r.get("notes"), str) and r.get("notes") else None))
    by_day = {c["valued_on"]: c for c in clean}                 # one value per day: the last one entered
    with engine.begin() as conn:
        conn.execute(delete(valuation_history).where(valuation_history.c.item_id == int(item_id)))
        if by_day:
            conn.execute(insert(valuation_history), list(by_day.values()))
    if not by_day:
        return None
    d = max(by_day)
    return d, by_day[d]["value"]


def replace_rows(engine: Engine, table: Table, df: pd.DataFrame, key: str = "id") -> None:
    """Persist an edited data_editor frame for a simple table: rows with an id are
    updated, rows without are inserted, ids no longer present are deleted."""
    cols = [c.name for c in table.columns]
    with engine.begin() as conn:
        existing = {r[0] for r in conn.execute(select(table.c[key]))}
        keep = set()
        for rec in df.to_dict("records"):
            rec = {k: (None if pd.isna(v) else v) for k, v in rec.items() if k in cols}
            rid = rec.pop(key, None)
            if rid is not None and int(rid) in existing:
                keep.add(int(rid))
                conn.execute(update(table).where(table.c[key] == int(rid)).values(**rec))
            else:
                conn.execute(insert(table).values(**rec))
        gone = existing - keep
        if gone:
            conn.execute(delete(table).where(table.c[key].in_(gone)))


def account_wrappers(engine: Engine) -> pd.DataFrame:
    with engine.connect() as conn:
        q = (select(accounts.c.id.label("account_id"), accounts.c.bank, accounts.c.account_ref, account_name(),
                    func.coalesce(account_settings.c.wrapper, "taxable").label("wrapper"))
             .select_from(accounts.outerjoin(account_settings, account_settings.c.account_id == accounts.c.id)))
        return pd.read_sql(q, conn)


def accounts_overview(engine: Engine) -> pd.DataFrame:
    """One row per account with your settings and what the statements say."""
    with engine.connect() as conn:
        last = (select(imports.c.account_id, func.min(imports.c.period_start).label("history_from"),
                       func.max(imports.c.period_end).label("latest_statement"),
                       func.count(imports.c.id).label("statements"))
                .group_by(imports.c.account_id).subquery())
        q = (select(accounts.c.id.label("account_id"), accounts.c.bank, accounts.c.account_ref,
                    account_settings.c.display_name,
                    accounts.c.base_currency.label("statement_base_currency"),
                    account_settings.c.base_currency.label("base_currency"),
                    func.coalesce(account_settings.c.wrapper, "taxable").label("wrapper"),
                    account_settings.c.owner,
                    last.c.history_from, last.c.latest_statement, last.c.statements)
             .select_from(accounts.outerjoin(account_settings, account_settings.c.account_id == accounts.c.id)
                          .outerjoin(last, last.c.account_id == accounts.c.id))
             .order_by(accounts.c.bank, accounts.c.account_ref))
        return pd.read_sql(q, conn)


def save_account_settings(engine: Engine, account_id: int, display_name: Optional[str] = None,
                          base_currency: Optional[str] = None, wrapper: Optional[str] = None,
                          owner: Optional[str] = None) -> None:
    vals = {"display_name": (display_name or "").strip() or None,
            "base_currency": (base_currency or "").strip().upper() or None,
            "owner": (owner or "").strip() or None}
    if wrapper:
        vals["wrapper"] = wrapper
    with engine.begin() as conn:
        w = account_settings.c.account_id == account_id
        if conn.execute(select(account_settings.c.account_id).where(w)).first():
            conn.execute(update(account_settings).where(w).values(**vals))
        else:
            conn.execute(insert(account_settings).values(account_id=account_id, **{"wrapper": "taxable", **vals}))


def set_wrapper(engine: Engine, account_id: int, wrapper: str) -> None:
    with engine.begin() as conn:
        if conn.execute(select(account_settings.c.account_id).where(account_settings.c.account_id == account_id)).first():
            conn.execute(update(account_settings).where(account_settings.c.account_id == account_id).values(wrapper=wrapper))
        else:
            conn.execute(insert(account_settings).values(account_id=account_id, wrapper=wrapper))


def payments(engine: Engine) -> pd.DataFrame:
    """Deposits, withdrawals and card expenses across all accounts, with any saved label."""
    with engine.connect() as conn:
        q = (select(transactions.c.id, transactions.c.account_id, transactions.c.fingerprint,
                    transactions.c.trade_date, transactions.c.tx_type, transactions.c.currency, transactions.c.amount,
                    transactions.c.description, accounts.c.bank, accounts.c.account_ref, account_name(),
                    tx_labels.c.label, tx_labels.c.category)
             .select_from(_acc(transactions, transactions.c.account_id))
             .outerjoin(tx_labels, and_(tx_labels.c.account_id == transactions.c.account_id,
                                        tx_labels.c.fingerprint == transactions.c.fingerprint))
             .where(transactions.c.tx_type.in_(["deposit", "withdrawal", "expense"]))
             .order_by(transactions.c.trade_date.desc()))
        return pd.read_sql(q, conn)


def set_other_account_currency(engine: Engine, name: str, ccy: Optional[str]) -> None:
    ccy = (ccy or "").strip().upper() or None
    with engine.begin() as conn:
        w = other_accounts.c.name == name
        if conn.execute(select(other_accounts.c.name).where(w)).first():
            conn.execute(update(other_accounts).where(w).values(base_currency=ccy))
        else:
            conn.execute(insert(other_accounts).values(name=name, base_currency=ccy))


def set_other_account_owner(engine: Engine, name: str, owner: Optional[str]) -> None:
    owner = (owner or "").strip() or None
    with engine.begin() as conn:
        w = other_accounts.c.name == name
        if conn.execute(select(other_accounts.c.name).where(w)).first():
            conn.execute(update(other_accounts).where(w).values(owner=owner))
        else:
            conn.execute(insert(other_accounts).values(name=name, owner=owner))


def owner_map(engine: Engine) -> Dict[str, str]:
    """{account name as shown: owner} for statement accounts and Other-holdings accounts.
    Accounts without an owner are yours personally (not in the map)."""
    out = {}
    acc = accounts_overview(engine)
    for r in acc.itertuples():
        if isinstance(r.owner, str) and r.owner.strip():
            for n in (r.display_name, r.account_ref, f"{r.bank} {r.account_ref}"):
                if isinstance(n, str) and n.strip():
                    out[n.strip()] = r.owner.strip()
    oth = read_table(engine, other_accounts)
    for r in oth.itertuples():
        if isinstance(getattr(r, "owner", None), str) and r.owner.strip():
            out[r.name.strip()] = r.owner.strip()
    return out


SYNC_NOTE = "Cost = paid in minus distributions (from payments). Enter the value when you get a valuation."


def sync_illiquid(engine: Engine, items: List[dict]) -> int:
    """Keep 'illiquid' rows in manual_items in step with payments categorised as illiquid
    investments (e.g. private-equity capital calls). items: label, currency, cost, last_date.
    One row per fund (matched by name). New rows start valued at cost. Later, the cost
    follows the payments; the value follows too unless you've entered a valuation of your
    own (value != previous cost). Extra rows for the same fund that this sync created
    earlier (e.g. one per payment currency) are merged away. Returns rows changed."""
    from core.payments import fund_key
    n = 0
    with engine.begin() as conn:
        rows = conn.execute(select(manual_items).where(manual_items.c.kind == "illiquid")).mappings().all()
        by_key = {}
        for r in rows:
            by_key.setdefault(fund_key(r["label"]), []).append(r)
        for it in items:
            cost = round(float(it["cost"]), 2)
            same = by_key.get(it.get("key") or fund_key(it["label"]), [])
            keep = next((r for r in same if r["currency"] == it["currency"]), same[0] if same else None)
            for r in same:
                if r is not keep and (r["notes"] or "").startswith("Cost = paid in"):
                    conn.execute(delete(manual_items).where(manual_items.c.id == r["id"]))
                    n += 1
            exited = bool(it.get("exited"))
            if keep is None:
                conn.execute(insert(manual_items).values(
                    kind="illiquid", label=it["label"],
                    holder=it.get("holder") or ("Loans" if re.search(r"\bloans?\b", it["label"], re.I) else "Private funds"),
                    currency=it["currency"], value=0.0 if exited else cost, cost_basis=cost,
                    valued_on=it.get("last_date"), active=not exited, notes=SYNC_NOTE,
                    tax_scheme=it.get("tax_scheme") or None))
                n += 1
                continue
            if exited and (keep["active"] or (keep["value"] or 0) != 0):     # sold / exited: no value left
                conn.execute(update(manual_items).where(manual_items.c.id == keep["id"]).values(
                    active=False, value=0.0, valued_on=it.get("last_date")))
                n += 1
            vals = {}
            if (it.get("tax_scheme") or None) != (keep.get("tax_scheme") or None):
                vals["tax_scheme"] = it.get("tax_scheme") or None
            if keep["holder"] == "from payments":    # earlier default -> the bucket name
                vals["holder"] = "Private funds"
            if keep["currency"] != it["currency"]:   # the fund's currency changed: cost (and untouched value) move
                vals["currency"] = it["currency"]
            if keep["cost_basis"] is None or abs(keep["cost_basis"] - cost) > 0.005 or "currency" in vals:
                vals["cost_basis"] = cost
                untouched = keep["cost_basis"] is None or abs((keep["value"] or 0) - keep["cost_basis"]) < 0.005
                if untouched:
                    vals.update(value=cost, valued_on=it.get("last_date"))
            if vals:
                conn.execute(update(manual_items).where(manual_items.c.id == keep["id"]).values(**vals))
                n += 1
    return n


def save_label(engine: Engine, account_id: int, fingerprint: str, label: Optional[str], category: Optional[str]) -> None:
    with engine.begin() as conn:
        w = and_(tx_labels.c.account_id == account_id, tx_labels.c.fingerprint == fingerprint)
        if conn.execute(select(tx_labels.c.fingerprint).where(w)).first():
            conn.execute(update(tx_labels).where(w).values(label=label, category=category, updated_at=_now()))
        else:
            conn.execute(insert(tx_labels).values(account_id=account_id, fingerprint=fingerprint, label=label,
                                                  category=category))


# --------------------------------------------------------------------------- #
# Read cache: the database is far from the app (every query is a round trip), and Streamlit
# re-runs a page on every click. Reads are kept in memory and dropped as soon as anything is
# written (any INSERT/UPDATE/DELETE through SQLAlchemy), or after READ_CACHE_SECONDS anyway.
# --------------------------------------------------------------------------- #
import re as _re
import threading as _threading
import time as _time

from sqlalchemy import event as _event

READ_CACHE_SECONDS = 6 * 3600
_cache: Dict[tuple, tuple] = {}
_cache_lock = _threading.Lock()
_version = [0]
_WRITE_WORDS = ("INSERT", "UPDATE", "DELETE", "ALTER", "CREATE", "DROP", "TRUNCATE")


def data_version() -> int:
    """Goes up whenever something is written; lets callers skip work when nothing changed."""
    return _version[0]


_stats = {"hits": 0, "misses": 0}
_recent_writes: list = []          # the last statements that cleared the read cache (for ?debug=1)


def cache_stats() -> dict:
    return dict(_stats, writes=list(_recent_writes[-8:]))


def clear_read_cache() -> None:
    with _cache_lock:
        _cache.clear()
        _version[0] += 1


# writes to these tables don't change anything the read cache holds (company data is read separately)
_NO_CLEAR = _re.compile(r'^\s*(insert\s+into|update|delete\s+from)\s+"?(public"?\.)?"?(market_cache|price_history|price_history_from|price_splits|own_marks)\b', _re.I)


@_event.listens_for(Engine, "before_cursor_execute")
def _note_writes(conn, cursor, statement, parameters, context, executemany):
    if statement.lstrip()[:8].upper().startswith(_WRITE_WORDS) and not _NO_CLEAR.match(statement):
        conn.info["wrote"] = True
        _recent_writes.append(" ".join(statement.split())[:70])
        del _recent_writes[:-20]
        clear_read_cache()


@_event.listens_for(Engine, "commit")
def _after_commit(conn):
    if conn.info.pop("wrote", False):
        clear_read_cache()


def _cached(fn):
    import functools

    @functools.wraps(fn)
    def wrapper(engine, *args):
        key = (fn.__name__, id(engine)) + tuple(getattr(a, "name", a) for a in args)
        now = _time.monotonic()
        with _cache_lock:
            hit = _cache.get(key)
        if hit and now - hit[0] < READ_CACHE_SECONDS and hit[2] == _version[0]:
            v = hit[1]
            _stats["hits"] += 1
        else:
            _stats["misses"] += 1
            ver = _version[0]
            v = fn(engine, *args)
            with _cache_lock:
                if ver == _version[0]:            # nothing was written while reading
                    _cache[key] = (now, v, ver)
        return v.copy() if isinstance(v, (pd.DataFrame, dict)) else v
    wrapper.uncached = fn
    return wrapper


for _name in ("read_table", "current_positions", "current_cash", "all_transactions", "payments", "list_imports",
              "accounts_overview", "account_wrappers", "owner_map"):
    globals()[_name] = _cached(globals()[_name])


def prefetch(engine: Engine) -> None:
    """Fill the read cache with what most pages need, several queries at a time: each query is a round trip
    to the database, so one after another they add up on the first load. Errors are left for the page to show."""
    from core.bg import pmap
    from core.transfers import warm_fx
    readers = [current_positions, current_cash, payments, list_imports, accounts_overview, account_wrappers, owner_map,
               warm_fx]                          # warm_fx reads the transactions, then fetches exchange rates
    jobs = [lambda f=f: f(engine) for f in readers]
    jobs += [lambda t=t: read_table(engine, t)
             for t in (manual_items, manual_flows, ticker_map, overrides, opening_lots, fund_settings, fund_gains)]

    def run(job):
        try:
            job()
        except Exception:  # noqa: BLE001
            pass
    pmap(run, jobs, workers=8)
