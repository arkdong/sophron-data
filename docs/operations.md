# Configuration, scheduling and development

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
  table fits. The skill's [adding-a-source guide](../.claude/skills/sophron-data/reference/adding-a-source.md)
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
