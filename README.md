# Portfolio from statements

Streamlit app that reads raw bank statements (IBKR, Saxo, HL, SQ), builds
positions, cash, cost basis and transactions, stores them in Supabase Postgres,
and values everything live with Yahoo Finance prices. Reporting currency is EUR,
USD or GBP. This app is separate from `portfolio-dashboard` and does not touch it.

## Data rules

- No statements, holdings or credentials in git. `.gitignore` blocks
  `*.csv/*.pdf/*.xlsx` and similar, plus `secrets.toml`. The one exception is
  `tests/fixtures/`, which holds **synthetic** files only.
- Statements are parsed in memory by local code (`core/parsers/`). Nothing is
  sent to Claude or any other service. Only tickers and FX pairs go to Yahoo.
- Nothing is saved until you press **Confirm and save** after reviewing the
  checks against statement totals. Raw files are not stored.

## Layout

```
app.py                     navigation, password gate, currency picker
core/models.py             bank-agnostic Position / Transaction / Cash / Check
core/parsers/ibkr.py       IBKR Activity Statement CSV (section-based)
core/parsers/saxo_pdf.py   Saxo Transaction and balance report PDF (recommended for Saxo)
core/parsers/saxo.py       Saxo Aggregated Amounts Excel (values only, no quantities)
core/parsers/__init__.py   parser registry + format detection
core/db.py                 schema (SQLAlchemy Core) + reads/writes
core/portfolio.py          valuation: live/statement price, FX, overrides, day/MTD
core/prices.py             Yahoo closes + FX (cached 60 s), ticker/ISIN lookup, option chains
core/options.py            option marks: Yahoo bid/ask mid, else Black-Scholes (vol calibrated to quotes)
core/automap.py            finds a Yahoo ticker for every holding (exchange, ISIN, option contract)
views/                     Dashboard, Import, Mapping & overrides, Other holdings
tests/                     pytest, synthetic fixtures only
```

### Tables

| table | what |
|---|---|
| `accounts` | one per bank account |
| `imports` | one per confirmed statement (sha256 blocks re-importing the same file) |
| `positions` | holdings snapshot per import. The current view is the latest import per account |
| `cash_balances` | cash per currency per import |
| `transactions` | trades, dividends, tax, fees, deposits, FX. Duplicates from overlapping statements are skipped on import; a scan on the Import page finds near-duplicates from differently shaped exports |
| `ticker_map` | instrument key (ISIN, or `BANK:symbol`) → Yahoo ticker |
| `overrides` | e.g. corrected cost basis for zero-cost option structures |
| `notes` | note + tags per instrument |
| `manual_items` | "Other" cash and illiquid holdings with manual valuations |

Tables are created automatically on first run. On Postgres, Row Level Security
is enabled with no policies, so Supabase's public REST API can't read anything.
The app connects directly with the database password.

## Live marking

Every holding is meant to be priced live; the dashboard shows a red banner
naming any holding that is still at a statement price.

- **Tickers** are found automatically after each import (and via *Auto-map
  tickers*): exchange suggestion checked for price data in the holding's
  currency, then ISIN search (trying the fund's other venues in that
  currency), then the bank symbol. Only identifiers are sent to Yahoo.
- **Prices** are refreshed every 60 seconds (or on *Refresh prices*); each
  holding shows the date of its price and a stale flag if a live price is
  older than 3 business days.
- **Options** are marked at the Yahoo bid/ask midpoint when quoted; otherwise
  by Black-Scholes with live spot, the 13-week T-bill rate, a per-index
  dividend yield and volatility implied from the live mids of the other
  quoted strikes in the same expiry (falling back to Yahoo's IV field, then
  VIX). In a live test against SPX quotes the fallback came within 0.3-3% of
  the market mid. Index options are European; for American stock options
  Black-Scholes is labelled an approximation.

## Tax (UK) tab

Working figures by UK tax year (6 April - 5 April) in GBP at each transaction
date's rate - not tax advice.

- **Capital gains**: HMRC share matching per security - same day, then the
  next 30 days (earliest first, earlier disposals first), then the Section 104
  pool at average cost. Costs include dealing costs; proceeds are net. Each
  disposal shows its matching trail; CSV download per year.
- **Opening lots** for holdings brought in from elsewhere (CSV import), e.g.
  5 April 2017 rebased values under the 2017 deemed-domicile rebasing. A blank
  quantity is inferred from later sales plus what is still held.
- **Income**: dividends, foreign tax withheld and interest per tax year.
- **Accounts** can be marked ISA / SIPP / exempt and are then left out.
- Not covered yet: options, offshore funds' excess reportable income and
  non-reporting fund gains, currency gains, corporate actions. Saxo PDF trades
  need the Saxo trades export to be linked to securities.

## Local development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
cp .streamlit/secrets.toml.example .streamlit/secrets.toml   # set a password; sqlite url is fine locally
.venv/bin/python -m pytest -q
.venv/bin/streamlit run app.py
```

## Cloud setup (you do these steps; the app never creates accounts)

1. **Supabase**: create a project in an EU region on the free tier. Copy the
   *Session pooler* connection string from Project Settings → Database (Streamlit
   Cloud needs IPv4). Free projects pause after about a week of inactivity, so
   un-pause from the Supabase dashboard if the app can't connect.
2. **GitHub**: push this repo as a new **private** repo.
3. **Streamlit Community Cloud**: New app → this repo → `app.py`. Under
   Settings → Secrets, paste the contents of `secrets.toml.example` with real
   values. Under Settings → Sharing, restrict viewers to your email if your plan
   allows another private app. If it doesn't, the app is public and the app
   password is the only gate, so use a long random one.

## Saxo notes

**Use the "Transaction and balance report" PDF.** It has holdings with
quantity, opening price, current price, market value and ISIN; every booking
with Saxo's Trade ID (used to detect duplicates across reports); and the
account overview. Blocking checks: holdings value per currency sub-account =
Saxo's "Value of positions", each holdings table adds up to its printed total,
and start cash + every booked amount = end cash per sub-account. Options are
keyed by underlying, expiry, strike and put/call (multiplier detected).

The older Excel route is described below; don't import both for the same
period, or transactions appear twice (the duplicate scan would flag them).

### Aggregated Amounts (Excel)

The "Aggregated Amounts" export gives each holding's **value**, not its quantity,
and no ISINs (instruments are keyed by Saxo's UIC). The app stores the value
as of the export date and, once a Yahoo ticker is mapped, moves it with the
price change since then. Cost basis is derived from net cash invested
(buys − sells + fees) and should be checked or overridden. The blocking check
compares holdings + cash + accruals with Saxo's own account value on the last
day. "Cash rebuilt from bookings" is informational: Saxo books month-end
interest and fees a day after its cash snapshot includes them.

## Adding a bank

Write `core/parsers/<bank>.py` exposing `BANK`, `NAME`,
`sniff(raw, file_name)` and `parse(raw, file_name) -> ParsedStatement`. Include `Check`s against the
statement's own totals. Register it in `core/parsers/__init__.py` and add a test
with a synthetic fixture.

## Roadmap

- [x] Repo skeleton, schema, IBKR Activity CSV parser, upload → check → confirm
- [x] Dashboard (net worth, day/MTD, unrealised P&L, movers), mapping, overrides, notes, manual items
- [ ] Validate IBKR parser against a real statement (column names/total rows may differ)
- [x] Saxo parser (Aggregated Amounts Excel), duplicate preview + scan
- [ ] HL parser (PDF), SQ parser
- [ ] One-off import of the existing Excel position list → ticker map + cost basis
- [ ] Rebuild holdings from transactions and reconcile with statement positions
- [ ] Optional: keep originals in a private Supabase storage bucket
