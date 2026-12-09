# Analysis recipes

Each recipe runs as written against the scheduled store (the companies are the ones in
`sophron.yaml`; substitute your own ids). They share this setup:

```python
import pandas as pd

from sophron_data import connect

data = connect()  # or connect(root="store")
```

## Price panel and returns

```python
prices = data.get(
    "prices_daily",
    ["prosus", "naspers", "tencent"],
    start="2025-01-01",
    columns=["ticker", "date", "close", "dividends", "currency"],
)
close = prices.pivot(index="date", columns="ticker", values="close")
price_return = close.pct_change(fill_method=None)  # NaN where a market was closed

# Total return without look-ahead: the split-adjusted close plus the cash dividend.
dividends = prices.pivot(index="date", columns="ticker", values="dividends").fillna(0.0)
total_return = (close + dividends) / close.shift(1) - 1
```

Listings trade on different calendars (Amsterdam, Johannesburg, Hong Kong): align on dates
before combining, and do not forward-fill a close into a day the market was shut without
saying so.

## Convert to one currency

`fx_daily` holds `rate` = quote per one base. NPN.JO is quoted in ZAc (cents).

```python
local = prices.assign(
    close_local=prices["close"].where(prices["currency"] != "ZAc", prices["close"] / 100),
    local=prices["currency"].replace({"ZAc": "ZAR"}),
)
rates = data.get("fx_daily", ["EUR/USD", "HKD/USD", "ZAR/USD"], start="2025-01-01")
rates = rates.rename(columns={"base": "local"})[["date", "local", "rate"]]
in_usd = pd.merge_asof(
    local.sort_values("date"),
    rates.sort_values("date"),
    on="date",
    by="local",
    tolerance=pd.Timedelta(days=5),  # the latest rate at most five days old
)
in_usd["close_usd"] = in_usd["close_local"] * in_usd["rate"]
```

A pair that is not stored can be inverted (`1 / rate` of `USD/HKD`) or added to
`prices.fx_pairs` in `sophron.yaml`.

## Market capitalisation

```python
px = data.get("prices_daily", "tencent", start="2025-01-01", columns=["date", "close"])
shares = data.get("shares_outstanding", "tencent", columns=["as_of_date", "shares_outstanding"])
cap = pd.merge_asof(
    px.sort_values("date"),
    shares.sort_values("as_of_date"),
    left_on="date",
    right_on="as_of_date",
)
cap["market_cap_hkd"] = cap["close"] * cap["shares_outstanding"]
```

Share counts are dated by their as-at date, so this has a small look-ahead (the count is
published some days later); pass `as_of=` per date when that matters.

## Fundamentals as known on a date

```python
facts = data.get(
    "fundamentals_facts",
    "prosus",
    as_of="2025-01-01",  # one value per fact: the latest reported by that day
    concept=["ProfitLoss", "Equity", "Assets", "CashAndCashEquivalents"],
    dimensions="{}",  # consolidated totals, not segment or equity-component breakdowns
    where="value IS NOT NULL",
)
annual = facts.pivot_table(index="period_end", columns="concept", values="value", aggfunc="first")
```

Flows (`ProfitLoss`) have a `period_start`; balances (`Equity`) are instants with an empty
`period_start`. A full year is `period_end - period_start` of about 365 days.

Restatements: every report's version is kept, so the first and the latest published value of
a figure can be compared.

```python
versions = data.get(
    "fundamentals_facts", "prosus", concept="ProfitLoss", dimensions="{}", history=True
).sort_values("published_at")
by_period = versions.groupby("period_end")["value"]
restated = pd.DataFrame({"first": by_period.first(), "latest": by_period.last()})
```

## Holding company: discount to NAV and look-through stake

```python
nav = data.get(
    "holdco_nav",
    "prosus",
    source="prosus_nav_page",
    columns=["as_of_date", "nav_per_share", "nav_per_share_currency", "net_asset_value"],
)
own = data.get("prices_daily", "prosus", columns=["date", "close", "currency"])
discount = pd.merge_asof(
    nav.sort_values("as_of_date"),
    own.sort_values("date"),
    left_on="as_of_date",
    right_on="date",  # the close on or before each NAV date
)
assert (discount["nav_per_share_currency"] == discount["currency"]).all()
discount["discount_to_nav"] = 1 - discount["close"] / discount["nav_per_share"]

stake = data.get(
    "holdings_stake",
    "prosus",
    investee_id="tencent",
    method="computed",
    columns=["as_of_date", "shares_held", "pct_owned", "stake_value", "currency", "inputs"],
)
```

`method="published"` gives the stake as printed in each NAV statement (by `source`), and
`inputs` on computed rows lists the share count, price and FX rate behind each value.

## Backtests without look-ahead

Evaluate each decision date with only what was public then:

```python
signals = []
for day in pd.date_range("2025-03-31", "2026-09-30", freq="QE"):
    known = data.get(
        "fundamentals_facts",
        ["prosus"],
        as_of=day,
        concept="Equity",
        dimensions="{}",
        where="value IS NOT NULL",
    )
    latest = known.sort_values("period_end").groupby("company_id").tail(1)
    signals.append(latest.assign(decision_date=day))
signals = pd.concat(signals, ignore_index=True)
```

For many dates, one SQL query per date over a macro is faster:
`data.sql("SELECT ... FROM fundamentals_facts_as_of(CAST(? AS DATE)) WHERE ...", [day])`.
Prices need `as_of` only when later corrections matter; a filter on `date` is enough
otherwise. Respect `published_at_basis`: `first_seen` and `repository_added` dates are upper
bounds, so the figure may have been usable earlier than the store shows.

## News around an event

```python
articles = data.get("news_articles", "tencent", start="2026-11-20", end="2026-12-05")
tone = data.get("news_tone_daily", "tencent", start="2026-11-01")
headlines = articles[["seen_at", "domain", "title", "url"]]
```

GDELT keeps about three months and drops requests when rate-limited, so an empty day is not
proof of no coverage.

## Industry cost of capital

```python
wacc = data.cost_of_capital(region="Europe", industry="software", metric="cost_of_capital")
latest_wacc = wacc[wacc["dataset_year"] == wacc["dataset_year"].max()]
```

## Custom observations

```python
ratings = data.get("observations", "prosus", metric="moat_rating")
targets = data.get("observations", ["prosus", "naspers"], metric="target_price", as_of="2026-06-30")
```

## Sharing results and other tools

* Keep `source`, `published_at` and `source_url` of the inputs in derived tables, or cite them.
* `sophron-data export prices_daily prices.parquet --as-of 2026-06-30` writes one table (CSV by
  extension); `sophron-data export-duckdb sophron.duckdb` writes every table, its history and
  the point-in-time macros into one DuckDB file for other tools.
* Write results into your own files, never into the store.
