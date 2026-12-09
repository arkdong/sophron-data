# Tables

Every table has the columns below plus the same provenance columns. `sophron-data describe
<table>` (or `data.describe(...)`) prints the live definition; `src/sophron_data/schemas.py` is
the source of truth.

**Provenance on every row**: `source` (who produced it: `yfinance`, `sec_edgar`,
`filings_xbrl_org`, `prosus_nav_page`, `manual`, `derived`, ...), `source_url`, `published_at`
(the day it became public; what `as_of=` filters on), `published_at_basis` (how that date was
set, see the end), `retrieved_at` (UTC), `collector_version`, `raw_ref` (the untouched payload
in the store, readable with `data.store.read_raw(ref)`).

**Versions**: tables are append-only. `data.get(t)` and SQL `t` give the latest version per
key; `as_of=day` / `t_as_of(day)` the newest version published by that day per point-in-time
key; `history=True` / `t_history` every version.

## Market data

### `prices_daily`
* entity: `ticker` (kind `ticker`: company ids resolve to their listings); date: `date`
* key: ticker, date
* columns: `currency` (as quoted: EUR, HKD, ZAc = South African cents), `open`, `high`,
  `low`, `close` (split-adjusted), `adj_close` (also dividend-adjusted, restated after each
  dividend), `volume`, `dividends` (cash per share going ex that day), `stock_splits`
  (ratio, 0 = none)
* source: `prices` (yfinance, daily, from `prices.start`); the session still trading is left out

### `fx_daily`
* entity: `base/quote` (pass `"HKD/USD"`); date: `date`
* key: base, quote, date
* columns: `rate` = units of `quote` per one `base` (HKD/USD 0.128 means 1 HKD = 0.128 USD),
  `ticker` (e.g. `HKDUSD=X`)
* source: `fx` (yfinance) for the pairs in `prices.fx_pairs`

### `shares_outstanding`
* entity: `company_id`; date: `as_of_date`
* key: company_id, as_of_date, source
* columns: `shares_outstanding` (count), `notes`
* sources: `shares_outstanding` (yfinance, investees only; dated by its as-at date, a small
  look-ahead) and `manual` (backfill, wins for the same date in the stake computation)

## Filings and fundamentals

### `filings_index`
* entity: `company_id`; date: `filing_date`
* key: entity_id, filing_id
* columns: `entity_id` (10-digit CIK or LEI), `entity_name`, `filing_id` (EDGAR accession or
  filings.xbrl.org id), `form` (10-K, 20-F, 8-K, ESEF-AFR, ...), `period_end`, `accepted_at`,
  `document_url`, `data_url`, `country`, `is_xbrl`
* sources: `edgar` (companies with `cik`/`sec_ticker`), `esef` (companies with `lei`), weekly

### `fundamentals_facts`
* entity: `company_id`; date: `period_end`
* key: entity_id, taxonomy, concept, unit, period_start, period_end, dimensions, filing_id
* point-in-time key: the same without filing_id, so `as_of=` returns one value per fact
* columns: `taxonomy` (us-gaap, ifrs-full, dei, or an extension prefix such as `prx`),
  `concept` (e.g. `ProfitLoss`, `Revenues`), `label`, `unit` (USD, shares, USD/shares, pure),
  `value` (unscaled), `value_text` (text facts), `decimals`, `period_start` (null for
  instants), `period_end` (inclusive), `fiscal_year`/`fiscal_period` (EDGAR only), `form`,
  `filing_id`, `frame` (EDGAR calendar frame), `dimensions` (canonical JSON; `"{}"` is the
  consolidated total)
* sources: `edgar` (companyfacts; exact filing dates), `esef` (annual reports only; dated when
  added to filings.xbrl.org, an upper bound)
* a figure repeated as a comparative in a later report is a new row with that report's
  `published_at`; the latest view therefore shows it once per filing

## Holding companies (NAV and stakes)

### `holdco_nav`
* entity: `parent_id` (the holding company); date: `as_of_date` (valuation date)
* key: parent_id, as_of_date, source
* columns: `currency` (reporting currency of the money columns), `asset_value`,
  `listed_asset_value`, `unlisted_asset_value`, `net_cash` (negative = net debt),
  `net_asset_value`, `nav_per_share` with `nav_per_share_currency`, `shares_in_issue` (net of
  treasury), `shares_in_issue_date`
* sources: `nav_page` (daily page, `stated`), `quarterly_nav` (workbook sheets, `first_seen`
  unless `backfill/publication_dates.csv` gives the date), `nav_wayback` (archive captures),
  `manual`

### `holdco_nav_items`
* entity: `parent_id`; date: `as_of_date`
* key: parent_id, as_of_date, source, category, segment, item
* columns: `item` (clean label), `item_label` (as printed), `category` (listed, unlisted,
  segment, subtotal, cash, debt, net_cash, total, fx_rate, segment_summary), `segment`,
  `shares_held`, `share_price` (local currency), `value` (reporting currency; the rate for
  fx_rate lines), `currency`
* sources: as `holdco_nav`

### `holdings_stake`
* entity: `parent_id`; filter the investee with `investee_id=...`; date: `as_of_date`
* key: parent_id, investee_id, as_of_date, method, source
* columns: `shares_held`, `pct_owned` (fraction of investee shares outstanding),
  `investee_shares_outstanding`, `share_price` + `share_price_currency`, `fx_rate`
  (reporting currency per local unit), `stake_value` + `currency`, `method`, `inputs` (JSON
  lineage of computed rows), `notes`
* `method`: `published` (printed in a NAV statement), `reported` (hand-entered from a
  report), `computed` (every trading day: latest published share count x close x FX, using
  only figures public that day, splits applied; source `derived`)

## News

### `news_articles`
* entity: `company_id`; date: `seen_at` (UTC timestamp; `start`/`end` compare its date)
* key: company_id, url
* columns: `query`, `url`, `title`, `domain`, `language`, `source_country`, `social_image`;
  metadata only, never article text
* source: `news` (GDELT DOC API, companies with a `news_query`; supplementary)

### `news_tone_daily`
* entity: `company_id`; date: `date` (UTC day)
* key: company_id, date
* columns: `query`, `avg_tone` (GDELT tone, negative = negative coverage), `n_points`
* source: `news`; only complete days, intervals without coverage left out

## Reference data

### `cost_of_capital`
* entity: `industry` (Damodaran's names, e.g. `Software (Internet)`); no date column: filter
  `dataset_year=2026`, `region="Europe"`, `metric="cost_of_capital"`
* key: region, industry, metric, dataset_year
* columns: `region` (US, Europe, Global, Emerging, China), `metric` (snake_case: beta,
  cost_of_equity, cost_of_debt, after_tax_cost_of_debt, equity_to_capital, debt_to_capital,
  cost_of_capital, ...), `value` (fractions: 0.087 = 8.7%), `dataset_year`, `file_name`
* source: `damodaran` (yearly January update, fetched weekly; unchanged files skipped).
  `data.cost_of_capital(industry="software")` matches industry names by substring

## Anything else

### `observations`
* entity: `company_id`; date: `date` (the date the value is stated for)
* key: company_id, metric, date, source
* columns: `metric` (snake_case name), `value` (full units), `value_text` (ratings, labels),
  `unit` (EUR, USD, pct = 0-100, ratio = 0-1, count, score, ...), `notes`
* sources: `manual` (`backfill/observations.csv`), and any simple new source
* for an estimate or forecast, `date` is the date of the estimate and the period goes in the
  metric name (`revenue_estimate_fy2027`)

## `published_at_basis` values

| basis | meaning | exact? |
|---|---|---|
| `filing_date` | accepted by the regulator (EDGAR) | yes |
| `trade_date` | the trading day of a price or rate | yes |
| `stated` | the date printed on the source (NAV page, archive capture, share counts) | yes |
| `document_date` | publication date entered from a report (manual backfill) | as entered |
| `http_last_modified` | the file's Last-Modified header (Damodaran) | close |
| `article_seen` | when GDELT first saw the article | close |
| `derived` | computed here from inputs all public on that day | yes |
| `repository_added` | added to filings.xbrl.org | upper bound |
| `first_seen` | first time a collector saw it | upper bound |
| `archive_capture` | Internet Archive capture time | upper bound |
