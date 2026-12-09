"""The DuckDB catalog, the research API, checks, the runner and the command line."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import duckdb
import pandas as pd
import pytest
from typer.testing import CliRunner

from conftest import NAV_PAGE_URL, Router, fixture_bytes, make_http
from sophron_data.api import DataLayer
from sophron_data.checks import business_days_between, run_checks
from sophron_data.cli import app
from sophron_data.collectors.base import Collector, CollectorResult, RunContext
from sophron_data.config import Settings
from sophron_data.runner import resolve, run
from sophron_data.schemas import FUNDAMENTALS_FACTS, PRICES_DAILY
from sophron_data.storage import Store


def fact(value: float, published: date, retrieved: datetime, filing: str) -> dict[str, object]:
    return {
        "company_id": "prosus",
        "entity_id": "635400Z5LQ5F9OLVT688",
        "taxonomy": "ifrs-full",
        "concept": "ProfitLoss",
        "unit": "USD",
        "value": value,
        "period_start": date(2023, 4, 1),
        "period_end": date(2024, 3, 31),
        "filing_id": filing,
        "dimensions": "{}",
        "source": "filings_xbrl_org",
        "published_at": published,
        "published_at_basis": "repository_added",
        "retrieved_at": retrieved,
        "collector_version": "esef/test",
    }


def price(ticker: str, day: date, close: float, retrieved: datetime) -> dict[str, object]:
    return {
        "ticker": ticker,
        "date": day,
        "currency": "EUR",
        "close": close,
        "stock_splits": 0.0,
        "source": "yfinance",
        "published_at": day,
        "published_at_basis": "trade_date",
        "retrieved_at": retrieved,
        "collector_version": "prices/test",
    }


@pytest.fixture
def data(settings: Settings, store: Store) -> DataLayer:
    store.append(
        FUNDAMENTALS_FACTS,
        pd.DataFrame(
            [
                fact(6.59e9, date(2024, 7, 4), datetime(2024, 7, 5, tzinfo=UTC), "fy2024"),
                # The next annual report restates the comparative figure.
                fact(6.50e9, date(2025, 7, 1), datetime(2025, 7, 2, tzinfo=UTC), "fy2025"),
            ]
        ),
    )
    store.append(
        PRICES_DAILY,
        pd.DataFrame(
            [
                price("PRX.AS", date(2026, 11, 24), 50.0, datetime(2026, 11, 24, 19, tzinfo=UTC)),
                price("PRX.AS", date(2026, 11, 24), 50.5, datetime(2026, 11, 25, 19, tzinfo=UTC)),
                price("PRX.AS", date(2026, 11, 25), 51.0, datetime(2026, 11, 25, 19, tzinfo=UTC)),
            ]
        ),
    )
    return DataLayer(settings, store)


class TestCatalog:
    def test_latest_view_keeps_the_newest_retrieval(self, data: DataLayer) -> None:
        prices = data.prices("PRX.AS")
        assert prices[["date", "close"]].to_dict("records") == [
            {"date": pd.Timestamp("2026-11-24"), "close": 50.5},
            {"date": pd.Timestamp("2026-11-25"), "close": 51.0},
        ]
        assert "row_hash" not in prices.columns
        assert len(data.table("prices_daily", history=True)) == 3

    def test_as_of_hides_later_publications(self, data: DataLayer) -> None:
        latest = data.facts("prosus", concepts="ProfitLoss")
        assert sorted(latest["value"]) == [6.5e9, 6.59e9]  # one row per filing
        before = data.facts("prosus", concepts=["ProfitLoss"], as_of="2025-01-01")
        assert before["value"].tolist() == [6.59e9]
        after = data.facts("prosus", concepts=["ProfitLoss"], as_of=date(2025, 7, 1))
        assert after["value"].tolist() == [6.5e9]  # the restated figure, once
        assert data.facts("prosus", as_of="2024-01-01").empty

    def test_known_at_shows_what_the_store_held(self, data: DataLayer) -> None:
        frame = data.table("prices_daily", known_at="2026-11-24 20:00:00+00:00")
        assert frame["close"].tolist() == [50.0]

    def test_sql_macros(self, data: DataLayer) -> None:
        frame = data.sql("SELECT value FROM fundamentals_facts_as_of(DATE '2025-01-01')")
        assert frame["value"].tolist() == [6.59e9]

    def test_refresh_sees_new_rows(self, data: DataLayer) -> None:
        data.store.append(
            PRICES_DAILY,
            pd.DataFrame(
                [price("PRX.AS", date(2026, 11, 26), 52.0, datetime(2026, 11, 26, 19, tzinfo=UTC))]
            ),
        )
        assert len(data.prices()) == 2
        data.refresh()
        assert len(data.prices()) == 3

    def test_export_to_a_duckdb_file(self, data: DataLayer, tmp_path: Path) -> None:
        path = data.catalog.export_duckdb(tmp_path / "sophron.duckdb")
        with duckdb.connect(str(path)) as con:
            assert con.execute("SELECT count(*) FROM prices_daily").fetchone() == (2,)
            assert con.execute("SELECT count(*) FROM prices_daily_history").fetchone() == (3,)
            values = con.execute(
                "SELECT value FROM fundamentals_facts_as_of(DATE '2025-01-01')"
            ).fetchall()
            assert values == [(6.59e9,)]

    def test_tables_and_describe(self, data: DataLayer) -> None:
        tables = data.tables().set_index("table")
        assert tables.loc["prices_daily", "rows_stored"] == 3
        described = data.describe("holdings_stake").set_index("column")
        assert described.loc["pct_owned", "description"].startswith("Fraction")
        assert described.loc["published_at", "nullable"] == False  # noqa: E712

    def test_conflicting_options(self, data: DataLayer) -> None:
        with pytest.raises(ValueError, match="only one"):
            data.table("prices_daily", as_of="2026-01-01", history=True)


class TestChecks:
    def test_business_days(self) -> None:
        assert business_days_between(date(2026, 11, 20), date(2026, 11, 23)) == 1  # Fri -> Mon
        assert business_days_between(date(2026, 11, 23), date(2026, 11, 23)) == 0

    def test_results(self, data: DataLayer) -> None:
        results = run_checks(data, date(2026, 11, 26))
        by_check: dict[str, list[str]] = {}
        for result in results:
            by_check.setdefault(result.check, []).append(result.status)
        assert by_check["prices_fresh"] == ["ok", "fail"]  # PRX.AS fresh, 0700.HK missing
        assert by_check["nav_fresh"] == ["fail"]
        assert by_check["publication_dates"] == ["ok"]
        assert "fail" not in by_check["price_jumps"]

    def test_publication_after_retrieval_is_flagged(self, data: DataLayer) -> None:
        row = price("PRX.AS", date(2026, 12, 31), 1.0, datetime(2026, 11, 1, tzinfo=UTC))
        data.store.append(PRICES_DAILY, pd.DataFrame([row]))
        data.refresh()
        results = [
            r for r in run_checks(data, date(2026, 11, 26)) if r.check == "publication_dates"
        ]
        assert results[0].status == "fail"


class Recorder(Collector[str]):
    name = "recorder"

    def __init__(self, fail: bool = False) -> None:
        super().__init__()
        self.should_fail = fail
        self.runs = 0

    def targets(self, ctx: RunContext) -> list[str]:
        self.runs += 1
        if self.should_fail:
            raise RuntimeError("boom")
        return []

    def collect(self, ctx: RunContext, result: CollectorResult, target: str, *, full: bool) -> None:
        raise AssertionError("no targets, nothing to collect")


class TestRunner:
    def test_jobs_expand_in_order(self) -> None:
        assert resolve(["daily"])[:2] == ["prices", "fx"]
        assert resolve(["prices", "daily"]).count("prices") == 1
        with pytest.raises(ValueError, match="unknown job"):
            resolve(["nope"])

    def test_run_records_results(self, settings: Settings, store: Store) -> None:
        ok, broken = Recorder(), Recorder(fail=True)
        report = run(
            settings,
            ["prices", "fx"],
            store=store,
            http=make_http(Router()),
            collectors={"prices": ok, "fx": broken},
            job="daily",
        )
        assert ok.runs == broken.runs == 1
        assert not report.ok
        record = store.read_json("state/last_run_daily.json")
        assert record["collectors"][1]["errors"] == ["run: RuntimeError: boom"]


class TestCli:
    @pytest.fixture
    def config(self, tmp_path: Path) -> Path:
        path = tmp_path / "sophron.yaml"
        path.write_text(
            f"storage: {{root: {tmp_path / 'store'}}}\n"
            "prices: {fx_pairs: []}\n"
            "news: {enabled: false}\n"
            "damodaran: {files: {}}\n"
            f"manual: {{directory: {tmp_path / 'backfill'}}}\n"
        )
        return path

    def test_run_check_and_query(self, config: Path) -> None:
        runner = CliRunner()
        result = runner.invoke(app, ["--config", str(config), "run", "all"])
        assert result.exit_code == 0, result.output
        assert "rows written" in result.output

        result = runner.invoke(app, ["--config", str(config), "tables"])
        assert result.exit_code == 0 and "prices_daily" in result.output

        result = runner.invoke(
            app, ["--config", str(config), "sql", "SELECT 42 AS answer", "--format", "csv"]
        )
        assert result.output.strip().splitlines() == ["answer", "42"]

        result = runner.invoke(app, ["--config", str(config), "check", "--today", "2026-11-26"])
        assert result.exit_code == 0, result.output

        result = runner.invoke(app, ["--config", str(config), "config"])
        assert "storage:" in result.output

    def test_configuration_errors_exit_with_code_2(self, tmp_path: Path) -> None:
        result = CliRunner().invoke(app, ["--config", str(tmp_path / "missing.yaml"), "tables"])
        assert result.exit_code == 2
        assert "configuration error" in result.output

    def test_nav_page_end_to_end(self, settings: Settings, store: Store, router: Router) -> None:
        router.add(NAV_PAGE_URL, fixture_bytes("prosus_nav_page.html"))
        report = run(settings, ["nav_page"], store=store, http=make_http(router))
        assert report.ok
        data = DataLayer(settings, store)
        nav = data.nav("prosus")
        assert nav["net_asset_value"].tolist() == [121.0e9]
        items = data.nav_items("prosus", on="2026-11-25", category="listed")
        assert "Tencent" in items["item"].tolist()
        assert data.stake("prosus", "tencent", method="published")["shares_held"].tolist() == [
            2_039_500_000
        ]
