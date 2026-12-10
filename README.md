# sophron-data

The research data layer for Sophron: collectors for public financial sources, an append-only
store that records where every figure came from and when it became public, and a small API for
point-in-time research with DuckDB.

* **Filings and fundamentals**: SEC EDGAR (filing index and XBRL facts) and filings.xbrl.org
  (ESEF annual reports of EU-listed companies such as Prosus).
* **Market data**: daily prices, FX rates and shares outstanding (yfinance by default).
* **Holding-company NAV and ownership**: the parent's stake in each listed investee (Prosus in
  Tencent): shares held, % owned, stake value and the parent's NAV, from the daily Prosus NAV
  page, its quarterly NAV workbook, Internet Archive captures and hand-entered report figures.
* **Context**: GDELT news metadata and tone (supplementary), Damodaran industry cost of capital.

Every row carries `source`, `source_url`, `published_at` (and how that date was determined),
`retrieved_at`, `collector_version` and a reference to the untouched raw payload.

The layer is generic: every table names an entity (a company id or a ticker) and a date, every
source has the same shape, and the companies are configuration. One call, `data.get(table,
companies, ...)`, reads any table for any company; adding a company is a YAML entry. Claude Code
picks up the agent skill in [`.claude/skills/sophron-data/`](.claude/skills/sophron-data/SKILL.md),
which explains how to fetch the data, use it in analysis code and add companies, tables or sources.

## Quick start

```bash
uv sync --all-extras                              # Python 3.11+, https://docs.astral.sh/uv/
export SOPHRON_SEC_USER_AGENT="Sophron Research data@your-domain.com"   # only for SEC companies
uv run sophron-data run daily                     # prices, FX, NAV page, quarterly NAV, stakes, news
uv run sophron-data run weekly                    # EDGAR, ESEF, Damodaran
uv run sophron-data check                         # data-quality checks
uv run sophron-data sql "SELECT * FROM holdco_nav ORDER BY as_of_date DESC LIMIT 5"
```

The store goes to `./data` unless `SOPHRON_STORAGE_ROOT` says otherwise. The first run of a
job loads the full history (prices from 2015); later runs are incremental. To read the store the
scheduled jobs keep instead of collecting yourself:

```bash
git fetch origin data && git worktree add --detach store origin/data
export SOPHRON_STORAGE_ROOT=$PWD/store
```

## Using the data

```python
from sophron_data import connect

data = connect()  # reads ./sophron.yaml (or $SOPHRON_CONFIG) and $SOPHRON_STORAGE_ROOT

data.tables()                  # every table: entity and date columns, rows stored
data.entities()                # the configured companies, their identifiers and holdings
data.coverage("tencent")       # what is stored for a company, per table, first and last date
data.describe("holdco_nav")    # columns and their meaning

# Any table, any companies, the same arguments (ids are translated to tickers and back):
data.get("prices_daily", ["prosus", "tencent"], start="2024-01-01")
data.get("fundamentals_facts", "prosus", concept="ProfitLoss", dimensions="{}", as_of="2024-07-01")
data.get("holdings_stake", "prosus", investee_id="tencent", method="computed")
data.get("fx_daily", "HKD/USD", start="2024-01-01", columns=["date", "rate"])
data.get("observations", "prosus", metric="target_price")

# Shortcuts for common tables:
data.nav("prosus")                                    # NAV statements, every source
data.nav_items("prosus", on="2026-09-30", category="listed")
data.stake("prosus", "tencent")                       # daily stake value and % owned
data.stake("prosus", "tencent", method="published")   # as printed in Prosus's NAV reports
data.prices(["PRX.AS", "0700.HK"], start="2024-01-01")
data.fx("HKD/USD", start="2024-01-01")
data.facts("prosus", concepts=["ProfitLoss"], as_of="2024-07-01")
data.filings("prosus")
data.news("prosus", start="2026-11-01")
data.cost_of_capital(region="Europe", industry="software")

data.sql("SELECT * FROM holdings_stake_as_of(DATE '2025-06-30') WHERE method = 'computed'")
```

`get` takes `start`/`end` (on the table's date column), `as_of` (only what was published by
then), `known_at`, `history=True`, `columns=[...]`, `where="..."` and `column=value` filters.
An unknown company or ticker raises `UnknownEntityError` with suggestions. The same from a shell:

```bash
uv run sophron-data tables
uv run sophron-data entities
uv run sophron-data coverage tencent
uv run sophron-data get prices_daily tencent --start 2026-01-01 --format csv
uv run sophron-data get fundamentals_facts prosus -f concept=ProfitLoss -f 'dimensions={}' --as-of 2025-01-01
uv run sophron-data sources        # each source: tables, schedule, what it collects for
```

Results are pandas DataFrames; date columns come back as `datetime64`. The same tables are
available to any DuckDB client: `sophron-data export-duckdb sophron.duckdb` writes one file with
every table, its full history and the point-in-time macros. `sophron-data export TABLE file.parquet`
exports a single table.

### Versions and point-in-time queries

Tables are append-only. A record is identified by the table's key (for prices: ticker and date).
When a source publishes a different value for a record, the new value is stored as a new
version next to the old one; identical re-fetches are not stored again. For every table `t`:

| relation | what it returns |
|---|---|
| `t` | the latest version of each record (newest `retrieved_at`) |
| `t_as_of(day)` | the newest version **published** on or before `day`: what a researcher could have known then, without look-ahead |
| `t_known_at(timestamp)` | the latest version **retrieved** by `timestamp`: what this store contained at that moment |
| `t_history` | every stored version |

For fundamentals, `t_as_of` works per fact (concept, period, unit, dimensions), so a figure
restated in a later report replaces the original only from the day the restatement was
published. In the API, pass `as_of=` (or `known_at=`/`history=True` to `table()`).

`published_at` is only as good as its source, so `published_at_basis` says how it was set:

| basis | meaning | used by |
|---|---|---|
| `filing_date` | accepted by the regulator | SEC EDGAR |
| `repository_added` | added to filings.xbrl.org (an upper bound) | ESEF |
| `trade_date` | the trading day of the price | prices, FX |
| `stated` | the date printed on the source itself | NAV page, Wayback captures, shares outstanding |
| `document_date` | publication date entered from a report | hand-entered figures, quarterly NAV overrides |
| `first_seen` | first time a collector saw it (an upper bound) | quarterly NAV workbook, Damodaran without a Last-Modified header |
| `http_last_modified` | the file's `Last-Modified` header | Damodaran |
| `article_seen` | when GDELT first saw the article | news |
| `derived` | computed here from inputs all public on that day | computed stakes |

## Holding-company NAV and ownership

For each configured holding (Prosus, with Tencent as investee) four sources feed the same
tables, each row keeping its own source:

| source | what | history |
|---|---|---|
| `prosus_nav_page` | the NAV page, fetched every day (the page keeps no history, so the raw HTML is archived) | from the first run |
| `prosus_quarterly_nav` | every sheet of the "Download quarterly NAV" workbook | quarter ends from September 2021 |
| `prosus_nav_page_wayback` | Internet Archive captures of the NAV page (`sophron-data nav wayback`) | roughly monthly from late 2024 |
| `manual` | figures typed in from reports ([backfill/README.md](backfill/README.md)) | as far back as needed |

* `holdco_nav`: one row per statement: asset value (listed, unlisted), net cash, NAV, NAV per
  share, shares in issue. Money is in full currency units (not billions), share counts are counts.
* `holdco_nav_items`: every line of every statement: holdings with shares held, price and value,
  unlisted segments, cash and debt, NAV in other currencies, exchange rates.
* `holdings_stake`: the stake in each configured investee, three ways:
  * `published`: as printed in a NAV statement (shares held, share price, value);
  * `reported`: hand-entered from reports;
  * `computed`: every trading day, shares held x close x FX, and % owned = shares held / shares
    outstanding, using only figures published by that day. `inputs` lists the figures used;
    splits between a count's date and the day are applied.

The daily check compares the computed stake value with every published one (the NAV page values
listed holdings at the previous close, so the same or previous day is accepted).

**Backfill before relying on history.** The computed series only starts once a share count had
been published according to the store. The quarterly workbook's sheets get the date the collector
first saw them, so on day one all of them look as if they were published today. Enter their real
publication dates in `backfill/publication_dates.csv`, and earlier stakes in
`backfill/holdings_stake.csv`, to extend the point-in-time history; until then use
`method="published"` rows for a non-point-in-time view of past quarters.

## Sources and their terms

| collector | source | schedule | notes |
|---|---|---|---|
| `prices`, `fx`, `shares_outstanding` | Yahoo Finance via [yfinance](https://github.com/ranaroussi/yfinance) | daily | Unofficial API; Yahoo's terms allow **personal use only**: fine for internal research, not for redistributing the data. It can break without notice. `close` is split-adjusted and `adj_close` also dividend-adjusted, and both are restated retroactively (a new dividend or split triggers a full re-fetch). For strict point-in-time work use `close` with `dividends`. A licensed vendor can replace it by implementing `PriceProvider`. Shares outstanding are dated by their as-at date, so point-in-time use has a small look-ahead. |
| `nav_page`, `quarterly_nav` | prosus.com | daily | `nav_wayback` backfills from the Internet Archive on demand. |
| `manual` | `backfill/*.csv` | daily and weekly | Hand-entered NAV, stakes, share counts and `observations` (any other value per company and date). |
| `stakes` | derived | daily and weekly | |
| `news` | [GDELT DOC 2.0 API](https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/) | daily | Companies with a `news_query` only. Supplementary: failures are warnings. One request per 5 seconds (enforced), roughly three months of history only, at most 250 articles per request. Metadata only, no article text. |
| `edgar` | [SEC EDGAR APIs](https://www.sec.gov/search-filings/edgar-application-programming-interfaces) | weekly | SEC requires a User-Agent with contact details (`SOPHRON_SEC_USER_AGENT`) and at most 10 requests per second (enforced). |
| `esef` | [filings.xbrl.org](https://filings.xbrl.org) | weekly | Best-effort repository of ESEF annual reports; coverage and lag vary by country. |
| `damodaran` | [Damodaran Online](https://pages.stern.nyu.edu/~adamodar/) | weekly | Updated once a year in January; only changed files are parsed. |

## Configuration

`sophron.yaml` lists the companies, holdings and per-source options; `src/sophron_data/config.py`
documents every option and default. Deployment settings come from the environment:

| variable | meaning |
|---|---|
| `SOPHRON_CONFIG` | config file (default `./sophron.yaml`) |
| `SOPHRON_STORAGE_ROOT` | `./data`, `s3://bucket/prefix` or `gs://bucket/prefix` |
| `SOPHRON_SEC_USER_AGENT` | `"Organisation contact@example.com"` |
| `AWS_*`, `GOOGLE_APPLICATION_CREDENTIALS` | bucket credentials, read by fsspec, never stored in the config |

For an S3-compatible bucket such as Cloudflare R2, set `storage.options.endpoint_url` in the
config (or `AWS_ENDPOINT_URL`).

* **Add a company**: an entry under `companies`. Each identifier switches on one source:
  `tickers` (prices), `lei` (ESEF), `cik` or `sec_ticker` (EDGAR), `news_query` (GDELT news;
  no query, no news) and `ids` (`{isin: ...}`, for further sources). No code changes; check
  with `data.coverage("<id>")` after the next run.
* **Add data**: figures typed from reports go in `backfill/observations.csv`; a new provider or
  a new kind of data is a source class (`name`, `tables`, `jobs`, `requires`, `targets()`,
  `collect()`) registered in `runner.SOURCES`, with a new `TableSpec` in `schemas.py` when no
  table fits. The skill's [adding-a-source guide](.claude/skills/sophron-data/reference/adding-a-source.md)
  has the template and rules.
* **Add an investee**: an entry under the holding's `investees` with the label used in the NAV
  statement (`nav_label`) and the company id; its stake is then published, computed and checked.
* **Add a holding company with a different NAV page**: write a parser that returns a `NavReport`
  (see `ownership/nav_page.py`; most of the work is mapping the page into `ReportLine`s), register
  it in `PARSERS` and set `nav_page.parser`.

## Scheduled refresh

GitHub Actions runs the jobs (`.github/workflows/`):

* `refresh-daily.yml`: every day at 18:30 UTC, after the Hong Kong, Johannesburg and Amsterdam
  closes;
* `refresh-weekly.yml`: Saturdays at 06:00 UTC, then merges small Parquet files;
* `run.yml`: on demand, e.g. `nav_wayback` for the Internet Archive backfill or `all` with full
  history;
* `ci.yml`: lint, type check and tests on every push and pull request;
* `smoke.yml`: the live smoke tests against the real sources, on pull requests that change
  collector code and on demand.

Each run records its outcome in the store (`runs/`), runs the checks and, when a collector failed
or a check failed, opens (or comments on) an issue labelled `data-refresh`. Runs share one
concurrency group because the store expects a single writer.

Where the store lives in Actions:

* **No bucket configured** (the default): the store is committed to the `data` branch of this
  repository after each run. Simple to start with, but the branch grows with every run.
* **Bucket**: set the repository variable `SOPHRON_STORAGE_ROOT` (e.g. `s3://sophron-data/store`),
  the secrets `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`, and if needed the variables
  `AWS_ENDPOINT_URL` and `AWS_DEFAULT_REGION`. For GCS, add a
  `google-github-actions/auth` step to `refresh.yml`.

Set the secret `SOPHRON_SEC_USER_AGENT` in either case.

## Store layout

```
raw/<source>/<dataset>/<key>/<timestamp>_<sha256>.<ext>[.gz]   untouched payloads, stored once per distinct content
tables/<table>/part-<timestamp>-<id>.parquet                    append-only Parquet (zstd)
state/                                                          collector state, last run per job
runs/<date>/<run id>.json                                        run records
```

`sophron-data compact` merges each table's files into one (the weekly job does this).

## Agent skill

[`.claude/skills/sophron-data/`](.claude/skills/sophron-data/SKILL.md) teaches Claude to fetch
the data, use it in analysis code and add companies, tables or sources. Claude Code loads it by
itself inside this repository. To give it to someone else:

* **Claude Code, in any folder**: this repository is also a plugin marketplace. Anyone with read
  access installs the skill with
  `claude plugin install sophron-data --marketplace arkdong/sophron-data` (in a session:
  `/plugin install sophron-data --marketplace arkdong/sophron-data`) and picks up later changes
  with `claude plugin update sophron-data@sophron`.
* **claude.ai or Cowork**: zip the folder (`cd .claude/skills && zip -r sophron-data.zip
  sophron-data`) and upload it under Plugins > Add > Upload plugin (older versions: Customize >
  Skills > + > Upload a skill). On Team and Enterprise plans, where the organisation allows it,
  an uploaded skill can be shared from Customize > Skills (... > Share) or published to the
  organisation instead of sending the file.

The skill only explains the layer: fetching data takes a checkout of this repository and the
store, so the people you share it with need read access to the repository (or to a bucket
store, see [Scheduled refresh](#scheduled-refresh)). In claude.ai chat, which has no access to
the private repository, it can describe the data but not load it.

## Development

```bash
uv sync --all-extras
uv run pytest                 # offline tests against captured payloads
uv run pytest -m live         # smoke tests against the real sources (network; SEC needs the UA)
uv run ruff check src tests && uv run ruff format --check src tests
uv run mypy                   # strict
```

```
src/sophron_data/
  config.py, provenance.py, schemas.py, storage.py, http.py   foundations: companies, tables
  collectors/   base (the source interface), edgar, esef, prices (prices, fx, shares
                outstanding), gdelt, damodaran
  ownership/    report (NAV statement model), nav_page, quarterly, wayback, manual, stakes
  catalog.py    DuckDB views and point-in-time macros
  api.py        DataLayer / connect(): get() for any table, entities(), coverage()
  runner.py     the source registry (SOURCES) and the daily and weekly jobs
  checks.py, cli.py
backfill/       hand-entered CSV files and their documentation
tests/fixtures/ trimmed real payloads from every source
.claude/skills/sophron-data/   the agent skill: using the data and extending the layer
.claude-plugin/marketplace.json   publishes the skill as a Claude Code plugin
```
