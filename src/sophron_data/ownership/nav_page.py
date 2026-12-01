"""The Prosus net asset value page (prosus.com/investors/investing-in-prosus/net-asset-value).

Prosus publishes a NAV estimate every day: listed holdings at the previous close ("prevailing
share prices updated daily at 00h00 CET"), unlisted holdings at analyst consensus, and net cash
or debt from the latest balance sheet. The heading states the date of the estimate; it becomes
``as_of_date`` and ``published_at`` (basis ``stated``). The page keeps no history, so it is
fetched daily and the raw HTML is archived.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from datetime import date
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

from sophron_data.collectors.base import Collector, CollectorResult, RunContext
from sophron_data.config import Holding
from sophron_data.ownership.report import (
    NavReport,
    ReportLine,
    build_report,
    parse_long_date,
    parse_number,
    write_report,
)
from sophron_data.provenance import Provenance, PublishedBasis

SOURCE = "prosus_nav_page"
_TABLE_PREFIX = "nav_rprt_Table_"
_SKIPPED_TABLES = frozenset({"Intro", "CalculationHeader"})


def parse_nav_page(
    html: str, *, parent_id: str, currency: str = "USD", nav_per_share_currency: str = "EUR"
) -> NavReport:
    """Parse the ``nav_rprt`` report tables of the Prosus NAV page."""
    soup = BeautifulSoup(html, "html.parser")
    for marker in soup.find_all("sup"):  # footnote markers
        marker.decompose()
    as_of = _report_date(soup)
    lines: list[ReportLine] = []
    for table in soup.find_all("table"):
        kind = _table_kind(table)
        if kind is None or kind in _SKIPPED_TABLES:
            continue
        rows = [
            [cell.get_text(" ", strip=True) for cell in row.find_all("td")]
            for row in table.find_all("tr")
            if row.find_all("td")
        ]
        lines.extend(_table_lines(kind, rows))
    if not lines:
        raise ValueError("no NAV report tables found on the page (has the layout changed?)")
    return build_report(
        parent_id,
        as_of,
        lines,
        currency=currency,
        nav_per_share_currency=nav_per_share_currency,
    )


def quarterly_nav_url(html: str, page_url: str) -> str | None:
    """Link behind the page's "Download quarterly NAV" button."""
    soup = BeautifulSoup(html, "html.parser")
    for form in soup.find_all("form"):
        action = str(form.get("action") or "")
        if action.lower().endswith((".xlsx", ".xls")):
            return urljoin(page_url, action)
    for link in soup.find_all("a", href=True):
        href = str(link["href"])
        if href.lower().endswith((".xlsx", ".xls")) and "nav" in href.lower():
            return urljoin(page_url, href)
    return None


def _report_date(soup: BeautifulSoup) -> date:
    headings = soup.select(".nav_rprt_h1") or soup.find_all(["h1", "h2"])
    for heading in headings:
        found = parse_long_date(heading.get_text(" ", strip=True))
        if found:
            return found
    raise ValueError("no report date found in the page headings")


def _table_kind(table: Tag) -> str | None:
    for css_class in table.get("class") or []:
        if css_class.startswith(_TABLE_PREFIX):
            return css_class[len(_TABLE_PREFIX) :]
    return None


def _table_lines(kind: str, rows: Sequence[Sequence[str]]) -> Iterator[ReportLine]:
    filled = [row for row in rows if any(cell for cell in row)]
    if not filled:
        return
    if kind == "ListedAssets":
        first, *rest = filled
        yield _line(first, 0)
        for row in rest:
            yield _line(row, 1)
    elif kind == "UnlistedAssets":
        yield from _grouped_lines(rows)
    elif kind in ("NetCashDebt", "ExchangeRates"):
        first, *rest = filled
        yield _line(first, 0)
        for row in rest:
            yield _line(row, 1)
    elif kind == "SegmentalSummary":
        # One "Asset value" row; renamed so it opens the segmental summary section.
        yield ReportLine("Asset value segmental summary", 0, value=parse_number(filled[0][-1]))
    elif kind.startswith("SegmentalSummary_"):
        for row in filled:
            yield _line(row, 1)
    else:  # AssetValue, Summary, NetTotalShares and any new single-level table
        for row in filled:
            yield _line(row, 0)


def _grouped_lines(rows: Sequence[Sequence[str]]) -> Iterator[ReportLine]:
    """Unlisted assets: a total row, then groups separated by blank rows (header + members)."""
    groups: list[list[Sequence[str]]] = [[]]
    for row in rows:
        if any(cell for cell in row):
            groups[-1].append(row)
        elif groups[-1]:
            groups.append([])
    groups = [g for g in groups if g]
    if not groups:
        return
    total, *first_group = groups[0]
    yield _line(total, 0)
    for group in ([first_group] if first_group else []) + groups[1:]:
        header, *members = group
        yield _line(header, 1)
        for row in members:
            yield _line(row, 2)


def _line(row: Sequence[str], level: int) -> ReportLine:
    label = row[0] if row else ""
    numbers = [parse_number(cell) for cell in row[1:]]
    if len(numbers) >= 3:
        return ReportLine(label, level, shares_m=numbers[0], price=numbers[1], value=numbers[2])
    return ReportLine(label, level, value=numbers[-1] if numbers else None)


ParseFunction = Callable[..., NavReport]
PARSERS: dict[str, ParseFunction] = {"prosus": parse_nav_page}


class NavPageCollector(Collector):
    """Fetches each configured NAV page and stores the statement it shows today."""

    name = "nav_page"

    def run(self, ctx: RunContext, *, full: bool = False) -> CollectorResult:
        result = self.new_result()
        holdings = [h for h in ctx.settings.holdings if h.nav_page is not None]
        if not holdings:
            result.warnings.append("no holding has a nav_page configured")
            return result
        for holding in holdings:
            try:
                self._collect(ctx, result, holding)
            except Exception as exc:
                self.fail(result, holding.parent, exc)
        return result

    def _collect(self, ctx: RunContext, result: CollectorResult, holding: Holding) -> None:
        assert holding.nav_page is not None
        url = holding.nav_page.url
        body = ctx.http.get_bytes(url)
        raw, retrieved_at = ctx.save_raw(
            source=SOURCE, dataset="nav_page", key=holding.parent, payload=body, extension="html"
        )
        parse = PARSERS[holding.nav_page.parser]
        report = parse(
            body.decode("utf-8", errors="replace"),
            parent_id=holding.parent,
            currency=holding.reporting_currency,
            nav_per_share_currency=holding.nav_per_share_currency,
        )
        provenance = Provenance(
            source=SOURCE,
            source_url=url,
            # The page is updated at midnight CET, which can still be the previous UTC day.
            published_at=min(report.as_of_date, retrieved_at.date()),
            published_at_basis=PublishedBasis.STATED,
            retrieved_at=retrieved_at,
            collector_version=self.version,
            raw_ref=raw.path,
        )
        write_report(self, ctx, result, report, holding, provenance)
