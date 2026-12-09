"""The generic layer: the table contract, entity lookups, `get`, the source interface and
registry, the observations table, and the agent skill that documents them."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from typer.testing import CliRunner

from conftest import Router, make_http
from sophron_data.api import DataLayer, UnknownEntityError
from sophron_data.cli import app
from sophron_data.collectors.base import Collector, CollectorResult, RunContext
from sophron_data.config import Company, Settings
from sophron_data.ownership.manual import ManualCollector, ManualDataError, load_observations
from sophron_data.provenance import PublishedBasis
from sophron_data.runner import COLLECTORS, JOBS, SOURCES, describe_sources
from sophron_data.schemas import (
    COMPANY,
    FX_DAILY,
    NEWS_ARTICLES,
    OBSERVATIONS,
    PRICES_DAILY,
    TABLES,
    TICKER,
    Column,
    SchemaError,
    TableSpec,
)
from sophron_data.storage import Store

REPO = Path(__file__).resolve().parents[1]
SKILL = REPO / ".claude" / "skills" / "sophron-data"
RETRIEVED = datetime(2026, 11, 25, 19, tzinfo=UTC)


def provenance(day: date, source: str = "yfinance", basis: str = "trade_date") -> dict[str, Any]:
    return {
        "source": source,
        "published_at": day,
        "published_at_basis": basis,
        "retrieved_at": RETRIEVED,
        "collector_version": "test/0",
    }


def bar(ticker: str, day: date, close: float) -> dict[str, Any]:
    return {"ticker": ticker, "date": day, "close": close, "currency": "X", **provenance(day)}


@pytest.fixture
def data(settings: Settings, store: Store) -> DataLayer:
    store.append(
        PRICES_DAILY,
        pd.DataFrame(
            [
                bar("PRX.AS", date(2026, 11, 23), 30.0),
                bar("PRX.AS", date(2026, 11, 24), 31.0),
                bar("0700.HK", date(2026, 11, 24), 340.0),
                bar("OLD.L", date(2026, 11, 24), 1.0),  # stored, no longer configured
            ]
        ),
    )
    store.append(
        FX_DAILY,
        pd.DataFrame(
            [
                {"base": "HKD", "quote": "USD", "date": date(2026, 11, 24), "rate": 0.128}
                | provenance(date(2026, 11, 24))
            ]
        ),
    )
    store.append(
        NEWS_ARTICLES,
        pd.DataFrame(
            [
                {
                    "company_id": "tencent",
                    "query": "q",
                    "url": f"https://news.example/{hour}",
                    "seen_at": datetime(2026, 11, 24, hour, tzinfo=UTC),
                    **provenance(date(2026, 11, 24), "gdelt", "article_seen"),
                }
                for hour in (1, 23)
            ]
        ),
    )
    return DataLayer(settings, store)


class TestTableContract:
    def test_every_table_declares_entity_date_and_order(self) -> None:
        for spec in TABLES.values():
            assert spec.entity, spec.name
            assert set(spec.order_by) >= set(spec.key), spec.name
            assert spec.order_by[: len(spec.entity)] == spec.entity, spec.name
        assert PRICES_DAILY.entity_kind == TICKER and FX_DAILY.entity_label == "base/quote"
        assert NEWS_ARTICLES.order_by == ("company_id", "seen_at", "url")

    def test_entity_columns_must_exist(self) -> None:
        with pytest.raises(SchemaError, match="entity refers to unknown columns"):
            TableSpec(
                "t",
                "",
                (Column("company_id", PRICES_DAILY.columns[0].type),),
                key=("company_id",),
                entity=("nope",),
                entity_kind=COMPANY,
            )

    def test_published_at_basis_must_be_known(self) -> None:
        row = bar("PRX.AS", date(2026, 11, 24), 1.0) | {"published_at_basis": "guess"}
        with pytest.raises(SchemaError, match="unknown published_at_basis"):
            PRICES_DAILY.conform(pd.DataFrame([row]))

    def test_an_empty_batch_is_not_an_error(self, store: Store) -> None:
        assert store.append(OBSERVATIONS, pd.DataFrame()).written == 0


class TestCompanies:
    def test_find_by_id_ticker_or_sec_ticker(self, settings: Settings) -> None:
        assert settings.find_company("Tencent") == (settings.company("tencent"), "id")
        assert settings.find_company("0700.hk") == (settings.company("tencent"), "0700.HK")
        assert settings.find_company("aapl") == (settings.company("apple"), "AAPL")
        assert settings.find_company("nobody") is None

    def test_listings_include_investee_overrides(self) -> None:
        settings = Settings.model_validate(
            {
                "companies": [
                    {"id": "p", "name": "P"},
                    {"id": "t", "name": "T", "tickers": ["T.HK"]},
                ],
                "holdings": [
                    {
                        "parent": "p",
                        "investees": [{"company": "t", "nav_label": "T", "ticker": "TCEHY"}],
                    }
                ],
            }
        )
        assert settings.listings("t") == ["T.HK", "TCEHY"]

    def test_identifiers_by_scheme(self) -> None:
        company = Company.model_validate(
            {
                "id": "x",
                "name": "X",
                "cik": 320193,
                "tickers": ["X1", "X2"],
                "ids": {"isin": "US0378331005", "permid": 4295905573},
            }
        )
        assert company.identifier("cik") == "320193"
        assert company.identifier("ticker") == "X1"
        assert company.identifier("isin") == "US0378331005"
        assert company.identifier("permid") == "4295905573"  # numbers become text
        assert company.identifier("figi") is None
        assert str(company) == "x"


class TestGet:
    def test_company_ids_find_their_listings(self, data: DataLayer) -> None:
        frame = data.get("prices_daily", ["prosus", "tencent"])
        assert frame[["ticker", "close"]].values.tolist() == [
            ["0700.HK", 340.0],
            ["PRX.AS", 30.0],
            ["PRX.AS", 31.0],
        ]
        assert data.prices("tencent")["ticker"].tolist() == ["0700.HK"]

    def test_tickers_find_their_company(self, data: DataLayer) -> None:
        assert len(data.get("news_articles", "0700.HK")) == 2
        assert len(data.get("prices_daily", "prx.as")) == 2

    def test_stored_values_that_are_not_configured(self, data: DataLayer) -> None:
        assert data.get("prices_daily", "OLD.L")["close"].tolist() == [1.0]
        assert data.get("fx_daily", "hkd/usd")["rate"].tolist() == [0.128]

    def test_unknown_names_raise_with_suggestions(self, data: DataLayer) -> None:
        with pytest.raises(UnknownEntityError, match=r"Did you mean tencent\?"):
            data.get("prices_daily", "tencnet")
        with pytest.raises(UnknownEntityError, match="HKD/USD"):
            data.get("fx_daily", "HKD/EUR")

    def test_a_known_company_without_data_is_empty(self, data: DataLayer) -> None:
        assert data.get("prices_daily", "apple").empty  # configured, no listing
        assert data.get("news_articles", "prosus").empty
        assert data.get("prices_daily", []).empty

    def test_dates_filters_columns_and_where(self, data: DataLayer) -> None:
        frame = data.get(
            "prices_daily",
            "prosus",
            start="2026-11-24",
            end=date(2026, 11, 24),
            columns=["date", "close"],
        )
        assert frame.to_dict("records") == [{"date": pd.Timestamp("2026-11-24"), "close": 31.0}]
        assert len(data.get("prices_daily", ticker=["PRX.AS", "OLD.L"], close=31.0)) == 1
        assert len(data.get("prices_daily", where="close > 100")) == 1
        assert len(data.get("prices_daily", source=None)) == 4  # None filters nothing

    def test_timestamp_date_columns_cover_whole_days(self, data: DataLayer) -> None:
        assert len(data.get("news_articles", "tencent", start="2026-11-24", end="2026-11-24")) == 2

    def test_bad_columns_are_named(self, data: DataLayer) -> None:
        with pytest.raises(ValueError, match=r"has no column 'tickr'.*ticker"):
            data.get("prices_daily", tickr="PRX.AS")
        with pytest.raises(ValueError, match="no date column"):
            data.get("cost_of_capital", start="2026-01-01")

    def test_versions(self, data: DataLayer) -> None:
        data.store.append(
            PRICES_DAILY,
            pd.DataFrame(
                [
                    bar("PRX.AS", date(2026, 11, 24), 31.5)
                    | {"retrieved_at": datetime(2026, 11, 26, tzinfo=UTC)}
                ]
            ),
        )
        data.refresh()
        assert data.get("prices_daily", "prosus", start="2026-11-24")["close"].tolist() == [31.5]
        assert len(data.get("prices_daily", "prosus", history=True)) == 3
        known = data.get("prices_daily", "prosus", known_at="2026-11-25T23:00:00+00:00")
        assert known["close"].tolist() == [30.0, 31.0]


class TestDiscovery:
    def test_tables(self, data: DataLayer) -> None:
        tables = data.tables().set_index("table")
        assert tables.loc["prices_daily", "entity"] == "ticker"
        assert tables.loc["fx_daily", "entity_kind"] == "fx_pair"
        assert tables.loc["observations", "date_column"] == "date"
        assert tables.loc["prices_daily", "rows_stored"] == 4

    def test_entities(self, data: DataLayer) -> None:
        entities = data.entities().set_index("company_id")
        assert entities.loc["tencent", "tickers"] == ["0700.HK"]
        assert entities.loc["tencent", "held_by"] == ["prosus"]
        assert entities.loc["prosus", "holds"] == ["tencent"]
        assert entities.loc["apple", "sec_ticker"] == "AAPL"

    def test_coverage(self, data: DataLayer) -> None:
        tencent = data.coverage("tencent")
        assert tencent[["table", "entity", "rows"]].values.tolist() == [
            ["prices_daily", "0700.HK", 1],
            ["news_articles", "tencent", 2],
        ]
        assert set(tencent["company_id"]) == {"tencent"}
        assert tencent["last_date"].tolist() == [pd.Timestamp("2026-11-24")] * 2
        everything = data.coverage()
        assert {"OLD.L", "HKD/USD", "PRX.AS"} <= set(everything["entity"])
        assert data.coverage("HKD/USD")["table"].tolist() == ["fx_daily"]
        with pytest.raises(UnknownEntityError, match="nobody"):
            data.coverage("nobody")
        with pytest.raises(UnknownEntityError, match=r"Did you mean tencent\?"):
            data.coverage("tencnet")


class Flaky(Collector[str]):
    name = "flaky"
    requires = "letters"

    def __init__(self, letters: list[str]) -> None:
        super().__init__()
        self.letters = letters
        self.collected: list[str] = []

    def targets(self, ctx: RunContext) -> list[str]:
        return self.letters

    def label(self, target: str) -> str:
        return f"letter {target}"

    def collect(self, ctx: RunContext, result: CollectorResult, target: str, *, full: bool) -> None:
        if target == "b":
            raise RuntimeError("broken")
        self.collected.append(target)


class TestSourceInterface:
    def test_one_failing_target_does_not_stop_the_others(self, ctx: RunContext) -> None:
        collector = Flaky(["a", "b", "c"])
        result = collector.run(ctx)
        assert collector.collected == ["a", "c"]
        assert result.errors == ["letter b: RuntimeError: broken"]

    def test_nothing_to_collect_is_a_warning(self, ctx: RunContext) -> None:
        result = Flaky([]).run(ctx)
        assert result.ok and result.warnings == ["nothing to collect: no letters configured"]

    def test_registry(self) -> None:
        names = [cls.name for cls in SOURCES]
        assert len(names) == len(set(names)) == len(COLLECTORS)
        for cls in SOURCES:
            assert cls.tables, cls.name
            assert all(TABLES[spec.name] is spec for spec in cls.tables), cls.name
            assert cls.requires != "targets", cls.name
            assert set(cls.jobs) <= {"daily", "weekly"}, cls.name
        written = {spec.name for cls in SOURCES for spec in cls.tables}
        assert written == set(TABLES)  # every table has a source
        assert JOBS["daily"] == (
            "prices",
            "fx",
            "shares_outstanding",
            "nav_page",
            "quarterly_nav",
            "manual",
            "stakes",
            "news",
        )
        assert JOBS["weekly"] == ("edgar", "esef", "damodaran", "manual", "stakes")
        assert "nav_wayback" not in JOBS["all"]
        assert {row["source"] for row in describe_sources()} == set(names)


# --- The worked example of the skill's "adding a source" recipe -------------------------------

EXAMPLE_SOURCE = "example_api"
EXAMPLE_URL = "https://api.example.com/v1/companies/{symbol}/kpis"


class ExampleKpiCollector(Collector[Company]):
    """KPIs of every company with an ``example`` id (see reference/adding-a-source.md)."""

    name = "example_kpis"
    tables = (OBSERVATIONS,)
    jobs = ("weekly",)
    requires = "companies with ids.example"

    def targets(self, ctx: RunContext) -> list[Company]:
        return [c for c in ctx.settings.companies if c.identifier("example")]

    def collect(
        self, ctx: RunContext, result: CollectorResult, company: Company, *, full: bool
    ) -> None:
        url = EXAMPLE_URL.format(symbol=company.identifier("example"))
        body = ctx.http.get_bytes(url)
        raw, retrieved_at = ctx.save_raw(
            source=EXAMPLE_SOURCE, dataset="kpis", key=company.id, payload=body, extension="json"
        )
        frame = parse_kpis(json.loads(body), company_id=company.id).assign(
            source=EXAMPLE_SOURCE,
            source_url=url,
            published_at_basis=PublishedBasis.STATED.value,
            retrieved_at=retrieved_at,
            collector_version=self.version,
            raw_ref=raw.path,
        )
        self.write(ctx, result, OBSERVATIONS, frame)


def parse_kpis(payload: dict[str, Any], *, company_id: str) -> pd.DataFrame:
    rows = [
        {
            "company_id": company_id,
            "metric": item["name"],
            "date": date.fromisoformat(item["period_end"]),
            "value": float(item["value"]),
            "unit": item.get("unit"),
            "published_at": date.fromisoformat(item["published"]),
        }
        for item in payload["kpis"]
    ]
    columns = ["company_id", "metric", "date", "value", "unit", "published_at"]
    return pd.DataFrame(rows, columns=columns)


class TestAddingASource:
    def test_the_recipe_end_to_end(self, settings: Settings, store: Store) -> None:
        companies = [c.model_dump() for c in settings.companies]
        companies[0]["ids"] = {"example": "PRX"}
        settings = settings.model_copy(
            update={"companies": [Company.model_validate(c) for c in companies]}
        )
        answer = {
            "kpis": [
                {
                    "name": "gross_margin",
                    "period_end": "2026-09-30",
                    "value": 0.42,
                    "unit": "ratio",
                    "published": "2026-11-24",
                }
            ]
        }
        router = Router().add("https://api.example.com/", json.dumps(answer))
        ctx = RunContext(settings=settings, store=store, http=make_http(router), run_id="t")
        result = ExampleKpiCollector().run(ctx)  # registered sources run with `sophron-data run`
        assert result.ok, result.errors
        assert router.urls() == ["https://api.example.com/v1/companies/PRX/kpis"]
        data = DataLayer(settings, store)
        kpis = data.get("observations", "PRX.AS", metric="gross_margin")
        assert kpis[["company_id", "value", "source"]].values.tolist() == [
            ["prosus", 0.42, "example_api"]
        ]
        assert data.get("observations", "prosus", as_of="2026-11-23").empty


class TestObservationsBackfill:
    HEADER = "company_id,metric,date,published_at,value,scale,unit,value_text,source_url,notes\n"

    def load(self, settings: Settings, lines: str) -> pd.DataFrame:
        content = (self.HEADER + lines).encode()
        return load_observations(content, settings, provenance(date(2026, 1, 1), "manual"))

    def test_values_are_scaled_to_full_units(self, settings: Settings) -> None:
        frame = self.load(
            settings,
            "prosus,net_cash,2026-09-30,2026-11-24,15.2,billion,USD,,,\n"
            "tencent,moat_rating,2026-10-01,2026-10-15,,,,wide,https://r.example/moat.pdf,\n",
        )
        assert frame["value"].tolist()[0] == pytest.approx(15.2e9)
        assert pd.isna(frame["value"].tolist()[1])
        assert frame["value_text"].fillna("").tolist() == ["", "wide"]
        assert frame["published_at_basis"].unique().tolist() == ["document_date"]

    @pytest.mark.parametrize(
        ("line", "message"),
        [
            ("prosus,Net Cash,2026-09-30,2026-11-24,1,,,,,", "snake_case"),
            ("prosus,net_cash,2026-09-30,2026-11-24,1,lots,,,,", "scale"),
            ("prosus,net_cash,2026-09-30,2026-11-24,,,,,,", "a value or a value_text"),
            ("nobody,net_cash,2026-09-30,2026-11-24,1,,,,,", "not a configured company"),
        ],
    )
    def test_errors_name_the_line(self, settings: Settings, line: str, message: str) -> None:
        with pytest.raises(ManualDataError, match=f"observations.csv line 2.*{message}"):
            self.load(settings, line + "\n")

    def test_estimate_revisions_are_versions(self, ctx: RunContext, backfill_dir: Path) -> None:
        (backfill_dir / "observations.csv").write_text(
            self.HEADER
            + "prosus,eps_estimate,2027-03-31,2026-06-15,1.5,,USD,,,first estimate\n"
            + "prosus,eps_estimate,2027-03-31,2026-11-24,1.7,,USD,,,revised\n"
        )
        assert ManualCollector().run(ctx).ok
        data = DataLayer(ctx.settings, ctx.store)
        assert data.observations("prosus", metric="eps_estimate")["value"].tolist() == [1.7]
        known = data.observations("prosus", metric="eps_estimate", as_of="2026-07-01")
        assert known["value"].tolist() == [1.5]
        history = data.get("observations", "prosus", metric="eps_estimate", history=True)
        assert sorted(history["value"]) == [1.5, 1.7]

    def test_the_collector_loads_the_file(self, ctx: RunContext, backfill_dir: Path) -> None:
        (backfill_dir / "observations.csv").write_text(
            self.HEADER + "prosus,target_price,2026-11-20,2026-11-20,40,,EUR,,,broker note\n"
        )
        result = ManualCollector().run(ctx)
        assert result.ok and result.written == {"observations": 1}
        data = DataLayer(ctx.settings, ctx.store)
        assert data.observations("prosus", metric="target_price")["value"].tolist() == [40.0]


class TestCli:
    @pytest.fixture
    def config(self, tmp_path: Path, data: DataLayer) -> Path:
        path = tmp_path / "sophron.yaml"
        path.write_text(
            f"storage: {{root: {data.store.url}}}\n"
            "companies:\n"
            "  - {id: prosus, name: Prosus, tickers: [PRX.AS]}\n"
            "  - {id: tencent, name: Tencent, tickers: [0700.HK]}\n"
        )
        return path

    def invoke(self, config: Path, *args: str) -> Any:
        return CliRunner().invoke(app, ["--config", str(config), *args])

    def test_get(self, config: Path) -> None:
        result = self.invoke(
            config, "get", "prices_daily", "tencent", "prosus", "--start", "2026-11-24",
            "--columns", "ticker,close", "--format", "csv",
        )  # fmt: skip
        assert result.exit_code == 0, result.output
        assert result.output.splitlines() == ["ticker,close", "0700.HK,340.0", "PRX.AS,31.0"]
        result = self.invoke(config, "get", "prices_daily", "-f", "close=30.0", "--format", "json")
        assert json.loads(result.output)[0]["ticker"] == "PRX.AS"

    def test_get_reports_unknown_names(self, config: Path) -> None:
        result = self.invoke(config, "get", "prices_daily", "tencnet")
        assert result.exit_code == 1
        assert "Did you mean tencent?" in result.output

    def test_discovery_commands(self, config: Path) -> None:
        assert "0700.HK" in self.invoke(config, "entities").output
        assert "news_articles" in self.invoke(config, "coverage", "tencent").output
        assert "collects for" in self.invoke(config, "sources").output
        tables = self.invoke(config, "tables").output
        assert "entity_kind" in tables and "observations" in tables


class TestSkill:
    """The agent skill must keep up with the code it documents."""

    def test_front_matter(self) -> None:
        text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        front = re.match(r"---\nname: (\S+)\ndescription: (.+?)\n---\n", text, re.DOTALL)
        assert front is not None
        assert front.group(1) == "sophron-data"
        assert len(front.group(2)) <= 1024
        assert len(text.splitlines()) < 500

    def test_every_table_is_documented(self) -> None:
        reference = (SKILL / "reference" / "tables.md").read_text(encoding="utf-8")
        for name in TABLES:
            assert f"`{name}`" in reference, name

    def test_documented_calls_exist(self) -> None:
        text = "\n".join(p.read_text(encoding="utf-8") for p in SKILL.rglob("*.md"))
        for method in set(re.findall(r"\bdata\.([a-z_]+)\(", text)):
            assert hasattr(DataLayer, method), f"data.{method}() is documented but missing"
        commands = {c.name or getattr(c.callback, "__name__", "") for c in app.registered_commands}
        used = re.findall(r"`(?:uv run )?sophron-data ([a-z-]+)", text)
        used += re.findall(r"^\s*(?:uv run )?sophron-data ([a-z-]+)", text, re.MULTILINE)
        for command in set(used):
            assert command in commands | {"nav"}, f"sophron-data {command} is documented"
