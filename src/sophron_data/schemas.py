"""Table definitions: the contract every table in the store follows.

Each table declares, besides its columns:

* ``entity`` - the column(s) naming what a row is about, and ``entity_kind``: ``company`` (a
  company id from the configuration), ``ticker`` (a price-source symbol of a company), or another
  label such as ``fx_pair``. The research API maps company ids and tickers onto these columns, so
  ``get("prices_daily", "tencent")`` and ``get("news_articles", "0700.HK")`` both work;
* ``date_column`` - the date the row describes (trading day, valuation date, period end, ...);
* ``key`` - what identifies a record, and ``pit_key`` - what identifies the measured quantity
  across publications (defaults to ``key``).

Every table also carries the same provenance columns (see :mod:`sophron_data.provenance`).

Tables are append-only. A *record* is identified by the table's ``key``; every time a source
publishes a different value for the same record, a new row (a new *version*) is appended. The
``latest`` view keeps the newest version per key, ordered by ``retrieved_at`` then
``published_at``. Point-in-time queries keep, per ``pit_key``, the newest version that had been
published on the requested date.

To add a table, define a :class:`TableSpec` below and add it to :data:`TABLES`.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, cast

import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc

from sophron_data.provenance import (
    HASH_EXCLUDED_COLUMNS,
    PROVENANCE_COLUMNS,
    PROVENANCE_FIELDS,
    ROW_HASH_FIELD,
    PublishedBasis,
)

COMPANY = "company"
"""Entity kind: the entity column holds company ids from the configuration."""

TICKER = "ticker"
"""Entity kind: the entity column holds price-source symbols (a company's listings)."""

_BASES = frozenset(basis.value for basis in PublishedBasis)


class SchemaError(ValueError):
    """Raised when a frame does not match its table definition."""


@dataclass(frozen=True, slots=True)
class Column:
    """One data column of a table."""

    name: str
    type: pa.DataType
    nullable: bool = True
    description: str = ""

    def field(self) -> pa.Field:
        return pa.field(self.name, self.type, nullable=self.nullable)


@dataclass(frozen=True)
class TableSpec:
    """Definition of one table in the store."""

    name: str
    description: str
    columns: tuple[Column, ...]
    key: tuple[str, ...]
    pit_key: tuple[str, ...] | None = None
    date_column: str | None = None
    entity: tuple[str, ...] = ()
    """Column(s) naming what a row is about; several columns form one ``a/b`` value (FX pairs)."""

    entity_kind: str = COMPANY
    """:data:`COMPANY`, :data:`TICKER`, or a label for other identifiers (``fx_pair``, ...)."""

    _names: frozenset[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        names = [c.name for c in self.columns]
        overlap = set(names) & (set(PROVENANCE_COLUMNS) | {ROW_HASH_FIELD.name})
        if overlap:
            raise SchemaError(f"{self.name}: columns clash with provenance columns: {overlap}")
        all_names = set(names) | set(PROVENANCE_COLUMNS)
        groups = (("key", self.key), ("pit_key", self.pit_key or ()), ("entity", self.entity))
        for group_name, group in groups:
            missing = set(group) - all_names
            if missing:
                raise SchemaError(f"{self.name}: {group_name} refers to unknown columns {missing}")
        if self.date_column is not None and self.date_column not in names:
            raise SchemaError(f"{self.name}: unknown date column {self.date_column!r}")
        object.__setattr__(self, "_names", frozenset(all_names))

    @property
    def point_in_time_key(self) -> tuple[str, ...]:
        """Columns identifying the measured quantity across publications."""
        return self.pit_key or self.key

    @property
    def entity_label(self) -> str:
        """The entity column(s) as shown to users, e.g. ``ticker`` or ``base/quote``."""
        return "/".join(self.entity)

    @property
    def order_by(self) -> tuple[str, ...]:
        """Default row order: entity, then the key (with the date first if the key lacks it)."""
        dated = (self.date_column,) if self.date_column and self.date_column not in self.key else ()
        return tuple(dict.fromkeys((*self.entity, *dated, *self.key)))

    def column(self, name: str) -> Column | None:
        """The data column called ``name`` (None for provenance columns and unknown names)."""
        return next((c for c in self.columns if c.name == name), None)

    @property
    def column_names(self) -> list[str]:
        """Data columns followed by provenance columns (everything except ``row_hash``)."""
        return [c.name for c in self.columns] + list(PROVENANCE_COLUMNS)

    @property
    def write_schema(self) -> pa.Schema:
        """Schema of rows handed to the store (before the row hash is added)."""
        return pa.schema([c.field() for c in self.columns] + list(PROVENANCE_FIELDS))

    @property
    def arrow_schema(self) -> pa.Schema:
        """Schema of the Parquet files on disk."""
        return self.write_schema.append(ROW_HASH_FIELD)

    @property
    def hash_columns(self) -> list[str]:
        """Columns whose values decide whether a row is a new version."""
        return [n for n in self.column_names if n not in HASH_EXCLUDED_COLUMNS]

    def has_column(self, name: str) -> bool:
        return name in self._names or name == ROW_HASH_FIELD.name

    def conform(self, frame: pd.DataFrame) -> pa.Table:
        """Validate ``frame`` against the table and convert it to Arrow with the exact schema.

        Missing nullable columns are filled with nulls; missing required columns, unknown
        columns and nulls in required columns raise :class:`SchemaError`.
        """
        extra = set(frame.columns) - set(self.column_names)
        if extra:
            raise SchemaError(f"{self.name}: unexpected columns {sorted(extra)}")
        schema = self.write_schema
        arrays: list[pa.Array] = []
        for schema_field in schema:
            if schema_field.name in frame.columns:
                values = frame[schema_field.name]
            elif schema_field.nullable:
                values = pd.Series([None] * len(frame), dtype=object)
            else:
                raise SchemaError(f"{self.name}: missing required column {schema_field.name!r}")
            arrays.append(_to_arrow(values, schema_field, self.name))
        table = pa.Table.from_arrays(arrays, schema=schema)
        null_required = [
            f.name for f in schema if not f.nullable and table.column(f.name).null_count > 0
        ]
        if null_required:
            raise SchemaError(f"{self.name}: nulls in required columns {null_required}")
        unknown_bases = set(pc.unique(table.column("published_at_basis")).to_pylist()) - _BASES
        if unknown_bases:
            raise SchemaError(
                f"{self.name}: unknown published_at_basis {sorted(unknown_bases)}; "
                f"use a PublishedBasis value: {sorted(_BASES)}"
            )
        return table

    def empty_table(self) -> pa.Table:
        return self.arrow_schema.empty_table()


def _to_arrow(values: pd.Series[Any], schema_field: pa.Field, table: str) -> pa.Array:
    target = schema_field.type
    try:
        if pa.types.is_date32(target):
            converted = [_as_date(v) for v in values]
            return pa.array(converted, type=target)
        if pa.types.is_timestamp(target):
            stamps = pd.to_datetime(values, utc=True)
            return pa.array(stamps, type=target)
        if pa.types.is_floating(target):
            numbers = pd.to_numeric(values, errors="raise").astype("float64")
            return pa.array(numbers, type=target, from_pandas=True)
        if pa.types.is_integer(target):
            cleaned = [None if _is_missing(v) else int(v) for v in values]
            return pa.array(cleaned, type=target)
        if pa.types.is_boolean(target):
            flags = [None if _is_missing(v) else bool(v) for v in values]
            return pa.array(flags, type=target)
        if pa.types.is_string(target):
            texts = [None if _is_missing(v) else str(v) for v in values]
            return pa.array(texts, type=target)
    except (ValueError, TypeError, pa.ArrowInvalid) as exc:
        raise SchemaError(
            f"{table}.{schema_field.name}: cannot convert to {target}: {exc}"
        ) from exc
    raise SchemaError(f"{table}.{schema_field.name}: unsupported type {target}")


def _is_missing(value: object) -> bool:
    if value is None or value is pd.NaT:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    return bool(pd.api.types.is_scalar(value) and pd.isna(cast(Any, value)))


def _as_date(value: object) -> date | None:
    if _is_missing(value):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    raise ValueError(f"not a date: {value!r}")


def row_hashes(table: pa.Table, columns: Sequence[str]) -> pa.Array:
    """Stable content hash per row over ``columns`` (32 hex characters of SHA-256)."""
    rows = table.select(list(columns)).to_pylist()
    return pa.array(
        [_hash_values(row[c] for c in columns) for row in rows],
        type=pa.string(),
    )


def _hash_values(values: Iterable[object]) -> str:
    digest = hashlib.sha256()
    for value in values:
        digest.update(_canonical(value).encode("utf-8"))
        digest.update(b"\x1f")
    return digest.hexdigest()[:32]


def _canonical(value: object) -> str:
    if value is None:
        return "\x00"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float):
        return "nan" if math.isnan(value) else repr(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    return str(value)


def _col(name: str, type_: pa.DataType, nullable: bool = True, description: str = "") -> Column:
    return Column(name, type_, nullable, description)


_STR = pa.string()
_F64 = pa.float64()
_DATE = pa.date32()
_I32 = pa.int32()

PRICES_DAILY = TableSpec(
    name="prices_daily",
    description=(
        "Daily OHLCV per listing as returned by the price source. Yahoo's close is adjusted "
        "for splits only; adj_close is also adjusted for dividends and changes retroactively."
    ),
    columns=(
        _col("ticker", _STR, False, "Price-source symbol, e.g. PRX.AS or 0700.HK"),
        _col("date", _DATE, False, "Trading day"),
        _col("currency", _STR, description="Quote currency reported by the source"),
        _col("open", _F64),
        _col("high", _F64),
        _col("low", _F64),
        _col("close", _F64, description="Close, split-adjusted"),
        _col("adj_close", _F64, description="Close adjusted for splits and dividends"),
        _col("volume", _F64),
        _col("dividends", _F64, description="Cash dividend going ex on this day, per share"),
        _col("stock_splits", _F64, description="Split ratio effective this day (0 = none)"),
    ),
    key=("ticker", "date"),
    date_column="date",
    entity=("ticker",),
    entity_kind=TICKER,
)

FX_DAILY = TableSpec(
    name="fx_daily",
    description="Daily FX closes: units of `quote` currency per one unit of `base` currency.",
    columns=(
        _col("base", _STR, False, "ISO currency, e.g. HKD"),
        _col("quote", _STR, False, "ISO currency, e.g. USD"),
        _col("date", _DATE, False),
        _col("rate", _F64, False, "Quote currency per one base currency"),
        _col("ticker", _STR, description="Price-source symbol, e.g. HKDUSD=X"),
    ),
    key=("base", "quote", "date"),
    date_column="date",
    entity=("base", "quote"),
    entity_kind="fx_pair",
)

FILINGS_INDEX = TableSpec(
    name="filings_index",
    description="One row per regulatory filing (SEC EDGAR) or ESEF report (filings.xbrl.org).",
    columns=(
        _col("company_id", _STR, False, "Company id from the configuration"),
        _col("entity_id", _STR, False, "CIK (10 digits) or LEI"),
        _col("entity_name", _STR),
        _col("filing_id", _STR, False, "EDGAR accession number or filings.xbrl.org fxo_id"),
        _col("form", _STR, description="10-K, 10-Q, 8-K, 20-F, ESEF-AFR, ..."),
        _col("filing_date", _DATE, False),
        _col("period_end", _DATE, description="Reporting period end, when known"),
        _col("accepted_at", pa.timestamp("us", tz="UTC"), description="EDGAR acceptance time"),
        _col("document_url", _STR, description="Primary document or iXBRL report"),
        _col("data_url", _STR, description="Machine-readable data (xBRL-JSON), when available"),
        _col("country", _STR),
        _col("is_xbrl", pa.bool_()),
    ),
    key=("entity_id", "filing_id"),
    date_column="filing_date",
    entity=("company_id",),
)

FUNDAMENTALS_FACTS = TableSpec(
    name="fundamentals_facts",
    description=(
        "XBRL facts in long format from SEC companyfacts and ESEF xBRL-JSON. The same fact "
        "reported again in a later filing is a separate row with that filing's published_at."
    ),
    columns=(
        _col("company_id", _STR, False),
        _col("entity_id", _STR, False, "CIK (10 digits) or LEI"),
        _col("entity_name", _STR),
        _col("taxonomy", _STR, False, "us-gaap, ifrs-full, dei, or a company extension prefix"),
        _col("concept", _STR, False, "Concept local name, e.g. Revenues"),
        _col("label", _STR),
        _col("unit", _STR, description="USD, EUR, shares, USD/shares, pure; null for text"),
        _col("value", _F64, description="Numeric value in `unit` (not scaled)"),
        _col("value_text", _STR, description="Value of non-numeric facts (text blocks)"),
        _col("decimals", _I32),
        _col("period_start", _DATE, description="Null for instant facts"),
        _col("period_end", _DATE, False, "Instant date, or end of the duration (inclusive)"),
        _col("fiscal_year", _I32),
        _col("fiscal_period", _STR, description="FY, Q1, Q2, Q3 (EDGAR only)"),
        _col("form", _STR),
        _col("filing_id", _STR, False),
        _col("frame", _STR, description="EDGAR calendar frame, e.g. CY2026Q2I"),
        _col("dimensions", _STR, False, "Canonical JSON of XBRL dimensions; '{}' if none"),
    ),
    key=(
        "entity_id",
        "taxonomy",
        "concept",
        "unit",
        "period_start",
        "period_end",
        "dimensions",
        "filing_id",
    ),
    pit_key=(
        "entity_id",
        "taxonomy",
        "concept",
        "unit",
        "period_start",
        "period_end",
        "dimensions",
    ),
    date_column="period_end",
    entity=("company_id",),
)

HOLDCO_NAV = TableSpec(
    name="holdco_nav",
    description=(
        "Holding-company net asset value reports: one row per parent, valuation date and "
        "source. Money columns are in `currency` units (not billions); shares are counts."
    ),
    columns=(
        _col("parent_id", _STR, False),
        _col("as_of_date", _DATE, False, "Valuation date stated by the report"),
        _col("currency", _STR, False, "Reporting currency of the money columns"),
        _col("asset_value", _F64, description="Gross asset value"),
        _col("listed_asset_value", _F64),
        _col("unlisted_asset_value", _F64),
        _col("net_cash", _F64, description="Net cash (negative = net debt)"),
        _col("net_asset_value", _F64),
        _col("nav_per_share", _F64),
        _col("nav_per_share_currency", _STR),
        _col("shares_in_issue", _F64, description="Parent shares in issue, net of treasury"),
        _col("shares_in_issue_date", _DATE),
    ),
    key=("parent_id", "as_of_date", "source"),
    pit_key=("parent_id", "as_of_date", "source"),
    date_column="as_of_date",
    entity=("parent_id",),
)

HOLDCO_NAV_ITEMS = TableSpec(
    name="holdco_nav_items",
    description="Every line of a NAV report: holdings, segments, cash, debt, totals, FX rates.",
    columns=(
        _col("parent_id", _STR, False),
        _col("as_of_date", _DATE, False),
        _col("item", _STR, False, "Line label without footnote markers"),
        _col("item_label", _STR, description="Label exactly as printed"),
        _col(
            "category",
            _STR,
            False,
            "listed, unlisted, segment, subtotal, cash, debt, net_cash, total, fx_rate, "
            "segment_summary",
        ),
        _col("segment", _STR, description="Group the line sits under (e.g. LatAm)"),
        _col("shares_held", _F64, description="Shares held (count)"),
        _col("share_price", _F64, description="Share price in the listing's local currency"),
        _col("value", _F64, description="Value in `currency` units; the rate for fx_rate lines"),
        _col("currency", _STR),
    ),
    key=("parent_id", "as_of_date", "source", "category", "segment", "item"),
    date_column="as_of_date",
    entity=("parent_id",),
)

HOLDINGS_STAKE = TableSpec(
    name="holdings_stake",
    description=(
        "A parent's stake in a listed investee per date: shares held, % owned and value. "
        "method = published (parent's own NAV report), reported (entered from a report during "
        "backfill) or computed (shares known at the date x close price x FX)."
    ),
    columns=(
        _col("parent_id", _STR, False),
        _col("investee_id", _STR, False),
        _col("as_of_date", _DATE, False),
        _col("shares_held", _F64, description="Shares held (count)"),
        _col("pct_owned", _F64, description="Fraction of investee shares outstanding (0-1)"),
        _col("investee_shares_outstanding", _F64),
        _col("share_price", _F64, description="Investee share price, local currency"),
        _col("share_price_currency", _STR),
        _col("fx_rate", _F64, description="Reporting currency per unit of local currency"),
        _col("stake_value", _F64, description="Value of the stake in `currency` units"),
        _col("currency", _STR),
        _col("method", _STR, False, "published, reported or computed"),
        _col("inputs", _STR, description="JSON lineage of the inputs used by computed rows"),
        _col("notes", _STR),
    ),
    key=("parent_id", "investee_id", "as_of_date", "method", "source"),
    date_column="as_of_date",
    entity=("parent_id",),
)

SHARES_OUTSTANDING = TableSpec(
    name="shares_outstanding",
    description="Shares outstanding per company and date, used to turn shares held into % owned.",
    columns=(
        _col("company_id", _STR, False),
        _col("as_of_date", _DATE, False),
        _col("shares_outstanding", _F64, False),
        _col("notes", _STR),
    ),
    key=("company_id", "as_of_date", "source"),
    date_column="as_of_date",
    entity=("company_id",),
)

NEWS_ARTICLES = TableSpec(
    name="news_articles",
    description="Article metadata from the GDELT DOC API (no article text).",
    columns=(
        _col("company_id", _STR, False),
        _col("query", _STR, False, "GDELT query that matched the article"),
        _col("url", _STR, False),
        _col("title", _STR),
        _col("domain", _STR),
        _col("language", _STR),
        _col("source_country", _STR),
        _col("seen_at", pa.timestamp("us", tz="UTC"), False, "When GDELT first saw it"),
        _col("social_image", _STR),
    ),
    key=("company_id", "url"),
    date_column="seen_at",
    entity=("company_id",),
)

NEWS_TONE_DAILY = TableSpec(
    name="news_tone_daily",
    description="GDELT average tone per company and UTC day (mean of the timeline points).",
    columns=(
        _col("company_id", _STR, False),
        _col("query", _STR, False),
        _col("date", _DATE, False),
        _col("avg_tone", _F64, False, "GDELT tone; negative = negative coverage"),
        _col("n_points", _I32, False, "Timeline points averaged into the day"),
    ),
    key=("company_id", "date"),
    date_column="date",
    entity=("company_id",),
)

COST_OF_CAPITAL = TableSpec(
    name="cost_of_capital",
    description="Damodaran industry averages (cost of equity, debt and capital, betas, ...).",
    columns=(
        _col("region", _STR, False, "Damodaran region, e.g. Europe, US, Global"),
        _col("industry", _STR, False),
        _col("metric", _STR, False, "snake_case metric, e.g. cost_of_capital, beta"),
        _col("value", _F64),
        _col("dataset_year", _I32, False, "Year of the January update the figures belong to"),
        _col("file_name", _STR),
    ),
    key=("region", "industry", "metric", "dataset_year"),
    entity=("industry",),
    entity_kind="industry",
)

OBSERVATIONS = TableSpec(
    name="observations",
    description=(
        "Values per company and date that have no table of their own: figures typed in from "
        "analyst or moat reports, KPIs, scores, or a simple series from a new source. One row "
        "per company, metric, date and source."
    ),
    columns=(
        _col("company_id", _STR, False, "Company id from the configuration"),
        _col("metric", _STR, False, "snake_case name, e.g. moat_rating, target_price"),
        _col(
            "date",
            _DATE,
            False,
            "Date the value is for: as-of date or period end (future for estimates)",
        ),
        _col("value", _F64, description="Numeric value in `unit` (money in full units)"),
        _col("value_text", _STR, description="Non-numeric value, e.g. a rating"),
        _col("unit", _STR, description="EUR, USD, pct (0-100), ratio (0-1), count, score, ..."),
        _col("notes", _STR),
    ),
    key=("company_id", "metric", "date", "source"),
    date_column="date",
    entity=("company_id",),
)

TABLES: Mapping[str, TableSpec] = {
    spec.name: spec
    for spec in (
        PRICES_DAILY,
        FX_DAILY,
        FILINGS_INDEX,
        FUNDAMENTALS_FACTS,
        HOLDCO_NAV,
        HOLDCO_NAV_ITEMS,
        HOLDINGS_STAKE,
        SHARES_OUTSTANDING,
        NEWS_ARTICLES,
        NEWS_TONE_DAILY,
        COST_OF_CAPITAL,
        OBSERVATIONS,
    )
}
"""Every table in the store, by name. A new table is defined above and added here."""


def get_table(name: str) -> TableSpec:
    """Look up a table definition by name."""
    try:
        return TABLES[name]
    except KeyError:
        known = ", ".join(sorted(TABLES))
        raise SchemaError(f"unknown table {name!r}; known tables: {known}") from None
