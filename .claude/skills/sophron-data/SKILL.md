---
name: sophron-data
description: Fetch and analyse Sophron research data (daily prices, FX, SEC and ESEF filings with XBRL fundamentals, holding-company NAV and stakes, news and tone, industry cost of capital, hand-entered observations) through the sophron_data layer in this repository, and extend it with new companies, tables or sources. Use when writing analysis code or answering questions that need market or company data, when asked what data exists for a company, or when adding a company, a data source or a table to sophron-data.
---

# Sophron data layer

`sophron_data` collects public financial data into an append-only store that records where
every figure came from and when it became public, and serves every table the same way:
`data.get(table, companies, start=..., end=..., as_of=...)`.

Four ideas cover the whole layer:

| idea | what it is | where |
|---|---|---|
| **company** | an entity with an `id` (`prosus`) and one identifier per source (`tickers`, `lei`, `cik`, `news_query`, `ids`) | `sophron.yaml` |
| **table** | rows about an entity on a date, plus the same provenance columns everywhere | `src/sophron_data/schemas.py` |
| **source** | an adapter that fills tables for every company that has its identifier | `src/sophron_data/collectors/`, `ownership/` |
| **version** | a changed figure is a new row; `as_of=` shows what was public on a day | every table |

Company specifics live in configuration, never in code: adding a company is a YAML entry,
and a source never names a company.

## 1. Get the data

Work in a checkout of the repository: every path in this skill is relative to it. If the
current folder is not one (it has no `src/sophron_data/`), clone it first; the repository is
private, so this needs read access on GitHub.

```bash
git clone https://github.com/arkdong/sophron-data && cd sophron-data   # only outside a checkout
uv sync --all-extras
# The scheduled store lives on the `data` branch (written only by GitHub Actions).
git fetch origin data && git worktree add --detach store origin/data
export SOPHRON_STORAGE_ROOT=$PWD/store        # or connect(root="store")
```

Code in another project uses the same checkout: `uv add --editable ../sophron-data` (or
`pip install -e`), with `SOPHRON_CONFIG` pointing at the checkout's `sophron.yaml` and
`SOPHRON_STORAGE_ROOT` at the store.

Without a store root the layer reads `./data`, which is empty until collectors run. To refresh
the copy later: `git -C store fetch origin data && git -C store checkout --detach origin/data`.

```python
from sophron_data import connect

data = connect()                       # sophron.yaml + SOPHRON_* environment variables
data.tables()                          # every table: entity column, date column, rows stored
data.entities()                        # companies: id, tickers, identifiers, holdings
data.coverage("tencent")               # what is stored for a company, per table, first/last date
data.describe("holdings_stake")        # columns, types and meaning

prices = data.get("prices_daily", ["prosus", "tencent"], start="2024-01-01")
profit = data.get("fundamentals_facts", "prosus", concept="ProfitLoss", dimensions="{}",
                  as_of="2025-01-01")
stake = data.get("holdings_stake", "prosus", investee_id="tencent", method="computed")
data.sql("SELECT * FROM holdco_nav_as_of(DATE '2025-06-30')")   # any DuckDB query
```

`get` works identically for every table:

| argument | meaning |
|---|---|
| `entities` | company ids or tickers, translated to the table's entity column (`tencent` finds `0700.HK` in `prices_daily`; `0700.HK` finds `tencent` in `news_articles`), or the column's own values (`"HKD/USD"` in `fx_daily`) |
| `start`, `end` | inclusive bounds on the table's date column |
| `as_of` | only what had been **published** by that day: no look-ahead |
| `known_at`, `history=True` | what the store held at a time; every stored version |
| `columns=[...]` | return only these columns |
| `column=value`, `column=[values]` | filter any column; `None` filters nothing |
| `where="value IS NOT NULL"` | extra SQL condition |

An unknown name raises `UnknownEntityError` with suggestions; a configured company without
rows returns an empty frame (check `data.coverage(...)`). Results are pandas DataFrames with
dates as `datetime64`. The shortcuts `data.prices()`, `data.fx()`, `data.facts()`,
`data.filings()`, `data.nav()`, `data.nav_items()`, `data.stake()`, `data.news()`,
`data.tone()`, `data.cost_of_capital()` and `data.observations()` call `get` for one table.

From a shell: `sophron-data tables`, `sophron-data entities`, `sophron-data coverage tencent`,
`sophron-data get prices_daily tencent --start 2026-01-01 --format csv`,
`sophron-data sql "SELECT ..."`.

The tables, their keys and units are in [reference/tables.md](reference/tables.md).

## 2. Rules for analysis code

1. **No hard-coded universe.** Take companies from `data.entities()` or a parameter, and refer
   to them by company id. Let `get` translate ids to tickers.
2. **Point in time.** Anything that simulates a decision on a past date (backtest, signal,
   "what did we know on ...") passes `as_of=` that date. Check `published_at_basis`:
   `first_seen` and `repository_added` are upper bounds (the figure may have been public
   earlier), `stated` and `filing_date` are exact.
3. **Fundamentals.** The latest view keeps one row per filing, so a period reported again as a
   comparative appears twice; `as_of=` gives one value per fact. Consolidated totals have
   `dimensions == "{}"`; other rows are breakdowns (segments, equity components).
4. **Units.** Money is in full currency units (not millions), share counts are counts,
   `pct_owned` is a fraction (0.226 = 22.6%), FX `rate` is quote currency per one base unit,
   Damodaran figures are fractions. `observations` says its unit per row.
5. **Prices.** `close` is split-adjusted; `adj_close` is also dividend-adjusted and restated
   after every dividend, so use `close` and `dividends` for point-in-time returns. Mind
   `currency`: NPN.JO is quoted in ZAc (cents), divide by 100 for ZAR.
6. **Supplementary data.** News and tone come from GDELT (rate-limited, about three months of
   history, gaps on failed runs). Use them as context, not as a complete record.
7. **Keep provenance.** When you save derived data, keep `source`, `published_at` and
   `source_url` of the inputs, or cite them in the output.
8. **Read only.** Analysis code reads with `connect()`. Only sources write to the store
   (`sophron-data run ...`), and nothing but GitHub Actions writes the `data` branch.

Worked recipes (price panels, FX conversion, market cap, point-in-time fundamentals, discount
to NAV, backtests, news windows): [reference/analysis.md](reference/analysis.md).

## 3. Add a company (configuration only)

Add an entry under `companies` in `sophron.yaml`. Each identifier switches on one source:

```yaml
companies:
  - id: asml                       # lowercase, used in every table and API call
    name: ASML Holding
    tickers: [ASML.AS, ASML]       # prices_daily (yfinance symbols; the first is primary)
    lei: 724500Y6DUVHQD6OXN27      # filings_index + fundamentals_facts from ESEF (EU issuers)
    sec_ticker: ASML               # or cik: 937966 - SEC EDGAR (needs SOPHRON_SEC_USER_AGENT)
    news_query: '"ASML"'           # news_articles + news_tone_daily (GDELT; ~15 s per company)
    ids: {isin: NL0010273215}      # identifiers for future sources
```

Leave out what a company should not get: a price-only universe needs just `id`, `name` and
`tickers`. Investees of a holding company go under `holdings[].investees`. Then run the
relevant sources locally (`uv run sophron-data run prices esef`) or wait for the schedule
(daily 18:30 UTC, weekly Saturday 06:00 UTC), and check with `data.coverage("asml")`.
`sophron-data sources` shows which identifier each source needs.

## 4. Add data

Pick the smallest change that fits:

| the data is ... | do this |
|---|---|
| figures typed from a report (analyst targets, moat ratings, KPIs) | rows in `backfill/observations.csv` (see `backfill/README.md`); no code |
| one number or label per company and date from a new source | a source writing the `observations` table |
| an existing kind of data from another provider | a source writing the existing table (e.g. another `PriceProvider`) |
| a new kind of data with its own structure | a new `TableSpec` in `schemas.py` plus a source |

A source is one class with `name`, `tables`, `jobs`, `requires`, `targets()` and `collect()`;
the base class loops over targets and isolates failures. Follow
[reference/adding-a-source.md](reference/adding-a-source.md): template, rules (raw payload
first, honest `published_at`, polite HTTP, incremental fetches), registration in
`runner.SOURCES`, tests and docs. Never change the columns of an existing table: stored row
hashes and Parquet files depend on them.

## 5. Verify

```bash
uv run pytest                        # offline, against trimmed real payloads in tests/fixtures
uv run ruff check src tests && uv run ruff format --check src tests
uv run mypy                          # strict
uv run pytest -m live                # real sources; blocked in cloud containers
```

The live smoke tests run on GitHub (`.github/workflows/smoke.yml`) for pull requests that
change `src/`. `tests/test_generic.py` checks that this skill lists every table and only
documents calls and commands that exist, so update the skill with the code.
