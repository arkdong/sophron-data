# Adding a source

A source fills one or more tables for every target in the configuration that has its
identifier: companies with an `lei`, price symbols, FX pairs, holdings, files. It never names
a company. The example below is also run end to end by `tests/test_generic.py`
(`ExampleKpiCollector`), so it stays correct.

## 1. Choose the table

| the data | table |
|---|---|
| one number or label per company, metric and date (KPIs, ratings, targets) | `observations` |
| the same kind of data as an existing table (prices, filings, facts, news) | that table: fill its columns, keep its meaning and units |
| daily bars from a licensed vendor instead of yfinance | no new source: implement `PriceProvider` (`source`, `history()`, `shares_outstanding()`) in `collectors/prices.py` and return it from `MarketDataCollector.provider` |
| the NAV page of another holding company | no new source: write a parser that returns a `NavReport`, add it to `PARSERS` in `ownership/nav_page.py`, set `holdings[].nav_page.parser` |
| a new kind of data with its own structure | a new table (section 4) |

`data.describe("observations")` lists the columns to fill. Only the data columns are yours;
the provenance columns (`source`, `source_url`, `published_at`, `published_at_basis`,
`retrieved_at`, `collector_version`, `raw_ref`) are the same in every table.

## 2. Choose the identifier

Each company opts in to a source with an identifier. Use `ids` for a new one, so no model
change is needed:

```yaml
companies:
  - id: prosus
    ids: {example: PRX}          # read with company.identifier("example")
```

`company.identifier(scheme)` answers `ticker` (primary ticker), `cik`, `sec_ticker`, `lei`,
`news_query` and any key of `ids`, or `None`. Settings the source needs for every company
(URLs, regions, look-back) go in a section of `config.py` (see `DamodaranConfig`) with
defaults, added to `Settings`.

## 3. Write the module

`src/sophron_data/collectors/example.py`:

```python
"""Example API: quarterly KPIs per company (https://api.example.com).

The API states each KPI's publication date, so ``published_at`` is exact (basis ``stated``).
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pandas as pd

from sophron_data.collectors.base import Collector, CollectorResult, RunContext
from sophron_data.config import Company
from sophron_data.provenance import PublishedBasis
from sophron_data.schemas import OBSERVATIONS

SOURCE = "example_api"            # value of the `source` column
URL = "https://api.example.com/v1/companies/{symbol}/kpis"


class ExampleKpiCollector(Collector[Company]):
    """KPIs of every company with an ``example`` id."""

    name = "example_kpis"         # step name: `sophron-data run example_kpis`
    tables = (OBSERVATIONS,)
    jobs = ("weekly",)            # "daily", "weekly", both, or () for on demand only
    requires = "companies with ids.example"

    def targets(self, ctx: RunContext) -> list[Company]:
        return [c for c in ctx.settings.companies if c.identifier("example")]

    def collect(
        self, ctx: RunContext, result: CollectorResult, company: Company, *, full: bool
    ) -> None:
        url = URL.format(symbol=company.identifier("example"))
        body = ctx.http.get_bytes(url)
        raw, retrieved_at = ctx.save_raw(
            source=SOURCE, dataset="kpis", key=company.id, payload=body, extension="json"
        )
        frame = parse_kpis(json.loads(body), company_id=company.id).assign(
            source=SOURCE,
            source_url=url,
            published_at_basis=PublishedBasis.STATED.value,
            retrieved_at=retrieved_at,
            collector_version=self.version,
            raw_ref=raw.path,
        )
        self.write(ctx, result, OBSERVATIONS, frame)


def parse_kpis(payload: dict[str, Any], *, company_id: str) -> pd.DataFrame:
    """API answer -> observations rows (pure, so it is tested against a saved payload)."""
    rows = [
        {
            "company_id": company_id,
            "metric": item["name"],
            "date": date.fromisoformat(item["period_end"]),
            "value": float(item["value"]),
            "unit": item.get("unit"),
            "published_at": date.fromisoformat(item["published"]),
        }
        for item in payload["kpis"]
    ]
    columns = ["company_id", "metric", "date", "value", "unit", "published_at"]
    return pd.DataFrame(rows, columns=columns)
```

The base class runs `collect` for each target and records a failing target as an error
without stopping the others. Columns you leave out of the frame are stored as null.

### Rules

1. **Raw first.** Save the untouched payload with `ctx.save_raw(...)` before parsing, and stamp
   rows with its `retrieved_at` and `raw_ref=raw.path`, so any row can be re-parsed later.
2. **Honest publication dates.** `published_at` is when the figure became public, never the
   period end. Pick the `PublishedBasis` that says how you know: `stated`, `filing_date` and
   `document_date` are exact; when the source gives no date use the retrieval date with
   `first_seen` (an upper bound). Point-in-time queries depend on this.
3. **HTTP only through `ctx.http`.** It retries 429/5xx with backoff and spaces requests per
   host. Add a rate-limited host to the defaults of `HttpConfig.min_interval_seconds` in
   `config.py` (a `min_interval_seconds` in `sophron.yaml` replaces all the defaults). Keep
   the default User-Agent generic: it names no organisation.
4. **Incremental by default.** Unchanged rows are skipped by row hash anyway, so incremental
   fetching only saves requests: read what is stored and fetch the rest unless `full`:
   ```python
   import pyarrow.compute as pc

   stored = ctx.store.read(OBSERVATIONS, columns=["date"],
                           filter=(pc.field("company_id") == company.id)
                           & (pc.field("source") == SOURCE))
   ```
5. **Raise on failure.** Let errors propagate from `collect`; inside one target, wrap each
   sub-item (a filing, a page) in `try` and call `self.fail(result, label, exc)` to go on
   with the next. Set `supplementary = True` for best-effort, rate-limited sources: their
   failures become warnings and do not fail the scheduled run.
6. **Secrets from the environment.** Read keys from a `SOPHRON_*` variable, raise
   `ConfigError` in `targets()` with what to set when it is missing (see `EdgarCollector`),
   and pass the repository secret in the `env:` of `.github/workflows/refresh.yml`. Never put
   a secret in `sophron.yaml` or code.
7. **Parse in pure functions** (`parse_*`) that take the payload and return a frame, so tests
   need no network.

## 4. A new table

Define it in `src/sophron_data/schemas.py` and add it to `TABLES`:

```python
EXAMPLE_TABLE = TableSpec(
    name="example_table",
    description="What one row is, in one sentence.",
    columns=(
        _col("company_id", _STR, False, "Company id from the configuration"),
        _col("date", _DATE, False, "Date the row describes"),
        _col("value", _F64, description="Unit and scale"),
    ),
    key=("company_id", "date", "source"),       # what identifies a record
    date_column="date",
    entity=("company_id",),                     # what get(table, companies) filters
)
```

`entity_kind` defaults to `company`; use `TICKER` when the entity column holds price symbols.
Views (`example_table`, `_as_of`, `_known_at`, `_history`), `data.get(...)`, `coverage` and
the CLI pick the table up by themselves. Document it in [tables.md](tables.md) (a test checks
that every table is there). Never change the columns of an existing table: row hashes and
stored Parquet files depend on them; add a table instead.

## 5. Register and schedule

Add the class to `SOURCES` in `src/sophron_data/runner.py`, after any source whose tables it
reads (the order is the run order). `jobs` puts it in the daily or weekly workflow; without
jobs it runs only on demand. `sophron-data sources` lists it with what it collects for.

## 6. Test

* Save a trimmed real answer in `tests/fixtures/<source>/` and test `parse_*` against it.
* Test the source offline: `router.add("https://api.example.com/", fixture_bytes(...))`, run
  it with the `ctx` fixture, assert `result.ok`, then read back through
  `DataLayer(settings, store).get(...)` and check `published_at` and its basis.
* Add a live test to `tests/test_live.py`. It runs on GitHub for pull requests that change
  `src/` (cloud containers cannot reach data sources).
* `uv run pytest`, `uv run ruff check src tests`, `uv run mypy`.

## 7. Document

Add the source to the sources table in `docs/sources.md`, the identifier to the comments in
`sophron.yaml`, and to section 3 of `SKILL.md` when companies opt in with a new identifier.
After the first run: `uv run sophron-data run example_kpis` then `data.coverage("prosus")`.
