# Hand-entered figures (semi-manual backfill)

Some history is only available in PDF reports: Prosus's stake in Tencent before the quarterly NAV
workbook starts (September 2021), older NAV statements, Tencent's share count, and the dates on
which each quarterly NAV sheet was first published. Any other figure per company and date (an
analyst's target price, a moat rating, a KPI, an estimate) goes in `observations.csv`. Type those
figures into the CSV files in this folder. Every run of the `manual` collector loads them (rows already stored are skipped), so a
correction is just an edit to the file.

Rules for every file:

* Lines starting with `#` and blank lines are ignored. Keep the header line.
* Dates are `YYYY-MM-DD`. Currencies are three-letter codes (`USD`, `EUR`, `HKD`).
* Enter amounts as the report prints them: billions for money (`_bn` columns), millions for share
  counts (`_m` columns), percent as 0 to 100. They are converted to full units when loaded.
* `published_at` is the day the report became public (the date of the results announcement or
  the report's publication date, not the balance-sheet date). Point-in-time queries only show a
  figure from that day on, so a date that is too early creates look-ahead. When unsure, use a
  later date.
* `source_url` should point at the document, ideally with the page: `...annual-report.pdf#page=112`.
* Company ids must be configured in `sophron.yaml` (`prosus`, `tencent`, ...).

Check a file without loading anything into the store with `sophron-data run manual` against a
scratch store (`SOPHRON_STORAGE_ROOT=/tmp/scratch`); errors name the file, line and column.

## holdings_stake.csv

A parent's stake in an investee as stated in a report (stored with method `reported`). These
counts feed the daily computed stake series, so they extend it back before the NAV page archive.

| column | required | meaning |
|---|---|---|
| parent_id, investee_id | yes | company ids |
| as_of_date | yes | date the figure is stated for |
| published_at | yes | day the report was published |
| shares_held_m | | shares held, millions |
| percent_owned | | effective interest, percent (e.g. `24.3`) |
| investee_shares_outstanding_m | | investee shares outstanding, millions |
| share_price, share_price_currency | | price used in the report |
| stake_value_bn, currency | | value of the stake, billions |
| source_url, notes | | where the figure is printed |

Example (illustrative values, not real figures):

```
prosus,tencent,2021-03-31,2021-06-21,2769.3,28.9,,,,,,https://example.com/annual-report-2021.pdf#page=10,Annual report 2021
```

## holdco_nav.csv

NAV statements from reports (interim results, annual reports, capital markets presentations).

| column | required | meaning |
|---|---|---|
| parent_id | yes | company id |
| as_of_date | yes | valuation date |
| currency | yes | currency of the `_bn` columns |
| published_at | yes | day the statement was published |
| asset_value_bn, listed_asset_value_bn, unlisted_asset_value_bn | | gross asset values |
| net_cash_bn | | net cash; negative for net debt |
| net_asset_value_bn | | NAV |
| nav_per_share, nav_per_share_currency | | NAV per share |
| shares_in_issue_m, shares_in_issue_date | | parent shares used for the per-share figure |
| source_url, notes | | |

## shares_outstanding.csv

Share counts used to turn shares held into % owned, e.g. from HKEX monthly returns
(`https://www.hkexnews.hk`). Hand-entered counts win over market-data counts for the same date.

| column | required | meaning |
|---|---|---|
| company_id | yes | company id |
| as_of_date | yes | date of the count |
| shares_outstanding_m | yes | shares outstanding, millions |
| published_at | yes | day the count was published |
| source_url, notes | | |

## observations.csv

Values that have no table of their own, one per company, metric and date (stored in the
`observations` table). Use one snake_case `metric` name per kind of figure and keep it stable,
since analysis code selects by it: `target_price`, `moat_rating`, `gross_margin`, `eps_estimate`.

| column | required | meaning |
|---|---|---|
| company_id | yes | company id |
| metric | yes | snake_case name of the figure |
| date | yes | date the value is for: the as-of date, or the period end (a future one for an estimate) |
| published_at | yes | day the report was published |
| value | one of the two | the number as printed |
| scale | | blank, `thousand`, `million` or `billion` (also `k`, `m`, `bn`): `value` is multiplied by it, so money is stored in full units |
| unit | | `EUR`, `USD`, `pct` (0 to 100), `ratio` (0 to 1), `count`, `score`, ... |
| value_text | one of the two | a non-numeric value, e.g. a rating (`wide`) |
| source_url, notes | | where the figure is printed |

A record is a company, metric and date. Entering the same record again with a new
`published_at` (a revised estimate, an updated target) stores a new version, so
`data.observations("prosus", metric="eps_estimate", as_of="2026-07-01")` returns what was
known on that day. Example (illustrative values, not real figures):

```
prosus,target_price,2026-11-20,2026-11-20,48,,EUR,,https://example.com/broker-note.pdf,12-month target
prosus,net_cash,2026-09-30,2026-11-24,15.2,billion,USD,,https://example.com/interim-results.pdf#page=4,
tencent,moat_rating,2026-10-01,2026-10-15,,,,wide,https://example.com/moat-report.pdf,
```

## publication_dates.csv

The quarterly NAV workbook does not say when each sheet was first published, so its rows are dated
the day the collector first saw them. That is fine going forward, but for the sheets that already
existed on the first run it hides their history from point-in-time queries. Enter the real
publication date of each sheet here (typically the date of the results announcement or trading
update for that quarter); the next run stores a new version with that date.

| column | required | meaning |
|---|---|---|
| parent_id | yes | company id |
| as_of_date | yes | quarter end of the sheet, e.g. `2024-06-30` |
| source | yes | `prosus_quarterly_nav` |
| published_at | yes | day the figures were first published |
| source_url, notes | | announcement the date comes from |

## Finding the figures in a PDF

`sophron-data nav pdf-candidates report.pdf --term Tencent` lists the lines of a report that
mention a holding next to a number, with page numbers, so the right figures are quick to find
and check. It needs the `pdf` extra (`uv sync --extra pdf`).
