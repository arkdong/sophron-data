"""The researcher-facing entry point: one call for any table, any company.

    >>> from sophron_data import connect
    >>> data = connect()                               # sophron.yaml + SOPHRON_* variables
    >>> data.tables()                                  # what is stored, and how each table is keyed
    >>> data.entities()                                # the configured companies and their ids
    >>> data.coverage("tencent")                       # what is stored for one company
    >>> data.get("prices_daily", ["prosus", "tencent"], start="2024-01-01")
    >>> data.get("fundamentals_facts", "prosus", concept="ProfitLoss", as_of="2024-07-01")
    >>> data.sql("SELECT * FROM holdco_nav_as_of(DATE '2024-07-01')")

:meth:`DataLayer.get` works the same way for every table: ``entities`` are matched against the
table's entity column (company ids and tickers are translated, so ``"tencent"`` finds Tencent's
prices under ``0700.HK``), ``start``/``end`` filter the table's date column, ``as_of`` keeps only
what had been published by that day, and any other keyword filters a column.

Every result carries the provenance columns (source, source_url, published_at,
published_at_basis, retrieved_at, collector_version, raw_ref). Without ``as_of`` you get the
latest version of every record.
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa

from sophron_data.catalog import Catalog
from sophron_data.config import Settings
from sophron_data.provenance import PROVENANCE_FIELDS
from sophron_data.schemas import COMPANY, TABLES, TICKER, TableSpec, get_table
from sophron_data.storage import Store

DateLike = date | datetime | str
Entities = str | Iterable[str]

_PROVENANCE_DESCRIPTIONS = {
    "source": "Source that produced the row",
    "source_url": "Endpoint, page or document the row came from",
    "published_at": "Date the figure became public (see published_at_basis)",
    "published_at_basis": "How published_at was determined",
    "retrieved_at": "When the collector fetched it (UTC)",
    "collector_version": "Collector and package version that wrote the row",
    "raw_ref": "Raw payload in the store the row was parsed from",
}


class UnknownEntityError(ValueError):
    """An entity matches no configured company or ticker and no row of the table."""


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _iso(value: DateLike) -> str:
    return value.isoformat() if isinstance(value, date | datetime) else str(value)


def _as_list(values: Entities) -> list[str]:
    return [values] if isinstance(values, str) else [str(v) for v in values]


class _Where:
    """Builds a parameterised WHERE clause."""

    def __init__(self) -> None:
        self.clauses: list[str] = []
        self.params: list[Any] = []

    def one_of(self, expression: str, values: Any) -> _Where:
        """``expression = value`` for a scalar, ``IN (...)`` for a list; None adds nothing."""
        if values is None:
            return self
        items = [values] if isinstance(values, str) or not _is_list(values) else list(values)
        if not items:
            self.clauses.append("FALSE")
        elif len(items) == 1:
            self.clauses.append(f"{expression} = ?")
            self.params.append(items[0])
        else:
            self.clauses.append(f"{expression} IN ({', '.join('?' for _ in items)})")
            self.params.extend(items)
        return self

    def between(self, expression: str, start: DateLike | None, end: DateLike | None) -> _Where:
        if start is not None:
            self.clauses.append(f"{expression} >= CAST(? AS DATE)")
            self.params.append(_iso(start))
        if end is not None:
            self.clauses.append(f"{expression} <= CAST(? AS DATE)")
            self.params.append(_iso(end))
        return self

    def sql(self) -> str:
        return f" WHERE {' AND '.join(self.clauses)}" if self.clauses else ""


def _did_you_mean(name: str, candidates: Iterable[str]) -> str:
    by_lower = {c.lower(): c for c in candidates}
    close = difflib.get_close_matches(name.lower(), list(by_lower), n=3, cutoff=0.6)
    return f" Did you mean {', '.join(by_lower[c] for c in close)}?" if close else ""


def _is_list(value: Any) -> bool:
    return isinstance(value, list | tuple | set | frozenset | pd.Series | pd.Index)


def entity_sql(spec: TableSpec) -> str:
    """SQL expression for a table's entity: its column, or ``a || '/' || b`` for pairs."""
    if not spec.entity:
        raise ValueError(f"{spec.name} has no entity column; filter by column instead")
    return " || '/' || ".join(_ident(c) for c in spec.entity)


def date_sql(spec: TableSpec) -> str | None:
    """SQL expression for a table's date column, as a DATE (timestamps are cast)."""
    if spec.date_column is None:
        return None
    column = spec.column(spec.date_column)
    is_stamp = column is not None and pa.types.is_timestamp(column.type)
    name = _ident(spec.date_column)
    return f"CAST({name} AS DATE)" if is_stamp else name


class DataLayer:
    """Read access to the store: :meth:`get` for any table plus discovery helpers and SQL."""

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

    # ------------------------------------------------------------------ any table
    def get(
        self,
        table: str,
        entities: Entities | None = None,
        *,
        start: DateLike | None = None,
        end: DateLike | None = None,
        as_of: DateLike | None = None,
        known_at: DateLike | None = None,
        history: bool = False,
        columns: Sequence[str] | None = None,
        where: str | None = None,
        **filters: Any,
    ) -> pd.DataFrame:
        """Rows of any table, filtered the same way for every table.

        * ``entities`` - what the rows are about: company ids (``"tencent"``) or tickers
          (``"0700.HK"``), translated to the table's entity column (``tables()`` shows it), or
          the column's own values (``"HKD/USD"`` for ``fx_daily``). A name that matches nothing
          raises :class:`UnknownEntityError` with suggestions; a known company without data
          gives an empty frame.
        * ``start``/``end`` - inclusive bounds on the table's date column.
        * ``as_of`` - only what had been published by that day (no look-ahead);
          ``known_at`` - what the store held at that time; ``history`` - every stored version.
        * ``columns`` - return only these columns.
        * ``filters`` - ``column=value`` or ``column=[values]``, e.g. ``concept="Revenues"``;
          None is ignored.
        * ``where`` - an extra SQL condition, e.g. ``"value IS NOT NULL"``.

        Rows are ordered by entity, then the table's key.
        """
        spec = get_table(table)
        relation, params = self._relation(spec, as_of=as_of, known_at=known_at, history=history)
        clause = _Where()
        if entities is not None:
            clause.one_of(entity_sql(spec), self._entity_values(spec, entities))
        if start is not None or end is not None:
            date_expression = date_sql(spec)
            if date_expression is None:
                raise ValueError(f"{spec.name} has no date column; filter with a column instead")
            clause.between(date_expression, start, end)
        for column, value in filters.items():
            self._check_column(spec, column)
            clause.one_of(_ident(column), value)
        if where:
            clause.clauses.append(f"({where})")
        if columns:
            for column in columns:
                self._check_column(spec, column)
            selected = ", ".join(_ident(c) for c in columns)
        else:
            selected = "*"
        order = ", ".join(_ident(c) for c in spec.order_by)
        query = f"SELECT {selected} FROM {relation}{clause.sql()} ORDER BY {order}"
        return self.sql(query, [*params, *clause.params])

    def table(
        self,
        name: str,
        *,
        as_of: DateLike | None = None,
        known_at: DateLike | None = None,
        history: bool = False,
    ) -> pd.DataFrame:
        """A whole table (see :meth:`get`)."""
        return self.get(name, as_of=as_of, known_at=known_at, history=history)

    # ------------------------------------------------------------------ discovery
    def tables(self) -> pd.DataFrame:
        """Every table: what identifies its rows, its date column, stored versions and meaning."""
        return pd.DataFrame(
            [
                {
                    "table": spec.name,
                    "entity": spec.entity_label,
                    "entity_kind": spec.entity_kind,
                    "date_column": spec.date_column,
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

    def entities(self) -> pd.DataFrame:
        """The configured companies with their listings and the identifiers sources use."""
        parents: dict[str, list[str]] = {}
        investors: dict[str, list[str]] = {}
        for holding in self.settings.holdings:
            for investee in holding.investees:
                parents.setdefault(holding.parent, []).append(investee.company)
                investors.setdefault(investee.company, []).append(holding.parent)
        return pd.DataFrame(
            [
                {
                    "company_id": c.id,
                    "name": c.name,
                    "tickers": self.settings.listings(c.id),
                    "cik": c.cik,
                    "sec_ticker": c.sec_ticker,
                    "lei": c.lei,
                    "news_query": c.news_query,
                    "ids": dict(c.ids),
                    "holds": parents.get(c.id, []),
                    "held_by": investors.get(c.id, []),
                }
                for c in self.settings.companies
            ],
            columns=[
                "company_id",
                "name",
                "tickers",
                "cik",
                "sec_ticker",
                "lei",
                "news_query",
                "ids",
                "holds",
                "held_by",
            ],
        )

    def coverage(self, entities: Entities | None = None) -> pd.DataFrame:
        """What is stored, per table and entity: rows (latest versions), first and last date.

        ``entities`` takes company ids or tickers (all tables) and other entity values such as
        ``"HKD/USD"``; ``company_id`` maps listings back to their company.
        """
        requested = None if entities is None else _as_list(entities)
        frames: list[pd.DataFrame] = []
        for spec in TABLES.values():
            if not spec.entity:
                continue
            clause = _Where()
            if requested is not None:
                values = self._entity_values(spec, requested, strict=False)
                clause.one_of(entity_sql(spec), values)
            day = date_sql(spec) or "NULL"
            found = self.sql(
                f'SELECT ? AS "table", {entity_sql(spec)} AS entity, count(*) AS "rows", '
                f"CAST(min({day}) AS DATE) AS first_date, CAST(max({day}) AS DATE) AS last_date "
                f"FROM {spec.name}{clause.sql()} GROUP BY 2",
                [spec.name, *clause.params],
            )
            if not found.empty:
                found["company_id"] = [self._owner(spec, e) for e in found["entity"]]
                frames.append(found)
        columns = ["company_id", "table", "entity", "rows", "first_date", "last_date"]
        frame = (
            pd.concat(frames, ignore_index=True)[columns]
            if frames
            else pd.DataFrame(columns=columns)
        )
        if requested is not None:
            matched = {str(e).lower() for e in frame["entity"]} | {
                str(c) for c in frame["company_id"].dropna()
            }
            missing = [
                name
                for name in requested
                if self.settings.find_company(name) is None and name.lower() not in matched
            ]
            if missing:
                known = [c.id for c in self.settings.companies]
                candidates = [*known, *self.settings.price_tickers()]
                hints = "".join(_did_you_mean(name, candidates) for name in missing)
                raise UnknownEntityError(
                    f"no company, ticker or stored entity called {', '.join(map(repr, missing))}."
                    f"{hints} Configured companies: {', '.join(known) or 'none'}."
                )
        return frame.sort_values(
            ["company_id", "entity", "table"], na_position="last", kind="stable"
        ).reset_index(drop=True)

    # ------------------------------------------------------------------ shortcuts
    def prices(
        self,
        tickers: Entities | None = None,
        *,
        start: DateLike | None = None,
        end: DateLike | None = None,
        as_of: DateLike | None = None,
    ) -> pd.DataFrame:
        """Daily bars (tickers or company ids). ``close`` is split-adjusted; ``adj_close`` also
        dividend-adjusted (and restated after every dividend, so prefer ``close`` and
        ``dividends`` for strict point-in-time work)."""
        return self.get("prices_daily", tickers, start=start, end=end, as_of=as_of)

    def fx(
        self,
        pairs: Entities | None = None,
        *,
        start: DateLike | None = None,
        end: DateLike | None = None,
        as_of: DateLike | None = None,
    ) -> pd.DataFrame:
        """FX closes for ``BASE/QUOTE`` pairs; ``rate`` is QUOTE per one BASE."""
        return self.get("fx_daily", pairs, start=start, end=end, as_of=as_of)

    def filings(
        self,
        company: Entities | None = None,
        *,
        forms: str | Iterable[str] | None = None,
        start: DateLike | None = None,
        end: DateLike | None = None,
        as_of: DateLike | None = None,
    ) -> pd.DataFrame:
        return self.get("filings_index", company, start=start, end=end, as_of=as_of, form=forms)

    def facts(
        self,
        company: Entities | None = None,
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
        return self.get(
            "fundamentals_facts",
            company,
            start=start,
            end=end,
            as_of=as_of,
            where="value IS NOT NULL" if numeric_only else None,
            concept=concepts,
            taxonomy=taxonomy,
        )

    def nav(
        self,
        parent: Entities | None = None,
        *,
        source: str | Iterable[str] | None = None,
        start: DateLike | None = None,
        end: DateLike | None = None,
        as_of: DateLike | None = None,
    ) -> pd.DataFrame:
        """Holding-company NAV statements, one row per valuation date and source."""
        return self.get("holdco_nav", parent, start=start, end=end, as_of=as_of, source=source)

    def nav_items(
        self,
        parent: Entities | None = None,
        *,
        on: DateLike | None = None,
        category: str | Iterable[str] | None = None,
        source: str | Iterable[str] | None = None,
        start: DateLike | None = None,
        end: DateLike | None = None,
        as_of: DateLike | None = None,
    ) -> pd.DataFrame:
        """Every line of the NAV statements (``on``: one valuation date)."""
        return self.get(
            "holdco_nav_items",
            parent,
            start=on or start,
            end=on or end,
            as_of=as_of,
            category=category,
            source=source,
        )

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
        found = self.settings.find_company(investee)
        return self.get(
            "holdings_stake",
            parent,
            start=start,
            end=end,
            as_of=as_of,
            investee_id=found[0].id if found else investee,
            method=method,
        )

    def news(
        self,
        company: Entities | None = None,
        *,
        start: DateLike | None = None,
        end: DateLike | None = None,
    ) -> pd.DataFrame:
        return self.get("news_articles", company, start=start, end=end)

    def tone(
        self,
        company: Entities | None = None,
        *,
        start: DateLike | None = None,
        end: DateLike | None = None,
    ) -> pd.DataFrame:
        return self.get("news_tone_daily", company, start=start, end=end)

    def cost_of_capital(
        self,
        *,
        region: str | None = None,
        industry: str | None = None,
        metric: str | Iterable[str] | None = None,
        year: int | None = None,
    ) -> pd.DataFrame:
        """Damodaran industry averages; ``industry`` matches case-insensitively as a substring."""
        frame = self.get("cost_of_capital", region=region, metric=metric, dataset_year=year)
        if industry:
            matches = frame["industry"].str.contains(industry, case=False, regex=False)
            frame = frame[matches].reset_index(drop=True)
        return frame

    def observations(
        self,
        company: Entities | None = None,
        *,
        metric: str | Iterable[str] | None = None,
        start: DateLike | None = None,
        end: DateLike | None = None,
        as_of: DateLike | None = None,
    ) -> pd.DataFrame:
        """Values per company and date without a table of their own (``metric`` names them)."""
        return self.get("observations", company, start=start, end=end, as_of=as_of, metric=metric)

    # ------------------------------------------------------------------ internals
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

    def _check_column(self, spec: TableSpec, column: str) -> None:
        if not spec.has_column(column) or column == "row_hash":
            raise ValueError(
                f"{spec.name} has no column {column!r}; columns: {', '.join(spec.column_names)}"
            )

    def _entity_values(
        self, spec: TableSpec, entities: Entities, *, strict: bool = True
    ) -> list[str]:
        """Translate company ids and tickers into values of the table's entity column."""
        values: list[str] = []
        unknown: list[str] = []
        for name in _as_list(entities):
            resolved = self._resolve(spec, name)
            if resolved is None:
                unknown.append(name)
            else:
                values.extend(resolved)
        if unknown:
            stored = self._stored_entities(spec)
            by_lower = {value.lower(): value for value in stored}
            for name in unknown:
                if name in stored:
                    values.append(name)
                elif name.lower() in by_lower:
                    values.append(by_lower[name.lower()])
                elif strict:
                    raise self._unknown(spec, name, stored)
                else:
                    values.append(name)
        return list(dict.fromkeys(values))

    def _resolve(self, spec: TableSpec, name: str) -> list[str] | None:
        """Values of the entity column for ``name``, or None when the configuration does not
        know it (it may still be a value stored in the table)."""
        found = self.settings.find_company(name)
        if spec.entity_kind == COMPANY:
            return [found[0].id] if found else None
        if spec.entity_kind == TICKER:
            if found is None:
                return None
            company, matched = found
            listings = self.settings.listings(company.id)
            return [matched] if matched in listings else listings
        if spec.entity_kind == "fx_pair" and name.upper() in self.settings.prices.fx_pairs:
            return [name.upper()]
        return None

    def _stored_entities(self, spec: TableSpec) -> set[str]:
        frame = self.sql(f"SELECT DISTINCT {entity_sql(spec)} AS entity FROM {spec.name}_history")
        return {str(value) for value in frame["entity"].dropna()}

    def _unknown(self, spec: TableSpec, name: str, stored: set[str]) -> UnknownEntityError:
        known = [c.id for c in self.settings.companies]
        if spec.entity_kind == TICKER:
            known += self.settings.price_tickers()
        candidates = list(dict.fromkeys([*known, *sorted(stored)]))
        hint = _did_you_mean(name, candidates)
        shown = ", ".join(candidates[:15]) + (", ..." if len(candidates) > 15 else "")
        return UnknownEntityError(
            f"{name!r} matches no configured company or ticker and no {spec.entity_label} "
            f"stored in {spec.name}.{hint} Known: {shown or 'nothing yet'}."
        )

    def _owner(self, spec: TableSpec, entity: Any) -> str | None:
        """The company id behind an entity value (a ticker's company), if any."""
        if spec.entity_kind == COMPANY:
            return str(entity)
        if spec.entity_kind == TICKER:
            found = self.settings.find_company(str(entity))
            return found[0].id if found else None
        return None


def connect(config: str | Path | None = None, *, root: str | None = None) -> DataLayer:
    """Open the data layer: ``connect()`` reads ``sophron.yaml``/``$SOPHRON_CONFIG``."""
    return DataLayer.open(config, root=root)
