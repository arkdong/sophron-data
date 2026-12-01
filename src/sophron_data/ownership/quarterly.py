"""The quarterly NAV workbook linked from the Prosus NAV page ("Download quarterly NAV").

One sheet per quarter end ("NAV - September 2026", back to September 2021), with the same
statement as the daily page at full precision. The workbook does not say when each sheet was
first published, so ``published_at`` is, in order of preference:

1. the date entered for that quarter in ``backfill/publication_dates.csv`` (basis
   ``document_date``), e.g. the date of the results announcement that first showed it;
2. the date this collector first saw the sheet (basis ``first_seen``, kept stable across runs);
3. today, for a sheet seen for the first time (basis ``first_seen``).

A first-seen date is only an upper bound: for sheets that predate the first run, enter the real
publication dates before using them in point-in-time research.
"""

from __future__ import annotations

import calendar
import io
import re
from collections.abc import Iterable, Sequence
from datetime import date
from typing import Any, cast
from urllib.parse import quote

import openpyxl
import pyarrow.compute as pc

from sophron_data.collectors.base import Collector, CollectorResult, RunContext
from sophron_data.config import Holding
from sophron_data.ownership.manual import publication_dates
from sophron_data.ownership.nav_page import quarterly_nav_url
from sophron_data.ownership.report import (
    NavReport,
    ReportLine,
    build_report,
    parse_long_date,
    parse_number,
    write_report,
)
from sophron_data.provenance import Provenance, PublishedBasis
from sophron_data.schemas import HOLDCO_NAV

SOURCE = "prosus_quarterly_nav"
_SHEET_NAME = re.compile(r"^NAV\s*-\s*([A-Za-z]+)\s+(\d{4})$")


def parse_quarterly_workbook(
    content: bytes,
    *,
    parent_id: str,
    currency: str = "USD",
    nav_per_share_currency: str = "EUR",
) -> list[tuple[str, NavReport]]:
    """``(sheet name, report)`` for every ``NAV - <Month> <Year>`` sheet of the workbook."""
    workbook = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    try:
        reports = []
        for sheet in workbook.worksheets:
            title = sheet.title.strip()
            if not _SHEET_NAME.match(title):
                continue
            rows = [tuple(row) for row in sheet.iter_rows(values_only=True)]
            report = parse_sheet(
                rows,
                parent_id=parent_id,
                sheet_name=title,
                currency=currency,
                nav_per_share_currency=nav_per_share_currency,
            )
            reports.append((title, report))
        return reports
    finally:
        workbook.close()


def parse_sheet(
    rows: Sequence[Sequence[Any]],
    *,
    parent_id: str,
    sheet_name: str,
    currency: str = "USD",
    nav_per_share_currency: str = "EUR",
) -> NavReport:
    """One quarterly sheet: a title row with the date, an ``Investment`` header row naming the
    share, price and value columns, then top-level labels in the header's column and nested
    labels one column to the right."""
    header_index, columns = _header(rows)
    as_of = _sheet_date(rows[:header_index], sheet_name)
    label_col = columns["label"]
    lines: list[ReportLine] = []
    for row in rows[header_index + 1 :]:
        level, label = _label(row, label_col)
        if label is None:
            continue
        lines.append(
            ReportLine(
                label,
                level,
                shares_m=_cell_number(row, columns.get("shares")),
                price=_cell_number(row, columns.get("price")),
                value=_cell_number(row, columns.get("value")),
            )
        )
    return build_report(
        parent_id, as_of, lines, currency=currency, nav_per_share_currency=nav_per_share_currency
    )


def _header(rows: Sequence[Sequence[Any]]) -> tuple[int, dict[str, int]]:
    for index, row in enumerate(rows[:20]):
        cells = [str(v).strip().lower() if v is not None else "" for v in row]
        if "investment" not in cells:
            continue
        columns = {"label": cells.index("investment")}
        for col, text in enumerate(cells):
            if text.startswith("shares held"):
                columns["shares"] = col
            elif text.startswith("share price"):
                columns["price"] = col
            elif text.startswith("value"):
                columns["value"] = col
        if "value" not in columns:
            raise ValueError("header row has no value column")
        return index, columns
    raise ValueError("no 'Investment' header row found")


def _sheet_date(title_rows: Iterable[Sequence[Any]], sheet_name: str) -> date:
    for row in title_rows:
        for value in row:
            if isinstance(value, str) and (found := parse_long_date(value)):
                return found
    match = _SHEET_NAME.match(sheet_name)  # fall back to the month end named by the sheet
    if match:
        for month_number, name in enumerate(calendar.month_name):
            if name and name.lower() == match.group(1).lower():
                year = int(match.group(2))
                return date(year, month_number, calendar.monthrange(year, month_number)[1])
    raise ValueError(f"{sheet_name}: no report date found")


def _label(row: Sequence[Any], label_col: int) -> tuple[int, str | None]:
    for level, col in enumerate((label_col, label_col + 1)):
        value = row[col] if col < len(row) else None
        if isinstance(value, str) and value.strip():
            return level, value
    return 0, None


def _cell_number(row: Sequence[Any], col: int | None) -> float | None:
    if col is None or col >= len(row):
        return None
    return parse_number(row[col])


class QuarterlyNavCollector(Collector):
    """Stores every sheet of the quarterly NAV workbook (re-read on every run; unchanged sheets
    are not stored again)."""

    name = "quarterly_nav"

    def run(self, ctx: RunContext, *, full: bool = False) -> CollectorResult:
        result = self.new_result()
        holdings = [
            h for h in ctx.settings.holdings if h.quarterly_nav_url or h.nav_page is not None
        ]
        if not holdings:
            result.warnings.append("no holding has a quarterly_nav_url or nav_page configured")
            return result
        for holding in holdings:
            try:
                self._collect(ctx, result, holding)
            except Exception as exc:
                self.fail(result, holding.parent, exc)
        return result

    def _collect(self, ctx: RunContext, result: CollectorResult, holding: Holding) -> None:
        url = holding.quarterly_nav_url or self._discover(ctx, holding)
        content = ctx.http.get_bytes(url)
        raw, retrieved_at = ctx.save_raw(
            source=SOURCE, dataset="workbook", key=holding.parent, payload=content, extension="xlsx"
        )
        overrides = publication_dates(ctx.settings)
        first_seen = self._first_seen(ctx, holding.parent)
        reports = parse_quarterly_workbook(
            content,
            parent_id=holding.parent,
            currency=holding.reporting_currency,
            nav_per_share_currency=holding.nav_per_share_currency,
        )
        if not reports:
            raise ValueError(f"no 'NAV - <Month> <Year>' sheets in {url}")
        for sheet_name, report in reports:
            override = overrides.get((holding.parent, report.as_of_date, SOURCE))
            if override is not None:
                published_at, basis = override.published_at, PublishedBasis.DOCUMENT_DATE
            else:
                published_at = first_seen.get(report.as_of_date, retrieved_at.date())
                basis = PublishedBasis.FIRST_SEEN
            provenance = Provenance(
                source=SOURCE,
                source_url=f"{url}#{quote(sheet_name)}",
                published_at=published_at,
                published_at_basis=basis,
                retrieved_at=retrieved_at,
                collector_version=self.version,
                raw_ref=raw.path,
            )
            write_report(self, ctx, result, report, holding, provenance)

    def _discover(self, ctx: RunContext, holding: Holding) -> str:
        if holding.nav_page is None:
            raise ValueError("set quarterly_nav_url or nav_page for this holding")
        page_url = holding.nav_page.url
        html = ctx.http.get_bytes(page_url).decode("utf-8", errors="replace")
        url = quarterly_nav_url(html, page_url)
        if url is None:
            raise ValueError(
                f"no quarterly NAV download link on {page_url}; set holdings[].quarterly_nav_url"
            )
        return url

    def _first_seen(self, ctx: RunContext, parent_id: str) -> dict[date, date]:
        """Earliest first-seen publication date already stored per quarter."""
        frame = ctx.store.read(
            HOLDCO_NAV,
            columns=["as_of_date", "published_at"],
            filter=(pc.field("parent_id") == parent_id)
            & (pc.field("source") == SOURCE)
            & (pc.field("published_at_basis") == PublishedBasis.FIRST_SEEN.value),
        )
        if frame.empty:
            return {}
        earliest = frame.groupby("as_of_date")["published_at"].min()
        return cast(dict[date, date], earliest.to_dict())
