from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from sophron_data.collectors.base import RunContext
from sophron_data.config import Settings
from sophron_data.http import HttpClient
from sophron_data.storage import Store

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 11, 25, 18, 30, tzinfo=UTC)
NAV_PAGE_URL = "https://www.prosus.com/investors/investing-in-prosus/net-asset-value"


def fixture_bytes(*parts: str) -> bytes:
    return FIXTURES.joinpath(*parts).read_bytes()


def fixture_json(*parts: str) -> Any:
    return json.loads(fixture_bytes(*parts))


class Clock:
    """A controllable ``now`` for collectors."""

    def __init__(self, start: datetime = NOW) -> None:
        self.current = start

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **delta: float) -> None:
        self.current += timedelta(**delta)


Handler = Callable[[httpx.Request], httpx.Response]


class Router:
    """httpx mock transport: the first registered prefix that matches a URL answers it."""

    def __init__(self) -> None:
        self.routes: list[tuple[str, Handler]] = []
        self.requests: list[httpx.Request] = []

    def add(
        self,
        prefix: str,
        body: bytes | str | Handler = b"",
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> Router:
        if callable(body):
            handler = body
        else:
            content = body.encode() if isinstance(body, str) else body

            def handler(request: httpx.Request) -> httpx.Response:
                return httpx.Response(status, content=content, headers=headers)

        self.routes.append((prefix, handler))
        return self

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        for prefix, handler in self.routes:
            if url.startswith(prefix):
                return handler(request)
        return httpx.Response(404, content=f"no route for {url}".encode())

    def urls(self) -> list[str]:
        return [str(r.url) for r in self.requests]


def make_http(router: Router) -> HttpClient:
    return HttpClient(
        user_agent="sophron-data-tests",
        transport=httpx.MockTransport(router),
        sleep=lambda _: None,
        max_retries=2,
        backoff_seconds=0,
        default_min_interval=0,
        user_agents={"data.sec.gov": "Tests tests@example.com"},
    )


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(str(tmp_path / "store"))


@pytest.fixture
def backfill_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "backfill"
    directory.mkdir()
    return directory


@pytest.fixture
def settings(backfill_dir: Path, tmp_path: Path) -> Settings:
    return Settings.model_validate(
        {
            "storage": {"root": str(tmp_path / "store")},
            "http": {"sec_user_agent": "Tests tests@example.com"},
            "companies": [
                {
                    "id": "prosus",
                    "name": "Prosus",
                    "lei": "635400Z5LQ5F9OLVT688",
                    "tickers": ["PRX.AS"],
                    "news_query": '"Prosus"',
                },
                {"id": "tencent", "name": "Tencent", "tickers": ["0700.HK"]},
                {"id": "apple", "name": "Apple", "sec_ticker": "AAPL"},
            ],
            "holdings": [
                {
                    "parent": "prosus",
                    "nav_page": {"url": NAV_PAGE_URL},
                    "investees": [
                        {"company": "tencent", "nav_label": "Tencent", "price_currency": "HKD"}
                    ],
                }
            ],
            "prices": {"start": "2026-01-01", "fx_pairs": ["HKD/USD"]},
            "damodaran": {"files": {"Europe": "https://pages.example.edu/waccEurope.xls"}},
            "manual": {"directory": str(backfill_dir)},
        }
    )


@pytest.fixture
def router() -> Router:
    return Router()


@pytest.fixture
def ctx(settings: Settings, store: Store, router: Router, clock: Clock) -> RunContext:
    return RunContext(
        settings=settings, store=store, http=make_http(router), run_id="test", clock=clock
    )
