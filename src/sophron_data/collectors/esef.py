"""filings.xbrl.org: ESEF annual financial reports of EU-listed companies, by LEI.

The repository is best-effort: coverage and lag vary by country and only annual reports are
indexed. It does not state when a report was published, so ``published_at`` is the date the
filing was added to the repository (an upper bound, basis ``repository_added``).
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
import pyarrow.compute as pc

from sophron_data.collectors.base import Collector, CollectorResult, RunContext
from sophron_data.config import Company
from sophron_data.provenance import PublishedBasis
from sophron_data.schemas import FILINGS_INDEX, FUNDAMENTALS_FACTS

SOURCE = "filings_xbrl_org"
FORM = "ESEF-AFR"
_CORE_DIMENSIONS = frozenset({"concept", "entity", "period", "unit", "noteId"})


class EsefCollector(Collector):
    name = "esef"

    def run(self, ctx: RunContext, *, full: bool = False) -> CollectorResult:
        result = self.new_result()
        companies = [c for c in ctx.settings.companies if c.lei]
        if not companies:
            result.warnings.append("no companies with an LEI configured")
            return result
        for company in companies:
            try:
                self._collect_company(ctx, result, company, full=full)
            except Exception as exc:  # one company failing must not stop the others
                self.fail(result, company.id, exc)
        return result

    def _collect_company(
        self, ctx: RunContext, result: CollectorResult, company: Company, *, full: bool
    ) -> None:
        assert company.lei is not None
        base = ctx.settings.esef.base_url.rstrip("/")
        index_url = f"{base}/api/entities/{company.lei}/filings"
        filings: list[Mapping[str, Any]] = []
        retrieved_at = ctx.now()
        for page in self._pages(ctx, index_url):
            raw, retrieved_at = ctx.save_raw(
                source=SOURCE,
                dataset="filings",
                key=company.lei,
                payload=json.dumps(page, sort_keys=True).encode(),
                extension="json",
            )
            filings.extend(page.get("data", []))
        index = parse_filings_index(
            filings,
            company=company,
            base_url=base,
            source_url=index_url,
            retrieved_at=retrieved_at,
            collector_version=self.version,
        )
        self.write(ctx, result, FILINGS_INDEX, index)

        loaded = set() if full else self._loaded_filings(ctx, company.lei)
        for filing in filings:
            attributes = filing.get("attributes", {})
            filing_id = attributes.get("fxo_id")
            json_url = attributes.get("json_url")
            if not filing_id or not json_url or filing_id in loaded:
                continue
            url = f"{base}{json_url}"
            try:
                body = ctx.http.get_bytes(url)
                raw, fetched_at = ctx.save_raw(
                    source=SOURCE,
                    dataset="xbrl_json",
                    key=filing_id,
                    payload=body,
                    extension="json",
                )
                facts = parse_xbrl_json(
                    json.loads(body),
                    company=company,
                    filing_id=filing_id,
                    published_at=_date_added(attributes),
                    source_url=url,
                    retrieved_at=fetched_at,
                    collector_version=self.version,
                    raw_ref=raw.path,
                    include_text=ctx.settings.esef.include_text_facts,
                )
                self.write(ctx, result, FUNDAMENTALS_FACTS, facts)
            except Exception as exc:  # keep going with the other filings
                self.fail(result, f"{company.id} {filing_id}", exc)

    def _pages(self, ctx: RunContext, url: str) -> Iterator[Mapping[str, Any]]:
        next_url: str | None = url
        params: dict[str, str | int] | None = {"page[size]": 100}
        while next_url:
            page = ctx.http.get_json(next_url, params=params)
            yield page
            link = (page.get("links") or {}).get("next")
            next_url = link if link and link != next_url else None
            params = None  # the next link already carries the paging parameters

    def _loaded_filings(self, ctx: RunContext, lei: str) -> set[str]:
        frame = ctx.store.read(
            FUNDAMENTALS_FACTS,
            columns=["filing_id"],
            filter=(pc.field("entity_id") == lei) & (pc.field("source") == SOURCE),
        )
        return set(frame["filing_id"].unique())


def parse_filings_index(
    filings: list[Mapping[str, Any]],
    *,
    company: Company,
    base_url: str,
    source_url: str,
    retrieved_at: datetime,
    collector_version: str,
) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for filing in filings:
        attributes = filing.get("attributes", {})
        if not attributes.get("fxo_id"):
            continue
        added = _date_added(attributes)
        report_url = attributes.get("report_url")
        json_url = attributes.get("json_url")
        rows.append(
            {
                "company_id": company.id,
                "entity_id": company.lei,
                "entity_name": company.name,
                "filing_id": attributes["fxo_id"],
                "form": FORM,
                "filing_date": added,
                "period_end": _parse_date(attributes.get("period_end")),
                "accepted_at": None,
                "document_url": f"{base_url}{report_url}" if report_url else None,
                "data_url": f"{base_url}{json_url}" if json_url else None,
                "country": attributes.get("country"),
                "is_xbrl": True,
                "source": SOURCE,
                "source_url": source_url,
                "published_at": added,
                "published_at_basis": PublishedBasis.REPOSITORY_ADDED.value,
                "retrieved_at": retrieved_at,
                "collector_version": collector_version,
                "raw_ref": None,
            }
        )
    return pd.DataFrame(rows, columns=FILINGS_INDEX.column_names)


def parse_xbrl_json(
    document: Mapping[str, Any],
    *,
    company: Company,
    filing_id: str,
    published_at: date,
    source_url: str,
    retrieved_at: datetime,
    collector_version: str,
    raw_ref: str | None,
    include_text: bool = True,
) -> pd.DataFrame:
    """Flatten an xBRL-JSON (OIM) report into fundamentals_facts rows."""
    rows: list[dict[str, Any]] = []
    for fact in document.get("facts", {}).values():
        dimensions = dict(fact.get("dimensions", {}))
        concept_qname = dimensions.get("concept")
        period = dimensions.get("period")
        if not concept_qname or not period:
            continue
        taxonomy, _, concept = concept_qname.rpartition(":")
        unit = parse_unit(dimensions.get("unit"))
        raw_value = fact.get("value")
        numeric = _as_number(raw_value) if (unit is not None or "decimals" in fact) else None
        if numeric is None and not include_text:
            continue
        period_start, period_end = parse_period(period)
        extra = {k: v for k, v in dimensions.items() if k not in _CORE_DIMENSIONS}
        entity = str(dimensions.get("entity", ""))
        rows.append(
            {
                "company_id": company.id,
                "entity_id": entity.rpartition(":")[2] or company.lei,
                "entity_name": company.name,
                "taxonomy": taxonomy or None,
                "concept": concept,
                "label": None,
                "unit": unit,
                "value": numeric,
                "value_text": None if numeric is not None else _as_text(raw_value),
                "decimals": _as_decimals(fact.get("decimals")),
                "period_start": period_start,
                "period_end": period_end,
                "fiscal_year": None,
                "fiscal_period": None,
                "form": FORM,
                "filing_id": filing_id,
                "frame": None,
                "dimensions": json.dumps(extra, sort_keys=True, separators=(",", ":")),
                "source": SOURCE,
                "source_url": source_url,
                "published_at": published_at,
                "published_at_basis": PublishedBasis.REPOSITORY_ADDED.value,
                "retrieved_at": retrieved_at,
                "collector_version": collector_version,
                "raw_ref": raw_ref,
            }
        )
    frame = pd.DataFrame(rows, columns=FUNDAMENTALS_FACTS.column_names)
    # Inline XBRL repeats facts that are shown in several places of the report.
    return frame.drop_duplicates(
        subset=[*FUNDAMENTALS_FACTS.key, "value", "value_text"], keep="first"
    )


def parse_period(period: str) -> tuple[date | None, date]:
    """OIM period -> (start, end), with end inclusive.

    xBRL-JSON writes instants and duration ends as the *start* of the next day
    (``2024-04-01T00:00:00`` for a 31 March 2024 balance sheet), so a midnight end moves back
    one day. Duration starts are the first day of the period and stay as they are.
    """
    if "/" in period:
        start_text, end_text = period.split("/", 1)
        return _oim_date(start_text, is_end=False), _oim_date(end_text, is_end=True)
    return None, _oim_date(period, is_end=True)


def _oim_date(text: str, *, is_end: bool) -> date:
    stamp = datetime.fromisoformat(text.rstrip("Z"))
    day = stamp.date()
    midnight = stamp.hour == stamp.minute == stamp.second == 0
    if is_end and "T" in text and midnight:
        return day - timedelta(days=1)
    return day


def parse_unit(unit: str | None) -> str | None:
    """``iso4217:USD/xbrli:shares`` -> ``USD/shares``."""
    if not unit:
        return None
    numerator, _, denominator = unit.partition("/")
    clean = numerator.rpartition(":")[2]
    if denominator:
        clean += "/" + denominator.rpartition(":")[2]
    return clean


def _date_added(attributes: Mapping[str, Any]) -> date:
    value = attributes.get("date_added") or attributes.get("processed")
    if not value:
        raise ValueError(f"filing {attributes.get('fxo_id')} has no date_added")
    return date.fromisoformat(str(value)[:10])


def _parse_date(value: Any) -> date | None:
    return date.fromisoformat(str(value)[:10]) if value else None


def _as_number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_text(value: Any) -> str | None:
    return None if value is None else str(value)


def _as_decimals(value: Any) -> int | None:
    if value is None or value == "INF":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
