"""Shared plumbing for collectors: the run context, results and the collector interface."""

from __future__ import annotations

import abc
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import ClassVar

import pandas as pd

from sophron_data import __version__
from sophron_data.config import Settings
from sophron_data.http import HttpClient
from sophron_data.schemas import TableSpec
from sophron_data.storage import AppendResult, RawObject, Store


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


class Collector(abc.ABC):
    """A data source that writes rows into one or more tables."""

    name: ClassVar[str]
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
    def run(self, ctx: RunContext, *, full: bool = False) -> CollectorResult:
        """Collect new data. ``full`` re-fetches history instead of an incremental update."""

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
        """Record a failure for one item (company, file, ...) and keep going with the rest."""
        message = f"{item}: {type(exc).__name__}: {exc}"
        self.log.error("%s failed: %s", self.name, message, exc_info=exc)
        if self.supplementary:
            result.warnings.append(message)
        else:
            result.errors.append(message)
