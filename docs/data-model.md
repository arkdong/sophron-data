# Data model

How the store versions data, what `as_of` means, and where files live.

## Versions and point-in-time queries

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

## Store layout

```
raw/<source>/<dataset>/<key>/<timestamp>_<sha256>.<ext>[.gz]   untouched payloads, stored once per distinct content
tables/<table>/part-<timestamp>-<id>.parquet                    append-only Parquet (zstd)
state/                                                          collector state, last run per job
runs/<date>/<run id>.json                                        run records
```

`sophron-data compact` merges each table's files into one (the weekly job does this).
