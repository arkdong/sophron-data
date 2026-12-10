"""The source (collector) interface, the run context and run results.

Every source has the same shape (see :class:`Collector`): it names the tables it writes and the
jobs that run it, lists its *targets* from the configuration (companies with an LEI, price
symbols, FX pairs, holdings, ...) and *collects* one target at a time: fetch, archive the raw
payload, parse into rows with provenance, write. The base class runs the loop, so one failing
target never stops the others.
"""

from __future__ import annotations

import abc
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import ClassVar, Generic, TypeVar

import pandas as pd

from sophron_data import __version__
from sophron_data.config import Settings
from sophron_data.http import HttpClient
from sophron_data.schemas import TableSpec
from sophron_data.storage import AppendResult, RawObject, Store

T = TypeVar("T")


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class RunContext:
    """Everything a collector needs for one run."""

    settings: Settings
    store: Store
    http: HttpClient
    run_id: str
    clock: Callable[[], datetime] = utc_now

    def now(self) -> datetime:
        return self.clock()

    def save_raw(
        self, *, source: str, dataset: str, key: str, payload: bytes, extension: str
    ) -> tuple[RawObject, datetime]:
        """Save a raw payload and return it with the retrieval time to stamp rows with."""
        retrieved_at = self.now()
        raw = self.store.save_raw(
            source=source,
            dataset=dataset,
            key=key,
            payload=payload,
            extension=extension,
            retrieved_at=retrieved_at,
        )
        return raw, retrieved_at


@dataclass
class CollectorResult:
    """Outcome of one collector run: rows written per table, warnings and errors."""

    collector: str
    written: dict[str, int] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    supplementary: bool = False

    @property
    def ok(self) -> bool:
        return not self.errors

    def record(self, result: AppendResult) -> None:
        self.written[result.table] = self.written.get(result.table, 0) + result.written
        self.skipped[result.table] = self.skipped.get(result.table, 0) + result.skipped

    def merge(self, other: CollectorResult) -> None:
        for table, count in other.written.items():
            self.written[table] = self.written.get(table, 0) + count
        for table, count in other.skipped.items():
            self.skipped[table] = self.skipped.get(table, 0) + count
        self.warnings.extend(other.warnings)
        self.errors.extend(other.errors)


class Collector(abc.ABC, Generic[T]):
    """A source adapter: collects each of its targets and writes rows into tables.

    A source declares:

    * ``name`` - the step name used by ``sophron-data run`` and in run records;
    * ``tables`` - the tables it writes;
    * ``jobs`` - the scheduled jobs that run it (``daily``, ``weekly``; none = on demand only);
    * ``requires`` - the configuration it collects for, shown when there is nothing to collect;
    * ``supplementary`` - failures are warnings, not errors (rate-limited, best-effort sources);

    and implements :meth:`targets` and :meth:`collect`. Register the class in
    :data:`sophron_data.runner.SOURCES`.
    """

    name: ClassVar[str]
    tables: ClassVar[tuple[TableSpec, ...]] = ()
    jobs: ClassVar[tuple[str, ...]] = ()
    requires: ClassVar[str] = "targets"
    supplementary: ClassVar[bool] = False
    """Failures of supplementary sources are reported as warnings, not errors."""

    def __init__(self) -> None:
        self.log = logging.getLogger(f"sophron_data.collectors.{self.name}")

    @property
    def version(self) -> str:
        return f"{self.name}/{__version__}"

    def new_result(self) -> CollectorResult:
        return CollectorResult(self.name, supplementary=self.supplementary)

    @abc.abstractmethod
    def targets(self, ctx: RunContext) -> Iterable[T]:
        """What to collect for, from the configuration (companies, symbols, pairs, ...)."""

    @abc.abstractmethod
    def collect(self, ctx: RunContext, result: CollectorResult, target: T, *, full: bool) -> None:
        """Collect one target: fetch, archive the raw payload, parse and :meth:`write` rows.

        ``full`` re-fetches the whole history instead of an incremental update. Raise on
        failure; :meth:`run` records the error and carries on with the next target.
        """

    def label(self, target: T) -> str:
        """How a target is named in warnings and errors."""
        return str(target)

    def run(self, ctx: RunContext, *, full: bool = False) -> CollectorResult:
        """Collect every target; a failing target is recorded and the others still run."""
        result = self.new_result()
        targets = list(self.targets(ctx))
        if not targets:
            result.warnings.append(f"nothing to collect: no {self.requires} configured")
            return result
        for target in targets:
            try:
                self.collect(ctx, result, target, full=full)
            except Exception as exc:  # one target failing must not stop the others
                self.fail(result, self.label(target), exc)
        return result

    def write(
        self, ctx: RunContext, result: CollectorResult, spec: TableSpec, frame: pd.DataFrame
    ) -> AppendResult:
        appended = ctx.store.append(spec, frame)
        result.record(appended)
        if appended.written:
            self.log.info(
                "%s: +%d rows (%d unchanged)", spec.name, appended.written, appended.skipped
            )
        return appended

    def fail(self, result: CollectorResult, item: str, exc: BaseException) -> None:
        """Record a failure for one item (company, file, ...); a supplementary source records
        it as a warning."""
        message = f"{item}: {type(exc).__name__}: {exc}"
        self.log.error("%s failed: %s", self.name, message, exc_info=exc)
        if self.supplementary:
            result.warnings.append(message)
        else:
            result.errors.append(message)
