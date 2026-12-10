# sophron-data

Public financial data for research, in one place: daily prices and FX, SEC and ESEF filings
with XBRL fundamentals, holding-company NAV and stakes (Prosus in Tencent), news tone and
industry cost of capital.

GitHub Actions collects it every day into a store that keeps every version of every figure
and records where it came from and when it became public. You read it from Python, from the
command line, or by asking Claude through the included skill.

## 1. Set up

You need [uv](https://docs.astral.sh/uv/) (it installs Python 3.11+ for you) and read access
to this repository.

```bash
git clone https://github.com/arkdong/sophron-data && cd sophron-data
uv sync --all-extras

# Get the data the scheduled jobs collected (it lives on the `data` branch):
git fetch origin data && git worktree add --detach store origin/data
export SOPHRON_STORAGE_ROOT=$PWD/store
```

To refresh it later: `git -C store fetch origin data && git -C store checkout --detach origin/data`.

## 2. Get data

```python
from sophron_data import connect

data = connect()

data.tables()               # which tables exist
data.entities()             # which companies are configured
data.coverage("tencent")    # what is stored for a company, and for which dates

data.get("prices_daily", ["prosus", "tencent"], start="2024-01-01")
data.get("fundamentals_facts", "prosus", concept="ProfitLoss",
         dimensions="{}", as_of="2025-01-01")   # as known on 1 Jan 2025
data.get("holdings_stake", "prosus", investee_id="tencent", method="computed")
```

Every table works the same way: `data.get(table, companies, start=, end=, as_of=, columns=,
column=value)`. Results are pandas DataFrames. `as_of="2025-01-01"` returns only what had been
published by that day, so backtests have no look-ahead.

The same from a shell:

```bash
uv run sophron-data tables
uv run sophron-data coverage tencent
uv run sophron-data get prices_daily tencent --start 2026-01-01 --format csv
```

## 3. Use it with Claude (the skill)

The skill teaches Claude how to fetch this data, use it in analysis code and extend the
layer. Then you can just ask, for example "plot Prosus's discount to NAV since 2024" or
"add Apple as a company".

* **Inside this repository**, Claude Code loads it automatically. Nothing to install.
* **Claude Code in any other folder**: install it once as a plugin, and update it later:

  ```bash
  claude plugin install sophron-data --marketplace arkdong/sophron-data
  claude plugin update sophron-data@sophron
  ```

* **claude.ai or Cowork**: zip the skill folder and upload it under Plugins > Add > Upload
  plugin (older versions: Customize > Skills > Upload a skill):

  ```bash
  cd .claude/skills && zip -r sophron-data.zip sophron-data
  ```

The skill only explains the data. Loading the data still needs a checkout of this repository
(step 1), so anyone you share it with needs read access. claude.ai chat cannot reach the
private repository: there it can describe the data but not load it.

## 4. Add a company

Add an entry under `companies` in [`sophron.yaml`](sophron.yaml). Each identifier switches on
one source; no code changes:

```yaml
  - id: apple
    name: Apple
    tickers: [AAPL]           # daily prices (Yahoo Finance symbols)
    sec_ticker: AAPL          # SEC filings and fundamentals (or cik:)
    news_query: '"Apple Inc"' # news and tone (no query, no news)
    # lei: ...                # ESEF annual reports, for EU-listed companies
```

SEC companies also need the `SOPHRON_SEC_USER_AGENT` secret (see
[docs/operations.md](docs/operations.md)). After the next scheduled run, check the new company
with `data.coverage("apple")`.

## 5. Add data or a source

* **Figures from reports** (analyst targets, KPIs, anything per company and date): add rows to
  `backfill/observations.csv` (see [backfill/README.md](backfill/README.md)). Read them with
  `data.get("observations", "prosus", metric="target_price")`.
* **A new provider or kind of data**: write a source class and register it. The
  [adding-a-source guide](.claude/skills/sophron-data/reference/adding-a-source.md) has the
  template and the rules, or ask Claude to do it with the skill.

## More detail

* [docs/data-model.md](docs/data-model.md): versions, point-in-time queries, how publication
  dates are set, store layout.
* [docs/sources.md](docs/sources.md): every source, its schedule and terms of use, and how the
  NAV and stake tables are built.
* [docs/operations.md](docs/operations.md): configuration and environment variables, the
  scheduled jobs, storing data in a bucket, and development (tests, linting, code layout).
* [.claude/skills/sophron-data/reference/tables.md](.claude/skills/sophron-data/reference/tables.md):
  every table and its columns.
