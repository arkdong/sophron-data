"""Prices, FX and shares outstanding (provider interface), GDELT news and Damodaran."""

from __future__ import annotations

import io
from datetime import UTC, date, datetime, timedelta

import httpx
import openpyxl
import pandas as pd
import pytest

from conftest import NOW, Clock, Router, fixture_bytes
from sophron_data.collectors.base import RunContext
from sophron_data.collectors.damodaran import DamodaranCollector, metric_name, parse_wacc_workbook
from sophron_data.collectors.gdelt import (
    GdeltCollector,
    parse_articles,
    parse_response,
    parse_tone,
    window_start,
    windows,
)
from sophron_data.collectors.prices import (
    BAR_COLUMNS,
    FxCollector,
    PriceHistory,
    PricesCollector,
    SharesHistory,
    SharesOutstandingCollector,
    bars_from_yfinance,
    completed_bars,
    has_new_actions,
)
from sophron_data.http import RateLimitedError
from sophron_data.provenance import PublishedBasis
from sophron_data.schemas import COST_OF_CAPITAL, FX_DAILY, PRICES_DAILY, SHARES_OUTSTANDING


def bars(days: list[date], close: float = 100.0, **columns: list[float]) -> pd.DataFrame:
    frame = pd.DataFrame({"date": days})
    for name in BAR_COLUMNS:
        frame[name] = columns.get(
            name, [0.0 if name in ("dividends", "stock_splits") else close] * len(days)
        )
    return frame


def weekdays(start: date, end: date) -> list[date]:
    return [d.date() for d in pd.bdate_range(start, end)]


class FakeProvider:
    """Serves a fixed daily series; ``history`` calls are recorded."""

    source = "fake"

    def __init__(self, series: dict[str, pd.DataFrame], currency: str = "HKD") -> None:
        self.series = series
        self.currency = currency
        self.calls: list[tuple[str, date, date]] = []
        self.shares: dict[str, pd.DataFrame] = {}

    def history(self, symbol: str, start: date, end: date) -> PriceHistory:
        self.calls.append((symbol, start, end))
        frame = self.series[symbol]
        window = frame[(frame["date"] >= start) & (frame["date"] < end)].reset_index(drop=True)
        return PriceHistory(symbol, window, currency=self.currency, timezone="Asia/Hong_Kong")

    def shares_outstanding(self, symbol: str, start: date, end: date) -> SharesHistory:
        points = self.shares[symbol]
        return SharesHistory(symbol, points[(points["date"] >= start) & (points["date"] < end)])


class TestBars:
    def test_yfinance_frames_are_normalised(self) -> None:
        index = pd.DatetimeIndex(["2026-11-23", "2026-11-24"]).tz_localize("Asia/Hong_Kong")
        frame = pd.DataFrame(
            {
                "Open": [1.0, 2.0],
                "High": [1, 2],
                "Low": [1, 2],
                "Close": [1.5, 2.5],
                "Adj Close": [1.4, 2.4],
                "Volume": [10, 20],
                "Dividends": [0.0, 0.5],
                "Stock Splits": [0.0, 0.0],
            },
            index=index,
        )
        result = bars_from_yfinance(frame)
        assert result["date"].tolist() == [date(2026, 11, 23), date(2026, 11, 24)]
        assert result["adj_close"].tolist() == [1.4, 2.4]
        assert bars_from_yfinance(None).empty

    def test_an_open_session_is_left_out(self) -> None:
        days = [date(2026, 11, 24), date(2026, 11, 25)]
        history = PriceHistory("PRX.AS", bars(days), timezone="Europe/Amsterdam")
        during = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
        assert completed_bars(history, during)["date"].tolist() == [date(2026, 11, 24)]
        closed = PriceHistory(
            "PRX.AS",
            bars(days),
            timezone="Europe/Amsterdam",
            session_end=datetime(2026, 11, 25, 16, 30, tzinfo=UTC),
        )
        after = datetime(2026, 11, 25, 18, 30, tzinfo=UTC)
        assert completed_bars(closed, after)["date"].tolist() == days

    def test_new_actions_are_detected(self) -> None:
        days = [date(2026, 11, 24), date(2026, 11, 25)]
        stored = bars(days)
        fetched = bars(days, dividends=[0.0, 1.2])
        assert has_new_actions(fetched, stored)
        assert not has_new_actions(fetched, fetched)


class TestPricesCollector:
    def test_first_run_loads_history_then_updates_incrementally(
        self, ctx: RunContext, clock: Clock
    ) -> None:
        series = bars(weekdays(date(2026, 1, 1), date(2026, 12, 31)))
        provider = FakeProvider({"PRX.AS": series, "0700.HK": series})
        collector = PricesCollector(provider)

        result = collector.run(ctx)
        assert result.ok, result.errors
        stored = ctx.store.read(PRICES_DAILY)
        assert stored["date"].max() == date(
            2026, 11, 25
        )  # 18:30 UTC is 02:30 in Hong Kong next day
        assert stored["published_at_basis"].unique().tolist() == [PublishedBasis.TRADE_DATE.value]
        assert provider.calls[0][1] == date(2026, 1, 1)

        clock.advance(days=1)
        collector.run(ctx)
        assert provider.calls[-1][1] == date(2026, 11, 25) - timedelta(days=7)
        assert ctx.store.read(PRICES_DAILY, columns=["date"])["date"].max() == date(2026, 11, 26)

    def test_a_new_dividend_triggers_a_full_refetch(self, ctx: RunContext, clock: Clock) -> None:
        days = weekdays(date(2026, 1, 1), date(2026, 12, 31))
        provider = FakeProvider({"PRX.AS": bars(days), "0700.HK": bars(days)})
        PricesCollector(provider).run(ctx)
        dividends = [1.0 if d == date(2026, 11, 26) else 0.0 for d in days]
        adjusted = [99.0 if d < date(2026, 11, 26) else 100.0 for d in days]
        provider.series["PRX.AS"] = bars(days, dividends=dividends, adj_close=adjusted)
        clock.advance(days=1)
        provider.calls.clear()
        PricesCollector(provider).run(ctx)
        starts = [start for symbol, start, _ in provider.calls if symbol == "PRX.AS"]
        assert starts == [date(2026, 11, 18), date(2026, 1, 1)]
        latest = ctx.store.read_latest(PRICES_DAILY, filter=None)
        old = latest[(latest["ticker"] == "PRX.AS") & (latest["date"] == date(2026, 3, 2))]
        assert old["adj_close"].tolist() == [99.0]

    def test_failures_are_per_symbol(self, ctx: RunContext) -> None:
        provider = FakeProvider({"PRX.AS": bars(weekdays(date(2026, 1, 1), date(2026, 2, 1)))})
        result = PricesCollector(provider).run(ctx)
        assert any("0700.HK" in error for error in result.errors)
        assert result.written["prices_daily"] > 0


class TestFxAndShares:
    def test_fx_rates_use_the_close(self, ctx: RunContext) -> None:
        days = weekdays(date(2026, 11, 2), date(2026, 11, 30))
        provider = FakeProvider({"HKDUSD=X": bars(days, close=0.1285)})
        result = FxCollector(provider).run(ctx)
        assert result.ok, result.errors
        stored = ctx.store.read(FX_DAILY)
        assert set(stored["rate"]) == {0.1285}
        assert stored[["base", "quote"]].drop_duplicates().values.tolist() == [["HKD", "USD"]]

    def test_shares_outstanding_for_investees(self, ctx: RunContext) -> None:
        provider = FakeProvider({})
        provider.shares["0700.HK"] = pd.DataFrame(
            {"date": [date(2026, 6, 30), date(2026, 9, 30)], "shares_outstanding": [9.2e9, 9.15e9]}
        )
        result = SharesOutstandingCollector(provider).run(ctx)
        assert result.ok, result.errors
        stored = ctx.store.read(SHARES_OUTSTANDING)
        assert stored["company_id"].unique().tolist() == ["tencent"]
        assert stored["published_at_basis"].unique().tolist() == ["stated"]


class TestGdelt:
    def test_articles(self) -> None:
        document = parse_response(fixture_bytes("gdelt", "artlist_prosus.json"), "u")
        frame = parse_articles(
            document,
            company_id="prosus",
            query='"Prosus"',
            source_url="u",
            retrieved_at=NOW,
            collector_version="news/test",
            raw_ref=None,
        )
        assert len(frame) == 2
        first = frame.iloc[0]
        assert first["seen_at"] == datetime(2026, 11, 25, 14, 15, tzinfo=UTC)
        assert first["published_at"] == date(2026, 11, 25)
        assert pd.isna(frame.iloc[1]["social_image"])

    def test_rate_limit_notice_is_an_error(self) -> None:
        with pytest.raises(RateLimitedError):
            parse_response(fixture_bytes("gdelt", "rate_limited.txt"), "u")
        with pytest.raises(ValueError, match="did not return JSON"):
            parse_response(b"The specified phrase is too short.", "u")
        assert parse_response(b"", "u") == {}

    def test_tone_is_averaged_per_complete_day(self) -> None:
        document = {
            "timeline": [
                {
                    "series": "Average Tone",
                    "data": [
                        {"date": "20261115T120000Z", "value": 5.0},  # first, partial day
                        {"date": "20261120T000000Z", "value": -2.0},
                        {"date": "20261120T120000Z", "value": 0.0},  # no coverage
                        {"date": "20261120T180000Z", "value": -1.0},
                        {"date": "20261125T060000Z", "value": 3.0},  # today, incomplete
                    ],
                }
            ]
        }
        frame = parse_tone(
            document,
            company_id="prosus",
            query='"Prosus"',
            after=date(2026, 11, 15),
            before=date(2026, 11, 25),
            source_url="u",
            retrieved_at=NOW,
            collector_version="news/test",
            raw_ref=None,
        )
        assert frame[["date", "avg_tone", "n_points"]].to_dict("records") == [
            {"date": date(2026, 11, 20), "avg_tone": -1.5, "n_points": 2}
        ]

    def test_windows(self) -> None:
        now = NOW
        start = window_start(now, None, lookback=timedelta(days=3), overlap=timedelta(hours=6))
        assert start == now - timedelta(days=3)
        last = now - timedelta(hours=2)
        assert window_start(
            now, last, lookback=timedelta(days=3), overlap=timedelta(hours=6)
        ) == last - timedelta(hours=6)
        chunks = list(windows(now - timedelta(days=7), now, timedelta(days=3)))
        assert len(chunks) == 3 and chunks[0][1] == now and chunks[-1][0] == now - timedelta(days=7)

    def test_failures_are_warnings(self, ctx: RunContext, router: Router) -> None:
        router.add("https://api.gdeltproject.org", fixture_bytes("gdelt", "rate_limited.txt"))
        result = GdeltCollector().run(ctx)
        assert result.ok and result.supplementary
        assert result.warnings

    def test_collects_articles(self, ctx: RunContext, router: Router) -> None:
        def answer(request: httpx.Request) -> httpx.Response:
            if request.url.params["mode"] == "ArtList":
                return httpx.Response(200, content=fixture_bytes("gdelt", "artlist_prosus.json"))
            return httpx.Response(200, json={"timeline": []})

        router.add("https://api.gdeltproject.org", answer)
        result = GdeltCollector().run(ctx)
        assert result.ok
        assert not result.warnings
        assert result.written["news_articles"] >= 2
        assert all("startdatetime" in u for u in router.urls() if "ArtList" in u)

    def test_an_empty_tone_answer_is_a_warning(self, ctx: RunContext, router: Router) -> None:
        def answer(request: httpx.Request) -> httpx.Response:
            if request.url.params["mode"] == "ArtList":
                return httpx.Response(200, json={"articles": []})
            return httpx.Response(200, content=b"")

        router.add("https://api.gdeltproject.org", answer)
        result = GdeltCollector().run(ctx)
        assert result.ok
        assert [w for w in result.warnings if "no tone timeline" in w]


def wacc_workbook() -> bytes:
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Industry Averages"
    sheet.append(["Date updated:", datetime(2026, 1, 5)])
    sheet.append(["Created by:", "Aswath Damodaran"])
    sheet.append([])
    sheet.append(
        [
            "Industry Name",
            "Number of Firms",
            "Beta",
            "Cost of Equity",
            "E/(D+E)",
            "Cost of Debt",
            "After-tax Cost of Debt",
            "D/(D+E)",
            "Cost of Capital",
        ]
    )
    sheet.append(["Advertising", 30, 1.1, 0.095, 0.8, 0.06, 0.045, 0.2, 0.085])
    sheet.append(["Software (Internet)", 25, 1.3, 0.11, 0.95, 0.065, 0.05, 0.05, 0.107])
    sheet.append([])
    sheet.append(["Total Market", 4000, 1.0, 0.09, 0.8, 0.06, 0.045, 0.2, 0.08])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


class TestDamodaran:
    def test_metric_names(self) -> None:
        assert metric_name("Cost of Capital") == "cost_of_capital"
        assert metric_name("E/(D+E)") == "equity_to_capital"
        assert metric_name("Cost of Capital (Local Currency)") == "cost_of_capital_local_currency"

    def test_workbook_rows(self) -> None:
        frame = parse_wacc_workbook(
            wacc_workbook(),
            region="Europe",
            file_name="waccEurope.xls",
            source_url="u",
            published_at=date(2026, 1, 6),
            published_at_basis=PublishedBasis.HTTP_LAST_MODIFIED,
            retrieved_at=NOW,
            collector_version="damodaran/test",
            raw_ref=None,
        )
        assert set(frame["industry"]) == {"Advertising", "Software (Internet)", "Total Market"}
        assert frame["dataset_year"].unique().tolist() == [2026]
        software = frame[
            (frame["industry"] == "Software (Internet)") & (frame["metric"] == "cost_of_capital")
        ]
        assert software["value"].tolist() == [0.107]

    def test_collector_uses_last_modified_and_skips_unchanged_files(
        self, ctx: RunContext, router: Router
    ) -> None:
        router.add(
            "https://pages.example.edu/waccEurope.xls",
            wacc_workbook(),
            headers={"Last-Modified": "Mon, 05 Jan 2026 18:00:00 GMT"},
        )
        result = DamodaranCollector().run(ctx)
        assert result.ok, result.errors
        rows = ctx.store.read_latest(COST_OF_CAPITAL)
        assert rows["published_at"].unique().tolist() == [date(2026, 1, 5)]
        assert DamodaranCollector().run(ctx).written == {}
