"""GDELT DOC 2.0 API: news article metadata and average tone per company.

A supplementary source. GDELT allows one request every 5 seconds and answers HTTP 429 (or a
plain-text notice) when that is exceeded, and the DOC API only covers roughly the last three
months, so a gap cannot be filled later. Failures are reported as warnings and never fail a run.
Only metadata is stored (URL, title, domain, language, country), never article text.

News is collected for the companies with a ``news_query``: at about 15 seconds per company per
run, a large universe should only give queries to the companies that need news.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pandas as pd
import pyarrow.compute as pc

from sophron_data.collectors.base import Collector, CollectorResult, RunContext
from sophron_data.config import Company
from sophron_data.http import RateLimitedError
from sophron_data.provenance import PublishedBasis
from sophron_data.schemas import NEWS_ARTICLES, NEWS_TONE_DAILY

SOURCE = "gdelt"
DOC_API_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
MAX_LOOKBACK = timedelta(days=89)
"""The DOC API searches roughly the last three months."""

CHUNK = timedelta(days=3)
"""Long windows are split so that each request stays under the 250-article cap."""

_STAMP = "%Y%m%dT%H%M%SZ"
_QUERY_STAMP = "%Y%m%d%H%M%S"
_RATE_LIMIT_NOTICE = "please limit requests"


class GdeltCollector(Collector[Company]):
    """Article metadata and daily tone for every company with a ``news_query``."""

    name = "news"
    tables = (NEWS_ARTICLES, NEWS_TONE_DAILY)
    jobs = ("daily",)
    requires = "companies with a news_query"
    supplementary = True

    def run(self, ctx: RunContext, *, full: bool = False) -> CollectorResult:
        if not ctx.settings.news.enabled:
            result = self.new_result()
            result.warnings.append("news collection is disabled (news.enabled: false)")
            return result
        return super().run(ctx, full=full)

    def targets(self, ctx: RunContext) -> list[Company]:
        return [c for c in ctx.settings.companies if c.news_query]

    def collect(
        self, ctx: RunContext, result: CollectorResult, company: Company, *, full: bool
    ) -> None:
        query = company.news_query or ""  # targets() only lists companies with a query
        try:
            self._articles(ctx, result, company, query, full=full)
        except Exception as exc:  # supplementary: recorded as a warning
            self.fail(result, f"{company.id} articles", exc)
        try:
            self._tone(ctx, result, company, query)
        except Exception as exc:
            self.fail(result, f"{company.id} tone", exc)

    def _articles(
        self,
        ctx: RunContext,
        result: CollectorResult,
        company: Company,
        query: str,
        *,
        full: bool,
    ) -> None:
        config = ctx.settings.news
        now = ctx.now()
        last_seen = None if full else self._last_seen(ctx, company.id)
        start = window_start(
            now,
            last_seen,
            lookback=timedelta(days=config.lookback_days),
            overlap=timedelta(hours=config.overlap_hours),
            full=full,
        )
        for chunk_start, chunk_end in windows(start, now, CHUNK):
            params: dict[str, str | int] = {
                "query": query,
                "mode": "ArtList",
                "format": "json",
                "maxrecords": config.max_records,
                "sort": "DateDesc",
                "startdatetime": chunk_start.strftime(_QUERY_STAMP),
                "enddatetime": chunk_end.strftime(_QUERY_STAMP),
            }
            body = ctx.http.get_bytes(DOC_API_URL, params=params)
            document = parse_response(body, DOC_API_URL)
            raw, retrieved_at = ctx.save_raw(
                source=SOURCE, dataset="artlist", key=company.id, payload=body, extension="json"
            )
            articles = document.get("articles") or []
            if len(articles) >= config.max_records:
                result.warnings.append(
                    f"{company.id}: GDELT returned the maximum of {config.max_records} articles "
                    f"for {chunk_start:%Y-%m-%d %H:%M} to {chunk_end:%Y-%m-%d %H:%M}; "
                    "older articles in that window are missing"
                )
            frame = parse_articles(
                document,
                company_id=company.id,
                query=query,
                source_url=DOC_API_URL,
                retrieved_at=retrieved_at,
                collector_version=self.version,
                raw_ref=raw.path,
            )
            self.write(ctx, result, NEWS_ARTICLES, frame)

    def _tone(self, ctx: RunContext, result: CollectorResult, company: Company, query: str) -> None:
        days = ctx.settings.news.tone_window_days
        params: dict[str, str | int] = {
            "query": query,
            "mode": "TimelineTone",
            "format": "json",
            "timespan": f"{days}d",
        }
        body = ctx.http.get_bytes(DOC_API_URL, params=params)
        document = parse_response(body, DOC_API_URL)
        if "timeline" not in document:  # an empty answer: no coverage at all, or a failure
            raise ValueError(f"GDELT returned no tone timeline: {body[:200]!r}")
        raw, retrieved_at = ctx.save_raw(
            source=SOURCE, dataset="timelinetone", key=company.id, payload=body, extension="json"
        )
        now = ctx.now().astimezone(UTC)
        frame = parse_tone(
            document,
            company_id=company.id,
            query=query,
            after=(now - timedelta(days=days)).date(),
            before=now.date(),
            source_url=DOC_API_URL,
            retrieved_at=retrieved_at,
            collector_version=self.version,
            raw_ref=raw.path,
        )
        self.write(ctx, result, NEWS_TONE_DAILY, frame)

    def _last_seen(self, ctx: RunContext, company_id: str) -> datetime | None:
        frame = ctx.store.read(
            NEWS_ARTICLES, columns=["seen_at"], filter=pc.field("company_id") == company_id
        )
        if frame.empty:
            return None
        latest: pd.Timestamp = pd.to_datetime(frame["seen_at"], utc=True).max()
        return latest.to_pydatetime()


def window_start(
    now: datetime,
    last_seen: datetime | None,
    *,
    lookback: timedelta,
    overlap: timedelta,
    full: bool = False,
) -> datetime:
    """Start of the article window: an overlap before the newest stored article, else the
    configured lookback (or everything the API keeps, for a full run)."""
    if full:
        start = now - MAX_LOOKBACK
    elif last_seen is None:
        start = now - lookback
    else:
        start = last_seen - overlap
    return max(start, now - MAX_LOOKBACK)


def windows(start: datetime, end: datetime, step: timedelta) -> Iterator[tuple[datetime, datetime]]:
    """Split ``[start, end]`` into consecutive windows of at most ``step``, newest first."""
    chunk_end = end
    while chunk_end > start:
        chunk_start = max(start, chunk_end - step)
        yield chunk_start, chunk_end
        chunk_end = chunk_start


def parse_response(body: bytes, url: str) -> Mapping[str, Any]:
    """Decode a DOC API response; GDELT reports errors and rate limits as plain text."""
    text = body.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    if text.lower().startswith(_RATE_LIMIT_NOTICE):
        raise RateLimitedError(f"GDELT rate limit: {text[:120]}", url=url)
    try:
        document = json.loads(text, strict=False)  # titles can contain raw control characters
    except json.JSONDecodeError as exc:
        raise ValueError(f"GDELT did not return JSON: {text[:200]}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"unexpected GDELT response: {text[:200]}")
    return document


def parse_articles(
    document: Mapping[str, Any],
    *,
    company_id: str,
    query: str,
    source_url: str,
    retrieved_at: datetime,
    collector_version: str,
    raw_ref: str | None,
) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for article in document.get("articles") or []:
        url = article.get("url")
        seen_at = _parse_stamp(article.get("seendate"))
        if not url or seen_at is None:
            continue
        rows.append(
            {
                "company_id": company_id,
                "query": query,
                "url": url,
                "title": article.get("title") or None,
                "domain": article.get("domain") or None,
                "language": article.get("language") or None,
                "source_country": article.get("sourcecountry") or None,
                "seen_at": seen_at,
                "social_image": article.get("socialimage") or None,
                "source": SOURCE,
                "source_url": source_url,
                "published_at": seen_at.date(),
                "published_at_basis": PublishedBasis.ARTICLE_SEEN.value,
                "retrieved_at": retrieved_at,
                "collector_version": collector_version,
                "raw_ref": raw_ref,
            }
        )
    frame = pd.DataFrame(rows, columns=NEWS_ARTICLES.column_names)
    return frame.drop_duplicates(subset=list(NEWS_ARTICLES.key), keep="first")


def parse_tone(
    document: Mapping[str, Any],
    *,
    company_id: str,
    query: str,
    after: date,
    before: date,
    source_url: str,
    retrieved_at: datetime,
    collector_version: str,
    raw_ref: str | None,
) -> pd.DataFrame:
    """Average the timeline points of each UTC day strictly between ``after`` and ``before``.

    The first and last day of the requested timespan are partial and are left out. Intervals
    without coverage are reported with a tone of exactly 0; they are skipped as well so they do
    not pull the average towards neutral.
    """
    points: list[tuple[date, float]] = []
    for series in document.get("timeline") or []:
        for point in series.get("data") or []:
            stamp = _parse_stamp(point.get("date"))
            value = point.get("value")
            if stamp is None or value is None or float(value) == 0.0:
                continue
            if after < stamp.date() < before:
                points.append((stamp.date(), float(value)))
        break  # TimelineTone has a single series
    frame = pd.DataFrame(points, columns=["date", "tone"])
    if frame.empty:
        return pd.DataFrame(columns=NEWS_TONE_DAILY.column_names)
    daily = frame.groupby("date", as_index=False).agg(
        avg_tone=("tone", "mean"), n_points=("tone", "size")
    )
    daily = daily.assign(
        company_id=company_id,
        query=query,
        avg_tone=daily["avg_tone"].round(6),
        source=SOURCE,
        source_url=source_url,
        published_at=daily["date"],
        published_at_basis=PublishedBasis.ARTICLE_SEEN.value,
        retrieved_at=retrieved_at,
        collector_version=collector_version,
        raw_ref=raw_ref,
    )
    return daily.reindex(columns=NEWS_TONE_DAILY.column_names)


def _parse_stamp(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(str(value), _STAMP).replace(tzinfo=UTC)
    except ValueError:
        return None
