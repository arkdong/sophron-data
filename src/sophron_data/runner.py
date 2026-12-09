"""Running sources: the registry, the scheduled jobs and the run record.

:data:`SOURCES` lists every source once, in run order. The jobs are derived from it: a source
runs in every job named in its ``jobs`` attribute (``daily``, ``weekly``), and ``all`` runs every
scheduled source. A source that reads another's output (``stakes`` reads prices, FX and NAV
rows) is listed after it.

Each run writes ``runs/<YYYY-mm-dd>/<run id>.json`` (rows written, warnings, errors per collector)
and ``state/last_run_<job>.json``, which the checks read.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sophron_data.collectors.base import Collector, CollectorResult, RunContext, utc_now
from sophron_data.collectors.damodaran import DamodaranCollector
from sophron_data.collectors.edgar import EdgarCollector
from sophron_data.collectors.esef import EsefCollector
from sophron_data.collectors.gdelt import GdeltCollector
from sophron_data.collectors.prices import FxCollector, PricesCollector, SharesOutstandingCollector
from sophron_data.config import ConfigError, Settings
from sophron_data.http import HttpClient
from sophron_data.ownership.manual import ManualCollector
from sophron_data.ownership.nav_page import NavPageCollector
from sophron_data.ownership.quarterly import QuarterlyNavCollector
from sophron_data.ownership.stakes import StakesCollector
from sophron_data.ownership.wayback import WaybackNavCollector
from sophron_data.storage import Store

log = logging.getLogger(__name__)

SOURCES: tuple[type[Collector[Any]], ...] = (
    PricesCollector,
    FxCollector,
    SharesOutstandingCollector,
    NavPageCollector,
    QuarterlyNavCollector,
    EdgarCollector,
    EsefCollector,
    DamodaranCollector,
    ManualCollector,
    StakesCollector,
    GdeltCollector,
    WaybackNavCollector,
)
"""Every source, in run order: a source that reads another source's rows comes after it."""

SCHEDULED_JOBS: tuple[str, ...] = ("daily", "weekly")

COLLECTORS: Mapping[str, Callable[[], Collector[Any]]] = {cls.name: cls for cls in SOURCES}
"""Every source by name."""

JOBS: Mapping[str, tuple[str, ...]] = {
    **{job: tuple(cls.name for cls in SOURCES if job in cls.jobs) for job in SCHEDULED_JOBS},
    "all": tuple(cls.name for cls in SOURCES if cls.jobs),
}
"""Sources run by each job, in order."""


def describe_sources() -> list[dict[str, Any]]:
    """Every source: the jobs that run it, the tables it writes and what it collects for."""
    return [
        {
            "source": cls.name,
            "jobs": ", ".join(cls.jobs) or "on demand",
            "tables": ", ".join(spec.name for spec in cls.tables),
            "collects for": cls.requires,
            "supplementary": cls.supplementary,
        }
        for cls in SOURCES
    ]


@dataclass
class RunReport:
    run_id: str
    job: str
    started_at: datetime
    finished_at: datetime | None = None
    full: bool = False
    results: list[CollectorResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """False when a core (non-supplementary) collector recorded an error."""
        return all(r.ok for r in self.results)

    @property
    def written(self) -> int:
        return sum(sum(r.written.values()) for r in self.results)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "job": self.job,
            "full": self.full,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "ok": self.ok,
            "collectors": [
                {
                    "name": r.collector,
                    "ok": r.ok,
                    "supplementary": r.supplementary,
                    "written": r.written,
                    "skipped": r.skipped,
                    "warnings": r.warnings,
                    "errors": r.errors,
                }
                for r in self.results
            ],
        }


def resolve(names: Sequence[str]) -> list[str]:
    """Expand job names into collector names (keeping order, without repeats)."""
    resolved: list[str] = []
    for name in names:
        expanded = JOBS.get(name, (name,))
        for collector in expanded:
            if collector not in COLLECTORS:
                known = ", ".join([*JOBS, *COLLECTORS])
                raise ConfigError(f"unknown job or collector {collector!r}; known: {known}")
            if collector not in resolved:
                resolved.append(collector)
    return resolved


def run(
    settings: Settings,
    names: Sequence[str],
    *,
    full: bool = False,
    store: Store | None = None,
    http: HttpClient | None = None,
    collectors: Mapping[str, Collector[Any]] | None = None,
    clock: Callable[[], datetime] = utc_now,
    job: str | None = None,
) -> RunReport:
    """Run collectors (or jobs) in order and record the outcome in the store.

    ``collectors`` replaces registry entries by name (tests use it to inject fakes).
    """
    ordered = resolve(names)
    store = store or Store.from_settings(settings)
    started = clock()
    report = RunReport(
        run_id=f"{started:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}",
        job=job or "+".join(names),
        started_at=started,
        full=full,
    )
    owned_http = http is None
    client = http or HttpClient.from_config(settings.http)
    with contextlib.closing(client) if owned_http else contextlib.nullcontext(client):
        ctx = RunContext(
            settings=settings, store=store, http=client, run_id=report.run_id, clock=clock
        )
        for name in ordered:
            collector = (collectors or {}).get(name) or COLLECTORS[name]()
            log.info("running %s", name)
            try:
                result = collector.run(ctx, full=full)
            except Exception as exc:  # a collector that cannot start at all (bad config, ...)
                result = collector.new_result()
                collector.fail(result, "run", exc)
            report.results.append(result)
            _log_result(result)
    report.finished_at = clock()
    _save(store, report)
    return report


def _log_result(result: CollectorResult) -> None:
    written = ", ".join(f"{t} +{n}" for t, n in result.written.items() if n) or "nothing new"
    log.info("%s: %s", result.collector, written)
    for warning in result.warnings:
        log.warning("%s: %s", result.collector, warning)
    for error in result.errors:
        log.error("%s: %s", result.collector, error)


def _save(store: Store, report: RunReport) -> None:
    record = report.to_dict()
    store.write_json(f"runs/{report.started_at:%Y-%m-%d}/{report.run_id}.json", record)
    store.write_json(f"state/last_run_{report.job}.json", record)
