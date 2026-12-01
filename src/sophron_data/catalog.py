"""DuckDB views over the store, with point-in-time helpers.

For every table ``t`` the catalog defines:

* ``t_history`` - every stored version of every record;
* ``t`` - the latest version of each record (newest ``retrieved_at``, then ``published_at``);
* ``t_as_of(day)`` - per point-in-time key, the newest version *published* on or before ``day``:
  what a researcher could have known that day, without look-ahead;
* ``t_known_at(timestamp)`` - the latest version of each record *retrieved* by ``timestamp``:
  what this store contained at that moment.

The tables are Arrow datasets over the store's Parquet files, so the catalog works the same on a
local folder, S3, GCS or an in-memory store. Call :meth:`Catalog.refresh` to see files written
after it was opened.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from sophron_data.schemas import TABLES, TableSpec
from sophron_data.storage import Store


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def latest_sql(spec: TableSpec, source: str) -> str:
    key = ", ".join(_ident(c) for c in spec.key)
    return (
        f"SELECT * EXCLUDE (row_hash) FROM {source} QUALIFY row_number() OVER "
        f"(PARTITION BY {key} ORDER BY retrieved_at DESC, published_at DESC) = 1"
    )


def as_of_sql(spec: TableSpec, source: str, day: str) -> str:
    key = ", ".join(_ident(c) for c in spec.point_in_time_key)
    return (
        f"SELECT * EXCLUDE (row_hash) FROM {source} WHERE published_at <= CAST({day} AS DATE) "
        f"QUALIFY row_number() OVER (PARTITION BY {key} "
        "ORDER BY published_at DESC, retrieved_at DESC) = 1"
    )


def known_at_sql(spec: TableSpec, source: str, timestamp: str) -> str:
    key = ", ".join(_ident(c) for c in spec.key)
    return (
        f"SELECT * EXCLUDE (row_hash) FROM {source} "
        f"WHERE retrieved_at <= CAST({timestamp} AS TIMESTAMPTZ) "
        f"QUALIFY row_number() OVER (PARTITION BY {key} "
        "ORDER BY retrieved_at DESC, published_at DESC) = 1"
    )


class Catalog:
    """A DuckDB connection with the store's tables, latest views and point-in-time macros."""

    def __init__(self, store: Store, connection: duckdb.DuckDBPyConnection | None = None) -> None:
        self.store = store
        self.connection = connection or duckdb.connect()
        self.connection.execute("SET TimeZone = 'UTC'")
        self.refresh()

    def refresh(self) -> None:
        """Register the store's current files (picks up rows written since the last refresh)."""
        for spec in TABLES.values():
            history = f"{spec.name}_history"
            dataset = self.store.dataset(spec)
            self.connection.register(
                history, dataset if dataset is not None else spec.empty_table()
            )
            self._define(spec, history)

    def _define(self, spec: TableSpec, history: str) -> None:
        name = spec.name
        con = self.connection
        con.execute(f"CREATE OR REPLACE VIEW {name} AS {latest_sql(spec, history)}")
        con.execute(
            f"CREATE OR REPLACE MACRO {name}_as_of(day) AS TABLE {as_of_sql(spec, history, 'day')}"
        )
        con.execute(
            f"CREATE OR REPLACE MACRO {name}_known_at(ts) AS TABLE "
            f"{known_at_sql(spec, history, 'ts')}"
        )

    def sql(self, query: str, params: Sequence[Any] | None = None) -> pd.DataFrame:
        """Run a query and return the result as a DataFrame."""
        frame: pd.DataFrame = self.connection.execute(query, list(params or [])).df()
        return frame

    def export_duckdb(self, path: str | Path, *, history: bool = True) -> Path:
        """Copy the tables into a standalone DuckDB file (latest views as tables, plus the full
        history and the ``_as_of``/``_known_at`` macros when ``history`` is true)."""
        target = Path(path)
        target.unlink(missing_ok=True)
        literal = str(target).replace("'", "''")
        self.connection.execute(f"ATTACH '{literal}' AS sophron_export")
        try:
            for spec in TABLES.values():
                self.connection.execute(
                    f"CREATE TABLE sophron_export.{spec.name} AS SELECT * FROM {spec.name}"
                )
                if history:
                    self.connection.execute(
                        f"CREATE TABLE sophron_export.{spec.name}_history AS "
                        f"SELECT * FROM {spec.name}_history"
                    )
        finally:
            self.connection.execute("DETACH sophron_export")
        if history:
            with duckdb.connect(str(target)) as exported:
                for spec in TABLES.values():
                    source = f"{spec.name}_history"
                    exported.execute(
                        f"CREATE MACRO {spec.name}_as_of(day) AS TABLE "
                        f"{as_of_sql(spec, source, 'day')}"
                    )
                    exported.execute(
                        f"CREATE MACRO {spec.name}_known_at(ts) AS TABLE "
                        f"{known_at_sql(spec, source, 'ts')}"
                    )
        return target

    def close(self) -> None:
        self.connection.close()
