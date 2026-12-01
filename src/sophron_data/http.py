"""A small, polite HTTP client: per-host rate limits, retries with backoff, clear errors."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from types import TracebackType
from typing import Any
from urllib.parse import urlsplit

import httpx

from sophron_data.config import HttpConfig

log = logging.getLogger(__name__)

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


class HttpError(RuntimeError):
    """A request failed for good (after retries, or with a non-retryable status)."""

    def __init__(self, message: str, *, url: str, status: int | None = None) -> None:
        super().__init__(message)
        self.url = url
        self.status = status


class RateLimitedError(HttpError):
    """The server kept answering 429 Too Many Requests."""


class HttpClient:
    """Synchronous HTTP client shared by all collectors in a run.

    * waits at least ``min_intervals[host]`` seconds between requests to the same host;
    * retries timeouts, connection errors, 429 and 5xx with exponential backoff (honouring
      ``Retry-After``);
    * sends a per-host ``User-Agent`` when one is configured (SEC requires contact details).
    """

    def __init__(
        self,
        *,
        user_agent: str,
        timeout: float = 60.0,
        max_retries: int = 4,
        backoff_seconds: float = 2.0,
        min_intervals: Mapping[str, float] | None = None,
        default_min_interval: float = 0.0,
        user_agents: Mapping[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = httpx.Client(
            headers={"User-Agent": user_agent},
            timeout=timeout,
            follow_redirects=True,
            transport=transport,
        )
        self._max_retries = max_retries
        self._backoff = backoff_seconds
        self._min_intervals = dict(min_intervals or {})
        self._default_min_interval = default_min_interval
        self._user_agents = dict(user_agents or {})
        self._sleep = sleep
        self._clock = clock
        self._last_request: dict[str, float] = {}

    @classmethod
    def from_config(
        cls, config: HttpConfig, *, transport: httpx.BaseTransport | None = None
    ) -> HttpClient:
        agents: dict[str, str] = {}
        if config.sec_user_agent:
            agents = {"www.sec.gov": config.sec_user_agent, "data.sec.gov": config.sec_user_agent}
        return cls(
            user_agent=config.user_agent,
            timeout=config.timeout_seconds,
            max_retries=config.max_retries,
            backoff_seconds=config.backoff_seconds,
            min_intervals=config.min_interval_seconds,
            default_min_interval=config.default_min_interval_seconds,
            user_agents=agents,
            transport=transport,
        )

    def __enter__(self) -> HttpClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def get(
        self,
        url: str,
        *,
        params: Mapping[str, str | int] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """GET ``url``; returns the 2xx response or raises :class:`HttpError`."""
        host = urlsplit(url).hostname or ""
        request_headers = dict(headers or {})
        if host in self._user_agents:
            request_headers.setdefault("User-Agent", self._user_agents[host])
        min_interval = self._min_intervals.get(host, self._default_min_interval)

        attempt = 0
        while True:
            self._throttle(host, min_interval)
            try:
                response = self._client.get(url, params=params, headers=request_headers)
            except httpx.TransportError as exc:
                if attempt >= self._max_retries:
                    raise HttpError(f"GET {url} failed: {exc}", url=url) from exc
                delay = self._retry_delay(attempt, min_interval, None)
                log.warning("GET %s failed (%s); retrying in %.0fs", url, exc, delay)
            else:
                if response.is_success:
                    return response
                status = response.status_code
                if status not in RETRY_STATUSES or attempt >= self._max_retries:
                    error_type = RateLimitedError if status == 429 else HttpError
                    raise error_type(
                        f"GET {response.url} returned HTTP {status}: {_excerpt(response)}",
                        url=str(response.url),
                        status=status,
                    )
                delay = self._retry_delay(attempt, min_interval, response)
                log.warning("GET %s returned %s; retrying in %.0fs", url, status, delay)
            attempt += 1
            self._sleep(delay)

    def get_bytes(self, url: str, **kwargs: Any) -> bytes:
        return self.get(url, **kwargs).content

    def get_json(self, url: str, **kwargs: Any) -> Any:
        response = self.get(url, **kwargs)
        try:
            return response.json()
        except ValueError as exc:
            raise HttpError(
                f"GET {url} did not return JSON: {_excerpt(response)}", url=url
            ) from exc

    def _throttle(self, host: str, min_interval: float) -> None:
        last = self._last_request.get(host)
        if last is not None and min_interval > 0:
            wait = min_interval - (self._clock() - last)
            if wait > 0:
                self._sleep(wait)
        self._last_request[host] = self._clock()

    def _retry_delay(
        self, attempt: int, min_interval: float, response: httpx.Response | None
    ) -> float:
        if response is not None:
            retry_after = response.headers.get("Retry-After", "")
            if retry_after.isdigit():
                return float(retry_after)
        return float(max(self._backoff, min_interval) * 2**attempt)


def _excerpt(response: httpx.Response, limit: int = 200) -> str:
    text = response.text.strip().replace("\n", " ")
    return text[:limit] + ("..." if len(text) > limit else "")
