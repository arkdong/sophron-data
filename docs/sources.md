# Sources

What each source collects, its schedule and its terms of use.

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

## Holding-company NAV and ownership

For each configured holding (Prosus, with Tencent as investee) four sources feed the same
tables, each row keeping its own source:

| source | what | history |
|---|---|---|
| `prosus_nav_page` | the NAV page, fetched every day (the page keeps no history, so the raw HTML is archived) | from the first run |
| `prosus_quarterly_nav` | every sheet of the "Download quarterly NAV" workbook | quarter ends from September 2021 |
| `prosus_nav_page_wayback` | Internet Archive captures of the NAV page (`sophron-data nav wayback`) | roughly monthly from late 2024 |
| `manual` | figures typed in from reports ([../backfill/README.md](../backfill/README.md)) | as far back as needed |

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
