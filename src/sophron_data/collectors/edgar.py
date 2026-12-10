"""SEC EDGAR: filing index (submissions API) and XBRL facts (companyfacts API).

Every fact carries the date it was filed and its accession number, so ``published_at`` is exact.
SEC's fair-access policy requires a User-Agent with contact details and at most 10 requests per
second; both are enforced through the shared :class:`~sophron_data.http.HttpClient`.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from typing import Any

import pandas as pd

from sophron_data.collectors.base import Collector, CollectorResult, RunContext
from sophron_data.config import Company, ConfigError
from sophron_data.provenance import PublishedBasis
from sophron_data.schemas import FILINGS_INDEX, FUNDAMENTALS_FACTS

SOURCE = "sec_edgar"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
SUBMISSIONS_PAGE_URL = "https://data.sec.gov/submissions/{name}"
COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/{document}"


class EdgarCollector(Collector[Company]):
    """Filing index and XBRL facts of every company with a ``cik`` or ``sec_ticker``."""

    name = "edgar"
    tables = (FILINGS_INDEX, FUNDAMENTALS_FACTS)
    jobs = ("weekly",)
    requires = "companies with a cik or sec_ticker"

    def __init__(self) -> None:
        super().__init__()
        self._tickers: dict[str, int] | None = None

    def targets(self, ctx: RunContext) -> list[Company]:
        companies = [c for c in ctx.settings.companies if c.cik is not None or c.sec_ticker]
        if companies and not ctx.settings.http.sec_user_agent:
            raise ConfigError(
                "SEC EDGAR requires a User-Agent with contact details: set SOPHRON_SEC_USER_AGENT "
                "(e.g. 'Sophron Research data@example.com')"
            )
        self._tickers = None  # SEC's ticker list is fetched at most once per run, when needed
        return companies

    def collect(
        self, ctx: RunContext, result: CollectorResult, company: Company, *, full: bool
    ) -> None:
        cik = company.cik
        if cik is None:
            if self._tickers is None:
                self._tickers = parse_ticker_map(ctx.http.get_json(TICKERS_URL))
            cik = resolve_cik(company, self._tickers)
        self._collect_company(ctx, result, company, cik, full=full)

    def _collect_company(
        self, ctx: RunContext, result: CollectorResult, company: Company, cik: int, *, full: bool
    ) -> None:
        submissions_url = SUBMISSIONS_URL.format(cik=cik)
        body = ctx.http.get_bytes(submissions_url)
        raw, retrieved_at = ctx.save_raw(
            source=SOURCE,
            dataset="submissions",
            key=f"CIK{cik:010d}",
            payload=body,
            extension="json",
        )
        submissions = json.loads(body)
        pages = [submissions["filings"]["recent"]]
        if full or ctx.settings.edgar.include_older_filings:
            for page in submissions["filings"].get("files", []):
                pages.append(ctx.http.get_json(SUBMISSIONS_PAGE_URL.format(name=page["name"])))
        filings = parse_submissions(
            pages,
            company=company,
            cik=cik,
            entity_name=submissions.get("name"),
            source_url=submissions_url,
            retrieved_at=retrieved_at,
            collector_version=self.version,
            raw_ref=raw.path,
        )
        self.write(ctx, result, FILINGS_INDEX, filings)

        facts_url = COMPANYFACTS_URL.format(cik=cik)
        body = ctx.http.get_bytes(facts_url)
        raw, retrieved_at = ctx.save_raw(
            source=SOURCE,
            dataset="companyfacts",
            key=f"CIK{cik:010d}",
            payload=body,
            extension="json",
        )
        if not raw.is_new and not full:
            self.log.info("%s: companyfacts unchanged since last run", company.id)
            return
        facts = parse_companyfacts(
            json.loads(body),
            company=company,
            source_url=facts_url,
            retrieved_at=retrieved_at,
            collector_version=self.version,
            raw_ref=raw.path,
            taxonomies=ctx.settings.edgar.taxonomies,
        )
        self.write(ctx, result, FUNDAMENTALS_FACTS, facts)


def parse_ticker_map(payload: Mapping[str, Any]) -> dict[str, int]:
    """``company_tickers.json`` -> {TICKER: CIK}."""
    return {str(row["ticker"]).upper(): int(row["cik_str"]) for row in payload.values()}


def resolve_cik(company: Company, ticker_map: Mapping[str, int]) -> int:
    ticker = (company.sec_ticker or "").upper()
    if ticker not in ticker_map:
        raise ConfigError(f"{company.id}: ticker {ticker!r} not found in SEC's ticker list")
    return ticker_map[ticker]


def parse_submissions(
    pages: Iterable[Mapping[str, list[Any]]],
    *,
    company: Company,
    cik: int,
    entity_name: str | None,
    source_url: str,
    retrieved_at: datetime,
    collector_version: str,
    raw_ref: str | None,
) -> pd.DataFrame:
    """Turn the column-oriented ``filings`` arrays of the submissions API into rows."""
    rows: list[dict[str, Any]] = []
    for page in pages:
        count = len(page.get("accessionNumber", []))
        for i in range(count):
            accession = page["accessionNumber"][i]
            document = _at(page, "primaryDocument", i)
            filing_date = date.fromisoformat(page["filingDate"][i])
            rows.append(
                {
                    "company_id": company.id,
                    "entity_id": f"{cik:010d}",
                    "entity_name": entity_name,
                    "filing_id": accession,
                    "form": _at(page, "form", i),
                    "filing_date": filing_date,
                    "period_end": _parse_date(_at(page, "reportDate", i)),
                    "accepted_at": _at(page, "acceptanceDateTime", i) or None,
                    "document_url": (
                        ARCHIVE_URL.format(
                            cik=cik, accession=accession.replace("-", ""), document=document
                        )
                        if document
                        else None
                    ),
                    "data_url": None,
                    "country": None,
                    "is_xbrl": bool(_at(page, "isXBRL", i)),
                    "source": SOURCE,
                    "source_url": source_url,
                    "published_at": filing_date,
                    "published_at_basis": PublishedBasis.FILING_DATE.value,
                    "retrieved_at": retrieved_at,
                    "collector_version": collector_version,
                    "raw_ref": raw_ref,
                }
            )
    return pd.DataFrame(rows, columns=FILINGS_INDEX.column_names)


def parse_companyfacts(
    payload: Mapping[str, Any],
    *,
    company: Company,
    source_url: str,
    retrieved_at: datetime,
    collector_version: str,
    raw_ref: str | None,
    taxonomies: Iterable[str] | None = None,
) -> pd.DataFrame:
    """Flatten ``facts -> taxonomy -> concept -> units -> [fact]`` into one row per fact."""
    wanted = set(taxonomies) if taxonomies is not None else None
    entity_id = f"{int(payload['cik']):010d}"
    entity_name = payload.get("entityName")
    rows: list[dict[str, Any]] = []
    for taxonomy, concepts in payload.get("facts", {}).items():
        if wanted is not None and taxonomy not in wanted:
            continue
        for concept, definition in concepts.items():
            label = definition.get("label")
            for unit, facts in definition.get("units", {}).items():
                for fact in facts:
                    filed = date.fromisoformat(fact["filed"])
                    rows.append(
                        {
                            "company_id": company.id,
                            "entity_id": entity_id,
                            "entity_name": entity_name,
                            "taxonomy": taxonomy,
                            "concept": concept,
                            "label": label,
                            "unit": unit,
                            "value": _as_float(fact.get("val")),
                            "value_text": None,
                            "decimals": None,
                            "period_start": _parse_date(fact.get("start")),
                            "period_end": date.fromisoformat(fact["end"]),
                            "fiscal_year": fact.get("fy"),
                            "fiscal_period": fact.get("fp"),
                            "form": fact.get("form"),
                            "filing_id": fact["accn"],
                            "frame": fact.get("frame"),
                            "dimensions": "{}",
                            "source": SOURCE,
                            "source_url": source_url,
                            "published_at": filed,
                            "published_at_basis": PublishedBasis.FILING_DATE.value,
                            "retrieved_at": retrieved_at,
                            "collector_version": collector_version,
                            "raw_ref": raw_ref,
                        }
                    )
    frame = pd.DataFrame(rows, columns=FUNDAMENTALS_FACTS.column_names)
    # companyfacts occasionally repeats a fact within one filing (e.g. with and without a frame).
    return frame.drop_duplicates(subset=[*FUNDAMENTALS_FACTS.key, "value"], keep="first")


def _at(page: Mapping[str, list[Any]], name: str, index: int) -> Any:
    values = page.get(name)
    return values[index] if values is not None and index < len(values) else None


def _parse_date(value: str | None) -> date | None:
    return date.fromisoformat(value[:10]) if value else None


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
