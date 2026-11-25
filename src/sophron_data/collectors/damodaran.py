"""Aswath Damodaran's industry cost-of-capital datasets (pages.stern.nyu.edu/~adamodar).

Damodaran refreshes his industry datasets once a year, in early January. Each regional ``wacc``
workbook has an industry sheet with one row per industry (beta, cost of equity, cost of debt,
weights, cost of capital, ...). Rows are stored in long format: one per region, industry, metric
and dataset year. ``published_at`` is the file's ``Last-Modified`` date when the server sends one.
"""

from __future__ import annotations

import io
import re
from collections.abc import Mapping
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import pandas as pd

from sophron_data.collectors.base import Collector, CollectorResult, RunContext
from sophron_data.provenance import PublishedBasis
from sophron_data.schemas import COST_OF_CAPITAL

SOURCE = "damodaran"
_METRIC_NAMES = {
    "number of firms": "number_of_firms",
    "e/(d+e)": "equity_to_capital",
    "d/(d+e)": "debt_to_capital",
    "std dev in stock": "stock_std_dev",
    "after-tax cost of debt": "after_tax_cost_of_debt",
}
_YEAR = re.compile(r"\b(20\d{2})\b")


class DamodaranCollector(Collector):
    name = "damodaran"

    def run(self, ctx: RunContext, *, full: bool = False) -> CollectorResult:
        result = self.new_result()
        for region, url in ctx.settings.damodaran.files.items():
            try:
                self._collect(ctx, result, region, url, full=full)
            except Exception as exc:  # one workbook failing must not stop the others
                self.fail(result, region, exc)
        return result

    def _collect(
        self, ctx: RunContext, result: CollectorResult, region: str, url: str, *, full: bool
    ) -> None:
        response = ctx.http.get(url)
        file_name = url.rsplit("/", 1)[-1]
        extension = file_name.rsplit(".", 1)[-1] if "." in file_name else "xls"
        raw, retrieved_at = ctx.save_raw(
            source=SOURCE, dataset="wacc", key=region, payload=response.content, extension=extension
        )
        if not raw.is_new and not full:
            self.log.info("%s: workbook unchanged since the last run", region)
            return
        last_modified = http_date(response.headers.get("Last-Modified"))
        frame = parse_wacc_workbook(
            response.content,
            region=region,
            file_name=file_name,
            source_url=url,
            published_at=last_modified or retrieved_at.date(),
            published_at_basis=(
                PublishedBasis.HTTP_LAST_MODIFIED if last_modified else PublishedBasis.FIRST_SEEN
            ),
            retrieved_at=retrieved_at,
            collector_version=self.version,
            raw_ref=raw.path,
        )
        if frame.empty:
            raise ValueError(f"no industry rows found in {file_name}")
        self.write(ctx, result, COST_OF_CAPITAL, frame)


def http_date(value: str | None) -> date | None:
    """``Last-Modified`` header -> date (None when missing or unparseable)."""
    if not value:
        return None
    try:
        return parsedate_to_datetime(value).date()
    except (TypeError, ValueError):
        return None


def parse_wacc_workbook(
    content: bytes,
    *,
    region: str,
    file_name: str,
    source_url: str,
    published_at: date,
    published_at_basis: PublishedBasis,
    retrieved_at: datetime,
    collector_version: str,
    raw_ref: str | None,
) -> pd.DataFrame:
    """Industry sheet of a Damodaran ``wacc*.xls`` workbook -> cost_of_capital rows."""
    # calamine reads the .xls files (and .xlsx); pandas is retiring its xlrd engine.
    sheets: Mapping[str, pd.DataFrame] = pd.read_excel(
        io.BytesIO(content), sheet_name=None, header=None, engine="calamine"
    )
    sheet, header_row, industry_col = _industry_table(sheets)
    dataset_year = _dataset_year(sheet.iloc[:header_row]) or published_at.year
    headers = sheet.iloc[header_row]
    metrics = {
        col: metric_name(str(headers[col]))
        for col in sheet.columns
        if col != industry_col and _text(headers[col])
    }
    rows: list[dict[str, Any]] = []
    for _, values in sheet.iloc[header_row + 1 :].iterrows():
        industry = _text(values[industry_col])
        if not industry:
            continue
        numbers = {metric: _number(values[col]) for col, metric in metrics.items()}
        if all(v is None for v in numbers.values()):
            continue  # a note or a section title, not an industry row
        for metric, value in numbers.items():
            rows.append(
                {
                    "region": region,
                    "industry": industry,
                    "metric": metric,
                    "value": value,
                    "dataset_year": dataset_year,
                    "file_name": file_name,
                    "source": SOURCE,
                    "source_url": source_url,
                    "published_at": published_at,
                    "published_at_basis": published_at_basis.value,
                    "retrieved_at": retrieved_at,
                    "collector_version": collector_version,
                    "raw_ref": raw_ref,
                }
            )
    frame = pd.DataFrame(rows, columns=COST_OF_CAPITAL.column_names)
    return frame.drop_duplicates(subset=list(COST_OF_CAPITAL.key), keep="first")


def metric_name(header: str) -> str:
    """Column header -> snake_case metric name (``Cost of Capital`` -> ``cost_of_capital``)."""
    text = " ".join(header.split()).lower()
    if text in _METRIC_NAMES:
        return _METRIC_NAMES[text]
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")


def _industry_table(sheets: Mapping[str, pd.DataFrame]) -> tuple[pd.DataFrame, int, Any]:
    """Find the sheet and row holding the ``Industry Name`` header, preferring industry sheets."""
    ordered = sorted(sheets.items(), key=lambda item: "industry" not in item[0].lower())
    for _, sheet in ordered:
        for row_index in range(min(len(sheet), 60)):
            for col, value in sheet.iloc[row_index].items():
                if _text(value).lower() == "industry name":
                    return sheet, row_index, col
    raise ValueError("no sheet with an 'Industry Name' header")


def _dataset_year(preamble: pd.DataFrame) -> int | None:
    """Year of the update from the cells above the table (``Date updated: 05-Jan-26``)."""
    for _, row in preamble.iterrows():
        cells = list(row)
        for index, value in enumerate(cells):
            if "updated" not in _text(value).lower():
                continue
            for candidate in [value, *cells[index + 1 :]]:
                year = _year(candidate)
                if year:
                    return year
    return None


def _year(value: Any) -> int | None:
    if isinstance(value, datetime | date | pd.Timestamp):
        return value.year
    match = _YEAR.search(_text(value))
    return int(match.group(1)) if match else None


def _text(value: Any) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    return " ".join(str(value).split())


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return None if pd.isna(value) else float(value)
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        return None
