"""Backfill of the NAV page from the Internet Archive's Wayback Machine.

The archive holds captures of the Prosus NAV page (roughly monthly from late 2024). Each capture
is fetched unmodified (``id_`` snapshot URLs), parsed with the live page's parser and stored with
source ``prosus_nav_page_wayback``. ``published_at`` is the date printed on the page (basis
``stated``), never later than the capture. Captures in a layout the parser does not recognise
are reported as warnings. Processed captures are remembered in ``state/wayback_<parent>.json``.

Run on demand (``sophron-data nav wayback``), not on a schedule.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from sophron_data.collectors.base import Collector, CollectorResult, RunContext
from sophron_data.config import Holding
from sophron_data.ownership.nav_page import PARSERS
from sophron_data.ownership.report import write_report
from sophron_data.provenance import Provenance, PublishedBasis

SOURCE = "prosus_nav_page_wayback"
CDX_URL = "https://web.archive.org/cdx/search/cdx"
SNAPSHOT_URL = "https://web.archive.org/web/{timestamp}id_/{url}"


@dataclass(frozen=True, slots=True)
class Capture:
    timestamp: str
    """``YYYYmmddHHMMSS`` (UTC), as the archive writes it."""

    original: str
    digest: str

    @property
    def captured_at(self) -> datetime:
        return datetime.strptime(self.timestamp, "%Y%m%d%H%M%S").replace(tzinfo=UTC)

    @property
    def snapshot_url(self) -> str:
        return SNAPSHOT_URL.format(timestamp=self.timestamp, url=self.original)


def parse_cdx(rows: Sequence[Sequence[str]]) -> list[Capture]:
    """CDX ``output=json`` rows (a header row, then one row per capture) -> unique captures."""
    if not rows:
        return []
    header, *data = rows
    index = {name: i for i, name in enumerate(header)}
    captures: list[Capture] = []
    digests: set[str] = set()
    for row in data:
        if row[index["statuscode"]] != "200":
            continue
        digest = row[index["digest"]]
        if digest in digests:  # identical content captured again
            continue
        digests.add(digest)
        captures.append(Capture(row[index["timestamp"]], row[index["original"]], digest))
    return captures


class WaybackNavCollector(Collector):
    name = "nav_wayback"
    supplementary = True

    def __init__(
        self, *, start: date | None = None, end: date | None = None, limit: int | None = None
    ) -> None:
        super().__init__()
        self.start = start
        self.end = end
        self.limit = limit

    def run(self, ctx: RunContext, *, full: bool = False) -> CollectorResult:
        result = self.new_result()
        holdings = [h for h in ctx.settings.holdings if h.nav_page is not None]
        if not holdings:
            result.warnings.append("no holding has a nav_page configured")
        for holding in holdings:
            try:
                self._collect(ctx, result, holding, full=full)
            except Exception as exc:
                self.fail(result, holding.parent, exc)
        return result

    def _collect(
        self, ctx: RunContext, result: CollectorResult, holding: Holding, *, full: bool
    ) -> None:
        assert holding.nav_page is not None
        params: dict[str, str | int] = {
            "url": holding.nav_page.url,
            "output": "json",
            "fl": "timestamp,original,statuscode,mimetype,digest,length",
            "filter": "statuscode:200",
            "collapse": "timestamp:8",  # at most one capture per day
        }
        if self.start:
            params["from"] = self.start.strftime("%Y%m%d")
        if self.end:
            params["to"] = self.end.strftime("%Y%m%d")
        captures = parse_cdx(ctx.http.get_json(CDX_URL, params=params))

        state_path = f"state/wayback_{holding.parent}.json"
        state: dict[str, Any] = ctx.store.read_json(state_path) or {}
        done: set[str] = set() if full else set(state.get("done", []))
        todo = [c for c in captures if c.timestamp not in done]
        if self.limit is not None:
            todo = todo[: self.limit]
        self.log.info("%s: %d captures, %d to process", holding.parent, len(captures), len(todo))
        parse = PARSERS[holding.nav_page.parser]
        for capture in todo:
            try:
                body = ctx.http.get_bytes(capture.snapshot_url)
                raw, retrieved_at = ctx.save_raw(
                    source=SOURCE,
                    dataset="nav_page",
                    key=holding.parent,
                    payload=body,
                    extension="html",
                )
                report = parse(
                    body.decode("utf-8", errors="replace"),
                    parent_id=holding.parent,
                    currency=holding.reporting_currency,
                    nav_per_share_currency=holding.nav_per_share_currency,
                )
                provenance = Provenance(
                    source=SOURCE,
                    source_url=capture.snapshot_url,
                    published_at=min(report.as_of_date, capture.captured_at.date()),
                    published_at_basis=PublishedBasis.STATED,
                    retrieved_at=retrieved_at,
                    collector_version=self.version,
                    raw_ref=raw.path,
                )
                write_report(self, ctx, result, report, holding, provenance)
                done.add(capture.timestamp)
            except Exception as exc:  # an old layout must not stop the other captures
                self.fail(result, f"{holding.parent} capture {capture.timestamp}", exc)
        ctx.store.write_json(state_path, {"done": sorted(done)})
