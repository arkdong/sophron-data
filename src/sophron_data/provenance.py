"""Provenance carried by every row in the data layer.

Every table stores, next to its own columns:

* ``source`` - which source produced the row (``sec_edgar``, ``yfinance``, ``manual``, ...).
* ``source_url`` - the exact endpoint, page or document the row came from.
* ``published_at`` - the calendar date (UTC) on which the figure became public.
* ``published_at_basis`` - how ``published_at`` was determined (see :class:`PublishedBasis`).
* ``retrieved_at`` - when the collector fetched it (UTC timestamp).
* ``collector_version`` - collector name and package version that wrote the row.
* ``raw_ref`` - path, inside the store, of the untouched raw payload the row was parsed from.
* ``row_hash`` - content hash used to append only rows that are new or changed.

``published_at`` is what point-in-time (no look-ahead) queries filter on, so the basis matters:
some sources give an exact publication date, others only an upper bound.
"""

from __future__ import annotations

import enum
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any

import pyarrow as pa


class PublishedBasis(enum.StrEnum):
    """How a row's ``published_at`` date was determined."""

    FILING_DATE = "filing_date"
    """Date the filing was accepted by the regulator (EDGAR ``filed``)."""

    REPOSITORY_ADDED = "repository_added"
    """Date the filing entered filings.xbrl.org; an upper bound on publication."""

    TRADE_DATE = "trade_date"
    """Market data: the trading day the price belongs to."""

    STATED = "stated"
    """The 'as at' date printed on the source page or document itself."""

    DOCUMENT_DATE = "document_date"
    """Publication date of a report or announcement, entered during manual backfill."""

    ARCHIVE_CAPTURE = "archive_capture"
    """Internet Archive capture time; an upper bound on publication."""

    FIRST_SEEN = "first_seen"
    """First time a collector saw the figure; an upper bound on publication."""

    HTTP_LAST_MODIFIED = "http_last_modified"
    """``Last-Modified`` header of the downloaded file."""

    ARTICLE_SEEN = "article_seen"
    """Time GDELT first saw the article."""

    DERIVED = "derived"
    """Computed by this package from inputs that were all public on that date."""


PROVENANCE_FIELDS: tuple[pa.Field, ...] = (
    pa.field("source", pa.string(), nullable=False),
    pa.field("source_url", pa.string(), nullable=True),
    pa.field("published_at", pa.date32(), nullable=False),
    pa.field("published_at_basis", pa.string(), nullable=False),
    pa.field("retrieved_at", pa.timestamp("us", tz="UTC"), nullable=False),
    pa.field("collector_version", pa.string(), nullable=False),
    pa.field("raw_ref", pa.string(), nullable=True),
)
"""Provenance columns appended to every table schema, in this order."""

ROW_HASH_FIELD = pa.field("row_hash", pa.string(), nullable=False)

PROVENANCE_COLUMNS: tuple[str, ...] = tuple(f.name for f in PROVENANCE_FIELDS)

HASH_EXCLUDED_COLUMNS: frozenset[str] = frozenset(
    {"source_url", "retrieved_at", "collector_version", "raw_ref", "row_hash"}
)
"""Columns that do not make a row 'different': re-fetching identical data is not a new version."""


@dataclass(frozen=True, slots=True)
class Provenance:
    """Provenance shared by a batch of rows parsed from one payload."""

    source: str
    source_url: str | None
    published_at: date
    published_at_basis: PublishedBasis
    retrieved_at: datetime
    collector_version: str
    raw_ref: str | None = None

    def columns(self) -> dict[str, Any]:
        """Return the provenance as a column-name -> value mapping."""
        values = asdict(self)
        values["published_at_basis"] = str(self.published_at_basis)
        return values
