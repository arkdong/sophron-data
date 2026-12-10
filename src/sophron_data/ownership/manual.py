"""Hand-entered figures from reports: the semi-manual backfill path.

Figures that no source publishes in machine-readable form (Prosus's stake in Tencent before the
quarterly workbook starts, NAV from older reports, investee share counts, the publication dates
of quarterly NAV sheets, and any other value per company and date, such as figures from analyst
or moat reports, in ``observations.csv``) are typed into CSV files in the backfill folder
(``backfill/`` by default, see ``backfill/README.md``) and loaded on every run. Every row carries
the publication date and URL of the report it came from, so it takes part in point-in-time
queries like any other source. Amounts are entered as printed in reports (billions, millions,
percent) and converted here.

:func:`pdf_candidates` helps with the typing: it lists the lines of a report PDF that mention a
holding next to a number.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from sophron_data.collectors.base import Collector, CollectorResult, RunContext
from sophron_data.config import Settings
from sophron_data.provenance import PublishedBasis
from sophron_data.schemas import (
    HOLDCO_NAV,
    HOLDINGS_STAKE,
    OBSERVATIONS,
    SHARES_OUTSTANDING,
    TableSpec,
)

SOURCE = "manual"
NAV_FILE = "holdco_nav.csv"
STAKES_FILE = "holdings_stake.csv"
SHARES_FILE = "shares_outstanding.csv"
OBSERVATIONS_FILE = "observations.csv"
PUBLICATION_DATES_FILE = "publication_dates.csv"

SCALES: Mapping[str, float] = {
    "": 1.0,
    "thousand": 1e3,
    "k": 1e3,
    "million": 1e6,
    "m": 1e6,
    "billion": 1e9,
    "bn": 1e9,
}
"""Multipliers for the ``scale`` column of ``observations.csv``."""

_METRIC = re.compile(r"[a-z][a-z0-9_]*")

_FIGURE = re.compile(r"\d[\d\s,.]*\s*(%|per\s?cent|million|billion|bn\b|m\b)", re.IGNORECASE)


class ManualDataError(ValueError):
    """A hand-entered CSV file has a missing column or a value that cannot be read."""


@dataclass(frozen=True)
class CsvLayout:
    """Columns of one backfill file."""

    file_name: str
    required: tuple[str, ...]
    optional: tuple[str, ...]

    @property
    def columns(self) -> tuple[str, ...]:
        return self.required + self.optional


NAV_LAYOUT = CsvLayout(
    NAV_FILE,
    required=("parent_id", "as_of_date", "currency", "published_at"),
    optional=(
        "asset_value_bn",
        "listed_asset_value_bn",
        "unlisted_asset_value_bn",
        "net_cash_bn",
        "net_asset_value_bn",
        "nav_per_share",
        "nav_per_share_currency",
        "shares_in_issue_m",
        "shares_in_issue_date",
        "source_url",
        "notes",
    ),
)
STAKES_LAYOUT = CsvLayout(
    STAKES_FILE,
    required=("parent_id", "investee_id", "as_of_date", "published_at"),
    optional=(
        "shares_held_m",
        "percent_owned",
        "investee_shares_outstanding_m",
        "share_price",
        "share_price_currency",
        "stake_value_bn",
        "currency",
        "source_url",
        "notes",
    ),
)
SHARES_LAYOUT = CsvLayout(
    SHARES_FILE,
    required=("company_id", "as_of_date", "shares_outstanding_m", "published_at"),
    optional=("source_url", "notes"),
)
PUBLICATION_DATES_LAYOUT = CsvLayout(
    PUBLICATION_DATES_FILE,
    required=("parent_id", "as_of_date", "source", "published_at"),
    optional=("source_url", "notes"),
)
OBSERVATIONS_LAYOUT = CsvLayout(
    OBSERVATIONS_FILE,
    required=("company_id", "metric", "date", "published_at"),
    optional=("value", "scale", "unit", "value_text", "source_url", "notes"),
)


@dataclass(frozen=True)
class _Row:
    """One data line of a backfill file, with typed accessors that report the line number."""

    file_name: str
    line: int
    values: Mapping[str, str]

    def error(self, column: str, message: str) -> ManualDataError:
        return ManualDataError(f"{self.file_name} line {self.line}, {column}: {message}")

    def text(self, column: str) -> str | None:
        value = (self.values.get(column) or "").strip()
        return value or None

    def required_text(self, column: str) -> str:
        value = self.text(column)
        if value is None:
            raise self.error(column, "a value is required")
        return value

    def get_date(self, column: str, *, required: bool = False) -> date | None:
        value = self.text(column)
        if value is None:
            if required:
                raise self.error(column, "a date (YYYY-MM-DD) is required")
            return None
        try:
            return date.fromisoformat(value)
        except ValueError:
            raise self.error(column, f"not a YYYY-MM-DD date: {value!r}") from None

    def required_date(self, column: str) -> date:
        value = self.get_date(column, required=True)
        assert value is not None
        return value

    def number(self, column: str, scale: float = 1.0) -> float | None:
        value = self.text(column)
        if value is None:
            return None
        try:
            number = float(value.replace(",", "").replace(" ", ""))
        except ValueError:
            raise self.error(column, f"not a number: {value!r}") from None
        return number * scale

    def currency(self, column: str) -> str | None:
        value = self.text(column)
        if value is not None and not re.fullmatch(r"[A-Z]{3}", value):
            raise self.error(column, f"not a three-letter currency code: {value!r}")
        return value


def read_rows(content: bytes, layout: CsvLayout) -> list[_Row]:
    """Data lines of a backfill CSV; blank lines and lines starting with ``#`` are skipped."""
    text = content.decode("utf-8-sig")
    lines = [
        (number, line)
        for number, line in enumerate(text.splitlines(), start=1)
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not lines:
        return []
    reader = csv.reader(io.StringIO("\n".join(line for _, line in lines)))
    header = [name.strip() for name in next(reader)]
    missing = [name for name in layout.required if name not in header]
    if missing:
        raise ManualDataError(f"{layout.file_name}: missing columns {missing}")
    unknown = [name for name in header if name not in layout.columns]
    if unknown:
        raise ManualDataError(
            f"{layout.file_name}: unknown columns {unknown}; expected {list(layout.columns)}"
        )
    rows: list[_Row] = []
    for (number, _), values in zip(lines[1:], reader, strict=False):
        rows.append(_Row(layout.file_name, number, dict(zip(header, values, strict=False))))
    return rows


def _check_dates(row: _Row, as_of: date, published_at: date) -> None:
    if published_at < as_of:
        raise row.error("published_at", f"{published_at} is before the as-of date {as_of}")


def _check_company(row: _Row, column: str, settings: Settings) -> str:
    company_id = row.required_text(column)
    if company_id not in {c.id for c in settings.companies}:
        raise row.error(column, f"{company_id!r} is not a configured company id")
    return company_id


def _provenance(row: _Row, published_at: date, provenance: Mapping[str, Any]) -> dict[str, Any]:
    return {
        **provenance,
        "source_url": row.text("source_url"),
        "published_at": published_at,
        "published_at_basis": PublishedBasis.DOCUMENT_DATE.value,
    }


def load_holdco_nav(
    content: bytes, settings: Settings, provenance: Mapping[str, Any]
) -> pd.DataFrame:
    records = []
    for row in read_rows(content, NAV_LAYOUT):
        as_of = row.required_date("as_of_date")
        published_at = row.required_date("published_at")
        _check_dates(row, as_of, published_at)
        shares_m = row.number("shares_in_issue_m")
        records.append(
            {
                "parent_id": _check_company(row, "parent_id", settings),
                "as_of_date": as_of,
                "currency": row.currency("currency"),
                "asset_value": row.number("asset_value_bn", 1e9),
                "listed_asset_value": row.number("listed_asset_value_bn", 1e9),
                "unlisted_asset_value": row.number("unlisted_asset_value_bn", 1e9),
                "net_cash": row.number("net_cash_bn", 1e9),
                "net_asset_value": row.number("net_asset_value_bn", 1e9),
                "nav_per_share": row.number("nav_per_share"),
                "nav_per_share_currency": row.currency("nav_per_share_currency"),
                "shares_in_issue": None if shares_m is None else round(shares_m * 1e6),
                "shares_in_issue_date": row.get_date("shares_in_issue_date"),
                **_provenance(row, published_at, provenance),
            }
        )
    return pd.DataFrame(records, columns=HOLDCO_NAV.column_names)


def load_holdings_stake(
    content: bytes, settings: Settings, provenance: Mapping[str, Any]
) -> pd.DataFrame:
    records = []
    for row in read_rows(content, STAKES_LAYOUT):
        as_of = row.required_date("as_of_date")
        published_at = row.required_date("published_at")
        _check_dates(row, as_of, published_at)
        percent = row.number("percent_owned")
        if percent is not None and not 0 <= percent <= 100:
            raise row.error("percent_owned", f"expected a percentage between 0 and 100: {percent}")
        shares_m = row.number("shares_held_m")
        outstanding_m = row.number("investee_shares_outstanding_m")
        records.append(
            {
                "parent_id": _check_company(row, "parent_id", settings),
                "investee_id": _check_company(row, "investee_id", settings),
                "as_of_date": as_of,
                "shares_held": None if shares_m is None else round(shares_m * 1e6),
                "pct_owned": None if percent is None else percent / 100,
                "investee_shares_outstanding": (
                    None if outstanding_m is None else round(outstanding_m * 1e6)
                ),
                "share_price": row.number("share_price"),
                "share_price_currency": row.currency("share_price_currency"),
                "fx_rate": None,
                "stake_value": row.number("stake_value_bn", 1e9),
                "currency": row.currency("currency"),
                "method": "reported",
                "inputs": None,
                "notes": row.text("notes"),
                **_provenance(row, published_at, provenance),
            }
        )
    return pd.DataFrame(records, columns=HOLDINGS_STAKE.column_names)


def load_shares_outstanding(
    content: bytes, settings: Settings, provenance: Mapping[str, Any]
) -> pd.DataFrame:
    records = []
    for row in read_rows(content, SHARES_LAYOUT):
        as_of = row.required_date("as_of_date")
        published_at = row.required_date("published_at")
        _check_dates(row, as_of, published_at)
        shares_m = row.number("shares_outstanding_m")
        if shares_m is None or shares_m <= 0:
            raise row.error("shares_outstanding_m", "a positive number of millions is required")
        records.append(
            {
                "company_id": _check_company(row, "company_id", settings),
                "as_of_date": as_of,
                "shares_outstanding": round(shares_m * 1e6),
                "notes": row.text("notes"),
                **_provenance(row, published_at, provenance),
            }
        )
    return pd.DataFrame(records, columns=SHARES_OUTSTANDING.column_names)


def load_observations(
    content: bytes, settings: Settings, provenance: Mapping[str, Any]
) -> pd.DataFrame:
    """Any value per company and date. ``value`` is multiplied by ``scale`` (blank, thousand,
    million or billion), so money can be typed as printed and is stored in full units.

    ``date`` may come after ``published_at``: an estimate is stated for a future period end, and
    each revision of it is a new version of the same record."""
    records = []
    for row in read_rows(content, OBSERVATIONS_LAYOUT):
        day = row.required_date("date")
        published_at = row.required_date("published_at")
        metric = row.required_text("metric")
        if not _METRIC.fullmatch(metric):
            raise row.error("metric", f"use a snake_case name such as target_price: {metric!r}")
        scale_name = (row.text("scale") or "").lower()
        if scale_name not in SCALES:
            raise row.error("scale", f"expected one of {sorted(n for n in SCALES if n)}")
        value = row.number("value", SCALES[scale_name])
        value_text = row.text("value_text")
        if value is None and value_text is None:
            raise row.error("value", "a value or a value_text is required")
        records.append(
            {
                "company_id": _check_company(row, "company_id", settings),
                "metric": metric,
                "date": day,
                "value": value,
                "value_text": value_text,
                "unit": row.text("unit"),
                "notes": row.text("notes"),
                **_provenance(row, published_at, provenance),
            }
        )
    return pd.DataFrame(records, columns=OBSERVATIONS.column_names)


@dataclass(frozen=True, slots=True)
class PublicationDate:
    """When the report behind ``(parent_id, as_of_date, source)`` was first published."""

    parent_id: str
    as_of_date: date
    source: str
    published_at: date
    source_url: str | None = None


def load_publication_dates(content: bytes) -> dict[tuple[str, date, str], PublicationDate]:
    dates: dict[tuple[str, date, str], PublicationDate] = {}
    for row in read_rows(content, PUBLICATION_DATES_LAYOUT):
        entry = PublicationDate(
            parent_id=row.required_text("parent_id"),
            as_of_date=row.required_date("as_of_date"),
            source=row.required_text("source"),
            published_at=row.required_date("published_at"),
            source_url=row.text("source_url"),
        )
        _check_dates(row, entry.as_of_date, entry.published_at)
        key = (entry.parent_id, entry.as_of_date, entry.source)
        if key in dates:
            raise row.error("as_of_date", f"duplicate entry for {key}")
        dates[key] = entry
    return dates


def publication_dates(settings: Settings) -> dict[tuple[str, date, str], PublicationDate]:
    """Entries of the publication dates file, or nothing when the file does not exist."""
    path = Path(settings.manual.directory) / PUBLICATION_DATES_FILE
    return load_publication_dates(path.read_bytes()) if path.is_file() else {}


Loader = Callable[[bytes, Settings, Mapping[str, Any]], pd.DataFrame]


@dataclass(frozen=True)
class BackfillFile:
    """A CSV file of the backfill folder and the table its rows go to."""

    file_name: str
    spec: TableSpec
    load: Loader

    def __str__(self) -> str:
        return self.file_name


BACKFILL_FILES: tuple[BackfillFile, ...] = (
    BackfillFile(NAV_FILE, HOLDCO_NAV, load_holdco_nav),
    BackfillFile(STAKES_FILE, HOLDINGS_STAKE, load_holdings_stake),
    BackfillFile(SHARES_FILE, SHARES_OUTSTANDING, load_shares_outstanding),
    BackfillFile(OBSERVATIONS_FILE, OBSERVATIONS, load_observations),
)


class ManualCollector(Collector[BackfillFile]):
    """Loads the backfill CSV files. Rows already stored are skipped, so it runs every time."""

    name = "manual"
    tables = (HOLDCO_NAV, HOLDINGS_STAKE, SHARES_OUTSTANDING, OBSERVATIONS)
    jobs = ("daily", "weekly")
    requires = "backfill CSV files (manual.directory)"

    def run(self, ctx: RunContext, *, full: bool = False) -> CollectorResult:
        directory = Path(ctx.settings.manual.directory)
        if not directory.is_dir():
            result = self.new_result()
            result.warnings.append(f"backfill folder {directory} not found")
            return result
        result = super().run(ctx, full=full)
        try:
            publication_dates(ctx.settings)  # validated here; applied by the quarterly collector
        except Exception as exc:
            self.fail(result, PUBLICATION_DATES_FILE, exc)
        return result

    def targets(self, ctx: RunContext) -> list[BackfillFile]:
        directory = Path(ctx.settings.manual.directory)
        return [f for f in BACKFILL_FILES if (directory / f.file_name).is_file()]

    def collect(
        self, ctx: RunContext, result: CollectorResult, target: BackfillFile, *, full: bool
    ) -> None:
        path = Path(ctx.settings.manual.directory) / target.file_name
        content = path.read_bytes()
        raw, retrieved_at = ctx.save_raw(
            source=SOURCE,
            dataset=target.spec.name,
            key=path.stem,
            payload=content,
            extension="csv",
        )
        provenance = {
            "source": SOURCE,
            "retrieved_at": retrieved_at,
            "collector_version": self.version,
            "raw_ref": raw.path,
        }
        self.write(ctx, result, target.spec, target.load(content, ctx.settings, provenance))


@dataclass(frozen=True, slots=True)
class Candidate:
    page: int
    text: str


def pdf_candidates(path: str | Path, terms: Sequence[str]) -> Iterator[Candidate]:
    """Lines of a PDF report that mention one of ``terms`` next to a figure.

    For example ``pdf_candidates("prosus-annual-report-2021.pdf", ["Tencent"])`` lists the
    lines with Tencent's share count, effective interest and carrying value, with page numbers,
    ready to be checked and typed into ``holdings_stake.csv``. Needs the ``pdf`` extra (pypdf).
    """
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - depends on the installed extras
        raise RuntimeError("install the 'pdf' extra: pip install 'sophron-data[pdf]'") from exc
    wanted = [term.lower() for term in terms]
    reader = PdfReader(str(path))
    for number, page in enumerate(reader.pages, start=1):
        for line in (page.extract_text() or "").splitlines():
            text = " ".join(line.split())
            if any(term in text.lower() for term in wanted) and _FIGURE.search(text):
                yield Candidate(number, text)
