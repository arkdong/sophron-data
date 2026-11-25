"""SEC EDGAR and filings.xbrl.org (ESEF)."""

from __future__ import annotations

import json
from datetime import date

import pytest

from conftest import NOW, Router, fixture_bytes, fixture_json
from sophron_data.collectors.base import RunContext
from sophron_data.collectors.edgar import (
    EdgarCollector,
    parse_companyfacts,
    parse_submissions,
    parse_ticker_map,
)
from sophron_data.collectors.esef import (
    EsefCollector,
    parse_filings_index,
    parse_period,
    parse_unit,
    parse_xbrl_json,
)
from sophron_data.config import Company, Settings
from sophron_data.schemas import FILINGS_INDEX, FUNDAMENTALS_FACTS


@pytest.fixture
def apple(settings: Settings) -> Company:
    return settings.company("apple")


@pytest.fixture
def prosus(settings: Settings) -> Company:
    return settings.company("prosus")


class TestEdgarParsing:
    def test_submissions_become_one_row_per_filing(self, apple: Company) -> None:
        submissions = fixture_json("sec", "submissions_CIK0000320193.json")
        older = fixture_json("sec", "submissions_CIK0000320193-submissions-001.json")
        frame = parse_submissions(
            [submissions["filings"]["recent"], older],
            company=apple,
            cik=320193,
            entity_name="Apple Inc.",
            source_url="https://data.sec.gov/submissions/CIK0000320193.json",
            retrieved_at=NOW,
            collector_version="edgar/test",
            raw_ref="raw/x",
        )
        recent_count = len(submissions["filings"]["recent"]["accessionNumber"])
        assert len(frame) == recent_count + 2
        ten_k = frame[frame["filing_id"] == "0000320193-26-000026"].iloc[0]
        assert ten_k["form"] == "10-K"
        assert ten_k["published_at"] == date(2026, 11, 3)
        assert ten_k["published_at_basis"] == "filing_date"
        assert ten_k["document_url"] == (
            "https://www.sec.gov/Archives/edgar/data/320193/000032019326000026/aapl-20260926.htm"
        )
        FILINGS_INDEX.conform(frame)

    def test_companyfacts_keep_every_filing_of_a_fact(self, apple: Company) -> None:
        frame = parse_companyfacts(
            fixture_json("sec", "companyfacts_CIK0000320193.json"),
            company=apple,
            source_url="https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json",
            retrieved_at=NOW,
            collector_version="edgar/test",
            raw_ref=None,
        )
        assets = frame[(frame["concept"] == "Assets") & (frame["period_end"] == date(2026, 6, 27))]
        # Reported in the Q3 10-Q, then again as the comparative in the 10-K.
        assert sorted(assets["form"]) == ["10-K", "10-Q"]
        assert set(assets["published_at"]) == {date(2026, 7, 31), date(2026, 11, 3)}
        assert frame["entity_id"].unique().tolist() == ["0000320193"]
        FUNDAMENTALS_FACTS.conform(frame)

    def test_taxonomy_filter(self, apple: Company) -> None:
        frame = parse_companyfacts(
            fixture_json("sec", "companyfacts_CIK0000320193.json"),
            company=apple,
            source_url="u",
            retrieved_at=NOW,
            collector_version="edgar/test",
            raw_ref=None,
            taxonomies=["dei"],
        )
        assert set(frame["taxonomy"]) == {"dei"}

    def test_ticker_map(self) -> None:
        assert parse_ticker_map(fixture_json("sec", "company_tickers.json"))["AAPL"] == 320193


class TestEdgarCollector:
    def routes(self, router: Router) -> Router:
        return (
            router.add(
                "https://www.sec.gov/files/company_tickers.json",
                fixture_bytes("sec", "company_tickers.json"),
            )
            .add(
                "https://data.sec.gov/submissions/CIK0000320193.json",
                fixture_bytes("sec", "submissions_CIK0000320193.json"),
            )
            .add(
                "https://data.sec.gov/api/xbrl/companyfacts/",
                fixture_bytes("sec", "companyfacts_CIK0000320193.json"),
            )
        )

    def test_collects_filings_and_facts(self, ctx: RunContext, router: Router) -> None:
        self.routes(router)
        result = EdgarCollector().run(ctx)
        assert result.ok, result.errors
        assert result.written["filings_index"] > 0
        assert result.written["fundamentals_facts"] > 0
        sec_requests = [r for r in router.requests if r.url.host == "data.sec.gov"]
        assert all(r.headers["User-Agent"] == "Tests tests@example.com" for r in sec_requests)

    def test_skips_unchanged_companyfacts(self, ctx: RunContext, router: Router) -> None:
        self.routes(router)
        EdgarCollector().run(ctx)
        again = EdgarCollector().run(ctx)
        assert again.written.get("fundamentals_facts", 0) == 0

    def test_requires_a_contact_user_agent(self, ctx: RunContext) -> None:
        ctx.settings = ctx.settings.model_copy(
            update={"http": ctx.settings.http.model_copy(update={"sec_user_agent": None})}
        )
        with pytest.raises(ValueError, match="SOPHRON_SEC_USER_AGENT"):
            EdgarCollector().run(ctx)


class TestEsefParsing:
    @pytest.mark.parametrize(
        ("period", "expected"),
        [
            ("2024-04-01T00:00:00", (None, date(2024, 3, 31))),
            ("2023-04-01T00:00:00/2024-04-01T00:00:00", (date(2023, 4, 1), date(2024, 3, 31))),
            ("2024-03-31", (None, date(2024, 3, 31))),
        ],
    )
    def test_period_ends_are_inclusive(
        self, period: str, expected: tuple[date | None, date]
    ) -> None:
        assert parse_period(period) == expected

    def test_units(self) -> None:
        assert parse_unit("iso4217:USD") == "USD"
        assert parse_unit("iso4217:USD/xbrli:shares") == "USD/shares"
        assert parse_unit(None) is None

    def test_xbrl_json_facts(self, prosus: Company) -> None:
        frame = parse_xbrl_json(
            fixture_json("xbrl_org", "prosus-2024-03-31-en.json"),
            company=prosus,
            filing_id="635400Z5LQ5F9OLVT688-2024-03-31-ESEF-NL-0",
            published_at=date(2024, 6, 25),
            source_url="https://filings.xbrl.org/x.json",
            retrieved_at=NOW,
            collector_version="esef/test",
            raw_ref=None,
        )
        profit = frame[frame["concept"] == "ProfitLoss"]
        assert len(profit) == 2  # the repeated fact is stored once
        current = profit[profit["period_end"] == date(2024, 3, 31)].iloc[0]
        assert (current["value"], current["unit"], current["taxonomy"]) == (
            6.59e9,
            "USD",
            "ifrs-full",
        )
        assert current["period_start"] == date(2023, 4, 1)
        equity = frame[frame["concept"] == "Equity"].iloc[0]
        assert json.loads(equity["dimensions"]) == {
            "ifrs-full:ComponentsOfEquityAxis": "prx:ShareCapitalAndPremiumMember"
        }
        name = frame[frame["concept"] == "NameOfReportingEntityOrOtherMeansOfIdentification"].iloc[
            0
        ]
        assert name["value_text"] == "Prosus N.V." and pd_isna(name["value"])
        assert frame["entity_id"].unique().tolist() == ["635400Z5LQ5F9OLVT688"]
        FUNDAMENTALS_FACTS.conform(frame)

    def test_text_facts_can_be_left_out(self, prosus: Company) -> None:
        frame = parse_xbrl_json(
            fixture_json("xbrl_org", "prosus-2024-03-31-en.json"),
            company=prosus,
            filing_id="f",
            published_at=date(2024, 6, 25),
            source_url="u",
            retrieved_at=NOW,
            collector_version="esef/test",
            raw_ref=None,
            include_text=False,
        )
        assert frame["value_text"].isna().all()

    def test_filings_index_uses_the_repository_date(self, prosus: Company) -> None:
        filings = fixture_json("xbrl_org", "entity_filings_635400Z5LQ5F9OLVT688.json")["data"]
        frame = parse_filings_index(
            filings,
            company=prosus,
            base_url="https://filings.xbrl.org",
            source_url="https://filings.xbrl.org/api/entities/x/filings",
            retrieved_at=NOW,
            collector_version="esef/test",
        )
        assert list(frame["published_at"]) == [
            date(2022, 6, 30),
            date(2023, 6, 28),
            date(2024, 7, 4),
        ]
        assert frame["published_at_basis"].unique().tolist() == ["repository_added"]
        assert (
            frame["data_url"].iloc[0].startswith("https://filings.xbrl.org/635400Z5LQ5F9OLVT688/")
        )
        FILINGS_INDEX.conform(frame)


class TestEsefCollector:
    def test_loads_each_report_once(self, ctx: RunContext, router: Router) -> None:
        router.add(
            "https://filings.xbrl.org/api/entities/635400Z5LQ5F9OLVT688/filings",
            fixture_bytes("xbrl_org", "entity_filings_635400Z5LQ5F9OLVT688.json"),
        ).add(
            "https://filings.xbrl.org/635400Z5LQ5F9OLVT688/",
            fixture_bytes("xbrl_org", "prosus-2024-03-31-en.json"),
        )
        result = EsefCollector().run(ctx)
        assert result.ok, result.errors
        assert result.written["filings_index"] == 3
        report_requests = [u for u in router.urls() if u.endswith("-en.json")]
        assert len(report_requests) == 3

        again = EsefCollector().run(ctx)
        assert again.ok
        assert len([u for u in router.urls() if u.endswith("-en.json")]) == 3  # nothing re-fetched


def pd_isna(value: object) -> bool:
    import pandas as pd

    return bool(pd.isna(value))
