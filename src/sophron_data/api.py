"""The researcher-facing entry point.

    >>> from sophron_data import connect
    >>> data = connect()                               # sophron.yaml + SOPHRON_* variables
    >>> data.prices(["PRX.AS", "0700.HK"], start="2024-01-01")
    >>> data.nav("prosus")                             # NAV history from every source
    >>> data.stake("prosus", "tencent")                # daily stake value and % owned
    >>> data.facts("prosus", concepts=["ProfitLoss"], as_of="2024-07-01")
    >>> data.sql("SELECT * FROM holdco_nav_as_of(DATE '2024-07-01')")

Every result carries the provenance columns (source, source_url, published_at,
published_at_basis, retrieved_at, collector_version, raw_ref). Pass ``as_of`` to see only what
had been published on that day; without it you get the latest version of every record.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from sophron_data.catalog import Catalog
from sophron_data.config import Settings
from sophron_data.provenance import PROVENANCE_FIELDS
from sophron_data.schemas import (
    COST_OF_CAPITAL,
    FILINGS_INDEX,
    FUNDAMENTALS_FACTS,
    FX_DAILY,
    HOLDCO_NAV,
    HOLDCO_NAV_ITEMS,
    HOLDINGS_STAKE,
    NEWS_ARTICLES,
    NEWS_TONE_DAILY,
    PRICES_DAILY,
    TABLES,
    TableSpec,
    get_table,
)
from sophron_data.storage import Store

DateLike = date | datetime | str

_PROVENANCE_DESCRIPTIONS = {
    "source": "Source that produced the row",
    "source_url": "Endpoint, page or document the row came from",
    "published_at": "Date the figure became public (see published_at_basis)",
    "published_at_basis": "How published_at was determined",
    "retrieved_at": "When the collector fetched it (UTC)",
    "collector_version": "Collector and package version that wrote the row",
    "raw_ref": "Raw payload in the store the row was parsed from",
}


class _Where:
    """Builds a parameterised WHERE clause."""

    def __init__(self) -> None:
        self.clauses: list[str] = []
        self.params: list[Any] = []

    def equals(self, column: str, value: Any) -> _Where:
        if value is not None:
            self.clauses.append(f"{column} = ?")
            self.params.append(value)
        return self

    def one_of(self, column: str, values: str | Iterable[Any] | None) -> _Where:
        if values is None:
            return self
        items = [values] if isinstance(values, str) else list(values)
        if items:
            self.clauses.append(f"{column} IN ({', '.join('?' for _ in items)})")
            self.params.extend(items)
        return self

    def between(self, column: str, start: DateLike | None, end: DateLike | None) -> _Where:
        if start is not None:
            self.clauses.append(f"{column} >= CAST(? AS DATE)")
            self.params.append(_iso(start))
        if end is not None:
            self.clauses.append(f"{column} <= CAST(? AS DATE)")
            self.params.append(_iso(end))
        return self

    def sql(self) -> str:
        return f" WHERE {' AND '.join(self.clauses)}" if self.clauses else ""


def _iso(value: DateLike) -> str:
    return value.isoformat() if isinstance(value, date | datetime) else str(value)


class DataLayer:
    """Read access to the store: typed helpers per table plus plain SQL."""

    def __init__(self, settings: Settings | None = None, store: Store | None = None) -> None:
        self.settings = settings or Settings.load()
        self.store = store or Store.from_settings(self.settings)
        self.catalog = Catalog(self.store)

    @classmethod
    def open(cls, config: str | Path | None = None, *, root: str | None = None) -> DataLayer:
        """Load ``config`` (default: ``$SOPHRON_CONFIG`` or ``./sophron.yaml``); ``root``
        overrides the storage location."""
        settings = Settings.load(config)
        if root is not None:
            storage = settings.storage.model_copy(update={"root": root})
            settings = settings.model_copy(update={"storage": storage})
        return cls(settings)

    def refresh(self) -> None:
        """See rows written by collectors since this object was created."""
        self.catalog.refresh()

    def sql(self, query: str, params: Sequence[Any] | None = None) -> pd.DataFrame:
        """Any DuckDB query over the tables, views and ``*_as_of``/``*_known_at`` macros."""
        return self.catalog.sql(query, params)

    # ---------------------------------------------------------------- generic access
    def table(
        self,
        name: str,
        *,
        as_of: DateLike | None = None,
        known_at: DateLike | None = None,
        history: bool = False,
    ) -> pd.DataFrame:
        """A whole table: latest versions (default), as published on ``as_of``, as stored at
        ``known_at``, or every version (``history=True``)."""
        spec = get_table(name)
        relation, params = self._relation(spec, as_of=as_of, known_at=known_at, history=history)
        return self.sql(f"SELECT * FROM {relation}", params)

    def tables(self) -> pd.DataFrame:
        """Every table with its description and number of stored versions."""
        return pd.DataFrame(
            [
                {
                    "table": spec.name,
                    "rows_stored": self.store.count_rows(spec),
                    "key": ", ".join(spec.key),
                    "description": spec.description,
                }
                for spec in TABLES.values()
            ]
        )

    def describe(self, name: str) -> pd.DataFrame:
        """Columns of a table: type, nullability and meaning."""
        spec = get_table(name)
        rows = [
            {
                "column": c.name,
                "type": str(c.type),
                "nullable": c.nullable,
                "in_key": c.name in spec.key,
                "description": c.description,
            }
            for c in spec.columns
        ]
        rows += [
            {
                "column": f.name,
                "type": str(f.type),
                "nullable": f.nullable,
                "in_key": f.name in spec.key,
                "description": _PROVENANCE_DESCRIPTIONS.get(f.name, ""),
            }
            for f in PROVENANCE_FIELDS
        ]
        return pd.DataFrame(rows)

    # ---------------------------------------------------------------- typed helpers
    def prices(
        self,
        tickers: str | Iterable[str] | None = None,
        *,
        start: DateLike | None = None,
        end: DateLike | None = None,
        as_of: DateLike | None = None,
    ) -> pd.DataFrame:
        """Daily bars. ``close`` is split-adjusted; ``adj_close`` also dividend-adjusted (and
        restated after every dividend, so prefer ``close`` and ``dividends`` for strict
        point-in-time work)."""
        where = _Where().one_of("ticker", tickers).between("date", start, end)
        return self._select(PRICES_DAILY, where, ["ticker", "date"], as_of=as_of)

    def fx(
        self,
        pairs: str | Iterable[str] | None = None,
        *,
        start: DateLike | None = None,
        end: DateLike | None = None,
        as_of: DateLike | None = None,
    ) -> pd.DataFrame:
        """FX closes for ``BASE/QUOTE`` pairs; ``rate`` is QUOTE per one BASE."""
        where = _Where().between("date", start, end)
        if pairs is not None:
            names = [pairs] if isinstance(pairs, str) else list(pairs)
            where.one_of("base || '/' || quote", names)
        return self._select(FX_DAILY, where, ["base", "quote", "date"], as_of=as_of)

    def filings(
        self,
        company: str | None = None,
        *,
        forms: str | Iterable[str] | None = None,
        start: DateLike | None = None,
        end: DateLike | None = None,
        as_of: DateLike | None = None,
    ) -> pd.DataFrame:
        where = (
            _Where()
            .equals("company_id", company)
            .one_of("form", forms)
            .between("filing_date", start, end)
        )
        return self._select(FILINGS_INDEX, where, ["company_id", "filing_date"], as_of=as_of)

    def facts(
        self,
        company: str | None = None,
        *,
        concepts: str | Iterable[str] | None = None,
        taxonomy: str | None = None,
        start: DateLike | None = None,
        end: DateLike | None = None,
        as_of: DateLike | None = None,
        numeric_only: bool = False,
    ) -> pd.DataFrame:
        """XBRL facts; ``start``/``end`` filter on ``period_end``. With ``as_of``, each fact
        (concept, period, unit, dimensions) appears once, as last reported by that day."""
        where = (
            _Where()
            .equals("company_id", company)
            .one_of("concept", concepts)
            .equals("taxonomy", taxonomy)
            .between("period_end", start, end)
        )
        if numeric_only:
            where.clauses.append("value IS NOT NULL")
        order = ["company_id", "concept", "period_end", "published_at"]
        return self._select(FUNDAMENTALS_FACTS, where, order, as_of=as_of)

    def nav(
        self,
        parent: str | None = None,
        *,
        source: str | Iterable[str] | None = None,
        start: DateLike | None = None,
        end: DateLike | None = None,
        as_of: DateLike | None = None,
    ) -> pd.DataFrame:
        """Holding-company NAV statements, one row per valuation date and source."""
        where = (
            _Where()
            .equals("parent_id", parent)
            .one_of("source", source)
            .between("as_of_date", start, end)
        )
        return self._select(HOLDCO_NAV, where, ["parent_id", "as_of_date", "source"], as_of=as_of)

    def nav_items(
        self,
        parent: str | None = None,
        *,
        on: DateLike | None = None,
        category: str | Iterable[str] | None = None,
        source: str | Iterable[str] | None = None,
        start: DateLike | None = None,
        end: DateLike | None = None,
        as_of: DateLike | None = None,
    ) -> pd.DataFrame:
        """Every line of the NAV statements (``on``: one valuation date)."""
        where = (
            _Where()
            .equals("parent_id", parent)
            .one_of("category", category)
            .one_of("source", source)
            .between("as_of_date", on or start, on or end)
        )
        order = ["parent_id", "as_of_date", "source", "category", "segment", "item"]
        return self._select(HOLDCO_NAV_ITEMS, where, order, as_of=as_of)

    def stake(
        self,
        parent: str,
        investee: str,
        *,
        method: str | Iterable[str] | None = "computed",
        start: DateLike | None = None,
        end: DateLike | None = None,
        as_of: DateLike | None = None,
    ) -> pd.DataFrame:
        """The parent's stake in an investee: ``computed`` (daily, the default), ``published``
        (NAV reports) or ``reported`` (hand-entered); ``method=None`` returns all three."""
        where = (
            _Where()
            .equals("parent_id", parent)
            .equals("investee_id", investee)
            .one_of("method", method)
            .between("as_of_date", start, end)
        )
        return self._select(HOLDINGS_STAKE, where, ["as_of_date", "method", "source"], as_of=as_of)

    def news(
        self,
        company: str | None = None,
        *,
        start: DateLike | None = None,
        end: DateLike | None = None,
    ) -> pd.DataFrame:
        where = _Where().equals("company_id", company).between("CAST(seen_at AS DATE)", start, end)
        return self._select(NEWS_ARTICLES, where, ["company_id", "seen_at"])

    def tone(
        self,
        company: str | None = None,
        *,
        start: DateLike | None = None,
        end: DateLike | None = None,
    ) -> pd.DataFrame:
        where = _Where().equals("company_id", company).between("date", start, end)
        return self._select(NEWS_TONE_DAILY, where, ["company_id", "date"])

    def cost_of_capital(
        self,
        *,
        region: str | None = None,
        industry: str | None = None,
        metric: str | Iterable[str] | None = None,
        year: int | None = None,
    ) -> pd.DataFrame:
        """Damodaran industry averages; ``industry`` matches case-insensitively as a substring."""
        where = (
            _Where().equals("region", region).one_of("metric", metric).equals("dataset_year", year)
        )
        if industry:
            where.clauses.append("industry ILIKE ?")
            where.params.append(f"%{industry}%")
        order = ["dataset_year", "region", "industry", "metric"]
        return self._select(COST_OF_CAPITAL, where, order)

    # ---------------------------------------------------------------- internals
    def _relation(
        self,
        spec: TableSpec,
        *,
        as_of: DateLike | None = None,
        known_at: DateLike | None = None,
        history: bool = False,
    ) -> tuple[str, list[Any]]:
        if sum([as_of is not None, known_at is not None, history]) > 1:
            raise ValueError("use only one of as_of, known_at and history")
        if as_of is not None:
            return f"{spec.name}_as_of(?)", [_iso(as_of)]
        if known_at is not None:
            return f"{spec.name}_known_at(?)", [_iso(known_at)]
        if history:
            return f"(SELECT * EXCLUDE (row_hash) FROM {spec.name}_history)", []
        return spec.name, []

    def _select(
        self,
        spec: TableSpec,
        where: _Where,
        order_by: Sequence[str],
        *,
        as_of: DateLike | None = None,
    ) -> pd.DataFrame:
        relation, params = self._relation(spec, as_of=as_of)
        query = f"SELECT * FROM {relation}{where.sql()} ORDER BY {', '.join(order_by)}"
        return self.sql(query, [*params, *where.params])


def connect(config: str | Path | None = None, *, root: str | None = None) -> DataLayer:
    """Open the data layer: ``connect()`` reads ``sophron.yaml``/``$SOPHRON_CONFIG``."""
    return DataLayer.open(config, root=root)
