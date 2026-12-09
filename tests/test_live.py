"""Smoke tests against the real sources. They are deselected by default; run them with

    uv run pytest -m live

Each test asks a source for as little as possible, writes to a temporary store and checks that
the answer still has the shape the parsers expect, so a changed page or API shows up here before
it breaks the scheduled refresh. The SEC test needs ``SOPHRON_SEC_USER_AGENT`` (SEC rejects
requests without contact details) and is skipped without it.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from sophron_data.api import DataLayer
from sophron_data.checks import run_checks
from sophron_data.collectors.base import Collector
from sophron_data.config import SEC_USER_AGENT_ENV, Settings
from sophron_data.ownership.wayback import WaybackNavCollector
from sophron_data.runner import RunReport, run
from sophron_data.storage import Store

pytestmark = pytest.mark.live

REPO = Path(__file__).resolve().parents[1]
TODAY = datetime.now(UTC).date()
NAV_PAGE_URL = "https://www.prosus.com/investors/investing-in-prosus/net-asset-value"
DAMODARAN_EUROPE = "https://pages.stern.nyu.edu/~adamodar/pc/datasets/waccEurope.xls"

PROSUS = {
    "id": "prosus",
    "name": "Prosus",
    "lei": "635400Z5LQ5F9OLVT688",
    "tickers": ["PRX.AS"],
    "news_query": '"Prosus"',  # news is collected only for companies with a query
}
TENCENT = {"id": "tencent", "name": "Tencent Holdings", "tickers": ["0700.HK"]}
APPLE = {"id": "apple", "name": "Apple", "sec_ticker": "AAPL"}
PROSUS_HOLDS_TENCENT = {
    "parent": "prosus",
    "nav_page": {"url": NAV_PAGE_URL},
    "investees": [{"company": "tencent", "nav_label": "Tencent", "price_currency": "HKD"}],
}


def live_settings(root: Path, **sections: Any) -> Settings:
    """Prosus holding Tencent with a month of prices; ``sections`` replace top-level sections."""
    config: dict[str, Any] = {
        "storage": {"root": str(root / "store")},
        "http": {"sec_user_agent": os.environ.get(SEC_USER_AGENT_ENV)},
        "companies": [PROSUS, TENCENT],
        "holdings": [PROSUS_HOLDS_TENCENT],
        "prices": {"start": (TODAY - timedelta(days=30)).isoformat(), "fx_pairs": ["HKD/USD"]},
        "news": {"lookback_days": 2, "tone_window_days": 4},
        "damodaran": {"files": {"Europe": DAMODARAN_EUROPE}},
        "manual": {"directory": str(root / "backfill")},
    }
    config.update(sections)
    return Settings.model_validate(config)


def collect(
    settings: Settings,
    names: list[str],
    *,
    job: str | None = None,
    collectors: dict[str, Collector] | None = None,
) -> tuple[RunReport, DataLayer]:
    store = Store.from_settings(settings)
    report = run(settings, names, store=store, job=job, collectors=collectors)
    return report, DataLayer(settings, store)


def problems(report: RunReport) -> dict[str, list[str]]:
    """Errors, and the warnings of supplementary collectors (which is where their failures go)."""
    found: dict[str, list[str]] = {}
    for result in report.results:
        messages = result.errors + (result.warnings if result.supplementary else [])
        if messages:
            found[result.collector] = messages
    return found


def days_old(day: pd.Timestamp) -> int:
    return (pd.Timestamp(TODAY) - day).days


def page_stake(data: DataLayer) -> pd.DataFrame:
    """The Tencent stake as printed on the NAV page."""
    published = data.stake("prosus", "tencent", method="published")
    return published[published["source"] == "prosus_nav_page"]


def enter_stake_from_a_month_ago(settings: Settings, shares_held: float) -> None:
    """Write a hand-entered share count, dated and published a month ago, to the backfill CSV."""
    template = (REPO / "backfill" / "holdings_stake.csv").read_text(encoding="utf-8")
    header = next(line for line in template.splitlines() if line and not line.startswith("#"))
    month_ago = (TODAY - timedelta(days=30)).isoformat()
    values = {
        "parent_id": "prosus",
        "investee_id": "tencent",
        "as_of_date": month_ago,
        "published_at": month_ago,
        "shares_held_m": f"{shares_held / 1e6:.3f}",
        "notes": "copied from the NAV page by the smoke test",
    }
    row = ",".join(values.get(column, "") for column in header.split(","))
    directory = Path(settings.manual.directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "holdings_stake.csv").write_text(template + row + "\n", encoding="utf-8")


@pytest.fixture(scope="module")
def daily(tmp_path_factory: pytest.TempPathFactory) -> tuple[RunReport, DataLayer]:
    """The daily market-data and ownership collectors, run once for the tests below.

    In a new store every share count was published today, so the computed stake series could
    only start today, and not at all before the Hong Kong close. The NAV page's count is then
    entered as if read from a report a month ago, which gives the series a month to check.
    """
    settings = live_settings(tmp_path_factory.mktemp("daily"))
    names = ["prices", "fx", "shares_outstanding", "nav_page", "quarterly_nav", "stakes"]
    report, data = collect(settings, names, job="daily")
    page = page_stake(data)
    if not page.empty:
        enter_stake_from_a_month_ago(settings, float(page["shares_held"].iloc[-1]))
        report.results.extend(run(settings, ["manual", "stakes"], store=data.store).results)
        data.refresh()
    return report, data


class TestDailyOwnershipPipeline:
    def test_run_without_errors(self, daily: tuple[RunReport, DataLayer]) -> None:
        report, _ = daily
        assert report.ok, problems(report)

    def test_prices_and_fx(self, daily: tuple[RunReport, DataLayer]) -> None:
        _, data = daily
        prices = data.prices(["PRX.AS", "0700.HK"])
        assert set(prices["ticker"]) == {"PRX.AS", "0700.HK"}
        assert prices["close"].gt(0).all()
        assert days_old(prices.groupby("ticker")["date"].max().min()) <= 6
        currencies = prices.groupby("ticker")["currency"].first().to_dict()
        assert currencies == {"PRX.AS": "EUR", "0700.HK": "HKD"}
        fx = data.fx("HKD/USD")
        assert fx["rate"].between(0.12, 0.14).all()  # the peg: 7.75 to 7.85 HKD per USD

    def test_shares_outstanding(self, daily: tuple[RunReport, DataLayer]) -> None:
        _, data = daily
        counts = data.table("shares_outstanding")
        tencent = counts[counts["company_id"] == "tencent"]
        assert not tencent.empty
        assert tencent["shares_outstanding"].between(5e9, 15e9).all()  # about 9 billion

    def test_nav_page(self, daily: tuple[RunReport, DataLayer]) -> None:
        _, data = daily
        nav = data.nav("prosus", source="prosus_nav_page")
        assert len(nav) == 1
        statement = nav.iloc[0]
        assert days_old(statement["as_of_date"]) <= 7
        assert statement["net_asset_value"] > 50e9
        assert statement["shares_in_issue"] > 1e9
        items = data.nav_items("prosus", category="listed", source="prosus_nav_page")
        assert "Tencent" in items["item"].tolist()
        page = page_stake(data)
        assert len(page) == 1
        assert page["shares_held"].between(1e9, 3e9).all()
        assert page["fx_rate"].between(0.12, 0.14).all()  # USD per HKD implied by the page

    def test_quarterly_workbook(self, daily: tuple[RunReport, DataLayer]) -> None:
        _, data = daily
        nav = data.nav("prosus", source="prosus_quarterly_nav")
        assert len(nav) >= 8  # quarter ends from September 2021
        assert nav["as_of_date"].min() <= pd.Timestamp("2022-12-31")
        assert nav["net_asset_value"].gt(0).all()
        stakes = data.stake("prosus", "tencent", method="published")
        assert (stakes["source"] == "prosus_quarterly_nav").sum() >= 8

    def test_computed_stake(self, daily: tuple[RunReport, DataLayer]) -> None:
        _, data = daily
        computed = data.stake("prosus", "tencent")
        bars = data.prices("0700.HK")
        page = page_stake(data).iloc[-1]
        assert len(computed) == len(bars), (
            f"computed stake on {len(computed)} of {len(bars)} trading days "
            f"({bars['date'].min():%Y-%m-%d} to {bars['date'].max():%Y-%m-%d}); "
            f"NAV page dated {page['as_of_date']:%Y-%m-%d}"
        )
        first = json.loads(computed["inputs"].iloc[0])
        assert first["shares_held"]["source"] == "manual"  # the only count public back then
        assert computed["stake_value"].tail(5).notna().all()
        latest = computed.iloc[-1]
        assert latest["pct_owned"] == pytest.approx(0.22, abs=0.12)
        assert latest["stake_value"] == pytest.approx(page["stake_value"], rel=0.15)

    def test_checks(self, daily: tuple[RunReport, DataLayer]) -> None:
        _, data = daily
        failed = [r for r in run_checks(data, TODAY) if r.status == "fail"]
        assert not failed, failed


def test_gdelt_news(tmp_path: Path) -> None:
    settings = live_settings(tmp_path, companies=[PROSUS], holdings=[])
    report, data = collect(settings, ["news"])
    found = problems(report)
    if any("RateLimitedError" in m for m in found.get("news", [])):
        pytest.skip(f"GDELT rate-limited this machine: {found['news']}")
    assert not found, found
    articles = data.news("prosus")
    assert not articles.empty
    assert articles["url"].str.startswith("http").all()
    payloads = data.store.raw_files("gdelt", "timelinetone", "prosus")
    answer = data.store.read_raw(payloads[-1])[:300] if payloads else b"(nothing saved)"
    assert not data.tone("prosus").empty, f"no complete day of tone in {answer!r}"


@pytest.mark.skipif(
    not os.environ.get(SEC_USER_AGENT_ENV),
    reason=f"SEC requires contact details: set {SEC_USER_AGENT_ENV}",
)
def test_sec_edgar(tmp_path: Path) -> None:
    settings = live_settings(
        tmp_path, companies=[APPLE], holdings=[], edgar={"taxonomies": ["us-gaap", "dei"]}
    )
    report, data = collect(settings, ["edgar"])
    assert report.ok, problems(report)
    assert len(data.filings("apple", forms="10-K")) >= 3
    shares = data.facts("apple", concepts="EntityCommonStockSharesOutstanding", taxonomy="dei")
    assert shares.sort_values("period_end")["value"].iloc[-1] > 1e10  # after the 2020 split
    assert set(shares["published_at_basis"]) == {"filing_date"}


def test_esef_filings(tmp_path: Path) -> None:
    settings = live_settings(tmp_path, companies=[PROSUS], holdings=[])
    report, data = collect(settings, ["esef"])
    assert report.ok, problems(report)
    assert len(data.filings("prosus")) >= 2  # annual reports since 2021
    profit = data.facts("prosus", concepts="ProfitLoss", taxonomy="ifrs-full", numeric_only=True)
    assert not profit.empty
    assert set(profit["unit"]) == {"USD"}


def test_damodaran(tmp_path: Path) -> None:
    settings = live_settings(tmp_path, companies=[], holdings=[])
    report, data = collect(settings, ["damodaran"])
    assert report.ok, problems(report)
    wacc = data.cost_of_capital(region="Europe", metric="cost_of_capital")
    assert len(wacc) > 50  # one row per industry
    assert wacc["value"].dropna().between(0, 0.5).all()  # fractions, not percentages
    assert not data.cost_of_capital(region="Europe", industry="software").empty


def test_wayback_capture(tmp_path: Path) -> None:
    settings = live_settings(tmp_path)
    recent = WaybackNavCollector(start=TODAY - timedelta(days=120), limit=1)
    report, data = collect(settings, ["nav_wayback"], collectors={"nav_wayback": recent})
    assert not problems(report), problems(report)
    nav = data.nav("prosus", source="prosus_nav_page_wayback")
    assert len(nav) == 1
    assert nav["net_asset_value"].iloc[0] > 50e9
