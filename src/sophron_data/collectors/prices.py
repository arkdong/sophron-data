"""Daily prices, FX rates and shares outstanding from a market-data provider.

The default provider is yfinance, an unofficial client for Yahoo Finance's public endpoints.
Yahoo's terms allow personal use only: fine for internal research, not for redistribution, and
the endpoints can change or break without notice. The rest of the package only talks to the
:class:`PriceProvider` interface, so a licensed vendor can replace it without touching the tables.

Yahoo's ``close`` is adjusted for splits and ``adj_close`` also for dividends, and both change
retroactively. Runs are incremental (re-fetching ``overlap_days`` to pick up corrections), and a
new dividend or split triggers a full re-fetch so that older adjusted values are updated too.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any, Protocol
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pandas as pd
import pyarrow.compute as pc

from sophron_data.collectors.base import Collector, CollectorResult, RunContext
from sophron_data.config import PricesConfig, Settings
from sophron_data.provenance import PublishedBasis
from sophron_data.schemas import FX_DAILY, PRICES_DAILY, SHARES_OUTSTANDING

BAR_COLUMNS: tuple[str, ...] = (
    "open",
    "high",
    "low",
    "close",
    "adj_close",
    "volume",
    "dividends",
    "stock_splits",
)
SHARES_LOOKBACK = timedelta(days=60)
"""Shares outstanding are re-fetched from this long before the last stored date."""


@dataclass(frozen=True)
class PriceHistory:
    """Daily bars for one symbol, as returned by a provider."""

    symbol: str
    bars: pd.DataFrame
    """One row per trading day: ``date`` (a ``datetime.date``) and :data:`BAR_COLUMNS`."""

    currency: str | None = None
    timezone: str | None = None
    """IANA time zone of the exchange, used to tell whether today's session has closed."""

    session_end: datetime | None = None
    """End of the most recent regular session the provider knows about (timezone-aware)."""

    source_url: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SharesHistory:
    """Shares outstanding over time for one symbol."""

    symbol: str
    points: pd.DataFrame
    """Columns ``date`` and ``shares_outstanding`` (a count), one row per date."""

    source_url: str | None = None


class PriceProvider(Protocol):
    """Where daily prices come from. ``source`` is written to the rows' ``source`` column."""

    source: str

    def history(self, symbol: str, start: date, end: date) -> PriceHistory:
        """Daily bars with ``start <= date < end``."""
        ...

    def shares_outstanding(self, symbol: str, start: date, end: date) -> SharesHistory:
        """Shares outstanding reported between ``start`` and ``end``."""
        ...


def empty_bars() -> pd.DataFrame:
    return pd.DataFrame(columns=["date", *BAR_COLUMNS])


class YFinanceProvider:
    """:class:`PriceProvider` backed by yfinance (unofficial Yahoo Finance client).

    yfinance logs errors and returns empty frames by default; this provider switches that off
    (``yf.config.debug.hide_exceptions = False``) so failures surface as exceptions.
    """

    source = "yfinance"
    chart_url = "https://query2.finance.yahoo.com/v8/finance/chart/"
    timeseries_url = (
        "https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/"
    )
    _metadata_keys = (
        "currency",
        "symbol",
        "exchangeName",
        "fullExchangeName",
        "instrumentType",
        "exchangeTimezoneName",
        "regularMarketTime",
        "currentTradingPeriod",
    )

    def __init__(self) -> None:
        import yfinance as yf  # imported lazily: slow to import and only needed here

        yf.config.debug.hide_exceptions = False
        self._yf = yf

    def history(self, symbol: str, start: date, end: date) -> PriceHistory:
        ticker = self._yf.Ticker(symbol)
        frame = ticker.history(
            start=start.isoformat(),
            end=end.isoformat(),
            interval="1d",
            auto_adjust=False,
            actions=True,
        )
        metadata = self._metadata(ticker)
        regular = (metadata.get("currentTradingPeriod") or {}).get("regular") or {}
        return PriceHistory(
            symbol=symbol,
            bars=bars_from_yfinance(frame),
            currency=metadata.get("currency"),
            timezone=metadata.get("exchangeTimezoneName"),
            session_end=_as_datetime(regular.get("end")),
            source_url=self.chart_url + quote(symbol),
            metadata=metadata,
        )

    def shares_outstanding(self, symbol: str, start: date, end: date) -> SharesHistory:
        series = self._yf.Ticker(symbol).get_shares_full(
            start=start.isoformat(), end=end.isoformat()
        )
        points = pd.DataFrame(columns=["date", "shares_outstanding"])
        if series is not None and len(series) > 0:
            points = pd.DataFrame(
                {
                    "date": [ts.date() for ts in series.index],
                    "shares_outstanding": series.to_numpy(),
                }
            )
            # Yahoo can report several counts on one day; keep the last one.
            points = points.drop_duplicates(subset="date", keep="last").reset_index(drop=True)
        return SharesHistory(symbol, points, self.timeseries_url + quote(symbol))

    def _metadata(self, ticker: Any) -> dict[str, Any]:
        try:
            metadata = ticker.history_metadata or {}
        except Exception:  # metadata is a nice-to-have; never fail a fetch over it
            return {}
        # Read selected keys only: iterating the mapping triggers an extra intraday request.
        return {key: metadata[key] for key in self._metadata_keys if metadata.get(key) is not None}


def bars_from_yfinance(frame: pd.DataFrame | None) -> pd.DataFrame:
    """yfinance ``history()`` frame -> provider-neutral bars."""
    if frame is None or frame.empty:
        return empty_bars()
    names = {
        "Open": "open",
        "High": "high",
        "Low": "low",
        "Close": "close",
        "Adj Close": "adj_close",
        "Volume": "volume",
        "Dividends": "dividends",
        "Stock Splits": "stock_splits",
    }
    renamed = frame.rename(columns=names)
    bars = pd.DataFrame({"date": [ts.date() for ts in frame.index]})
    for column in BAR_COLUMNS:
        if column in renamed.columns:
            bars[column] = pd.to_numeric(renamed[column], errors="coerce").to_numpy()
        else:
            bars[column] = 0.0 if column in ("dividends", "stock_splits") else float("nan")
    return bars


def _as_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, int | float):
        return datetime.fromtimestamp(value, tz=UTC)
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize(UTC)
    return stamp.to_pydatetime()


def fetch_window(
    last_date: date | None, *, today: date, config: PricesConfig, full: bool
) -> tuple[date, date]:
    """``[start, end)`` to request: everything on a first or full run, else a short overlap."""
    if full or last_date is None:
        start = config.start
    else:
        start = max(config.start, last_date - timedelta(days=config.overlap_days))
    return start, today + timedelta(days=1)


def completed_bars(history: PriceHistory, now: datetime) -> pd.DataFrame:
    """Drop the bar of a session that may still be trading: its close is not final yet."""
    bars = history.bars
    if bars.empty:
        return bars
    zone = _zone(history.timezone)
    local_today = now.astimezone(zone).date()
    end = history.session_end
    today_closed = end is not None and now >= end and end.astimezone(zone).date() == local_today
    last_complete = local_today if today_closed else local_today - timedelta(days=1)
    return bars[bars["date"] <= last_complete].reset_index(drop=True)


def _zone(name: str | None) -> tzinfo:
    if not name:
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return UTC


def has_new_actions(bars: pd.DataFrame, stored: pd.DataFrame) -> bool:
    """True if ``bars`` contain a dividend or split that the stored rows do not have yet."""
    return bool(_actions(bars) - _actions(stored))


def _actions(frame: pd.DataFrame) -> set[tuple[str, date, float]]:
    events: set[tuple[str, date, float]] = set()
    for column in ("dividends", "stock_splits"):
        if column not in frame.columns:
            continue
        for day, value in zip(frame["date"], frame[column], strict=True):
            if pd.notna(value) and value != 0:
                events.add((column, day, round(float(value), 8)))
    return events


def history_payload(history: PriceHistory) -> bytes:
    """What gets archived as the raw payload of a price fetch (JSON)."""
    bars = history.bars.astype(object).where(history.bars.notna(), None)
    document = {
        "symbol": history.symbol,
        "currency": history.currency,
        "timezone": history.timezone,
        "session_end": history.session_end,
        "metadata": history.metadata,
        "bars": bars.to_dict(orient="records"),
    }
    return json.dumps(document, default=str, sort_keys=True).encode()


def prices_frame(
    history: PriceHistory,
    bars: pd.DataFrame,
    *,
    source: str,
    retrieved_at: datetime,
    collector_version: str,
    raw_ref: str | None,
) -> pd.DataFrame:
    frame = bars.dropna(subset=["close"]).reset_index(drop=True)
    frame = frame.assign(
        ticker=history.symbol,
        currency=history.currency,
        source=source,
        source_url=history.source_url,
        published_at=frame["date"],
        published_at_basis=PublishedBasis.TRADE_DATE.value,
        retrieved_at=retrieved_at,
        collector_version=collector_version,
        raw_ref=raw_ref,
    )
    return frame.reindex(columns=PRICES_DAILY.column_names)


def fx_symbol(base: str, quote_currency: str) -> str:
    """Yahoo symbol of an FX pair: ``HKD/USD`` -> ``HKDUSD=X`` (USD per one HKD)."""
    return f"{base}{quote_currency}=X"


def fx_frame(
    base: str,
    quote_currency: str,
    history: PriceHistory,
    bars: pd.DataFrame,
    *,
    source: str,
    retrieved_at: datetime,
    collector_version: str,
    raw_ref: str | None,
) -> pd.DataFrame:
    frame = bars.dropna(subset=["close"]).reset_index(drop=True)
    frame = frame.assign(
        base=base,
        quote=quote_currency,
        rate=frame["close"],
        ticker=history.symbol,
        source=source,
        source_url=history.source_url,
        published_at=frame["date"],
        published_at_basis=PublishedBasis.TRADE_DATE.value,
        retrieved_at=retrieved_at,
        collector_version=collector_version,
        raw_ref=raw_ref,
    )
    return frame.reindex(columns=FX_DAILY.column_names)


def shares_frame(
    company_id: str,
    shares: SharesHistory,
    *,
    source: str,
    retrieved_at: datetime,
    collector_version: str,
    raw_ref: str | None,
) -> pd.DataFrame:
    """Shares outstanding rows. ``published_at`` is the count's as-at date (basis ``stated``):
    the count is reported with a lag, so point-in-time use has a small look-ahead."""
    points = shares.points.dropna(subset=["shares_outstanding"]).reset_index(drop=True)
    frame = points.rename(columns={"date": "as_of_date"}).assign(
        company_id=company_id,
        notes=f"{source} share count for {shares.symbol}",
        source=source,
        source_url=shares.source_url,
        published_at=points["date"],
        published_at_basis=PublishedBasis.STATED.value,
        retrieved_at=retrieved_at,
        collector_version=collector_version,
        raw_ref=raw_ref,
    )
    return frame.reindex(columns=SHARES_OUTSTANDING.column_names)


class MarketDataCollector(Collector):
    """Base of the collectors that read from a :class:`PriceProvider`."""

    def __init__(self, provider: PriceProvider | None = None) -> None:
        super().__init__()
        self._provider = provider

    @property
    def provider(self) -> PriceProvider:
        if self._provider is None:
            self._provider = YFinanceProvider()
        return self._provider

    def _completed_history(
        self, ctx: RunContext, symbol: str, start: date, end: date
    ) -> tuple[PriceHistory, pd.DataFrame]:
        history = self.provider.history(symbol, start, end)
        return history, completed_bars(history, ctx.now())

    def _save(
        self, ctx: RunContext, dataset: str, key: str, payload: bytes
    ) -> tuple[str, datetime]:
        raw, retrieved_at = ctx.save_raw(
            source=self.provider.source, dataset=dataset, key=key, payload=payload, extension="json"
        )
        return raw.path, retrieved_at


class PricesCollector(MarketDataCollector):
    """Daily bars for every configured listing (``companies[].tickers`` and investee tickers)."""

    name = "prices"

    def run(self, ctx: RunContext, *, full: bool = False) -> CollectorResult:
        result = self.new_result()
        symbols = ctx.settings.price_tickers()
        if not symbols:
            result.warnings.append("no price tickers configured")
            return result
        for symbol in symbols:
            try:
                self._collect(ctx, result, symbol, full=full)
            except Exception as exc:  # one symbol failing must not stop the others
                self.fail(result, symbol, exc)
        return result

    def _collect(
        self, ctx: RunContext, result: CollectorResult, symbol: str, *, full: bool
    ) -> None:
        config = ctx.settings.prices
        stored = ctx.store.read(
            PRICES_DAILY,
            columns=["date", "dividends", "stock_splits"],
            filter=pc.field("ticker") == symbol,
        )
        last = max(stored["date"]) if not stored.empty else None
        start, end = fetch_window(last, today=ctx.now().date(), config=config, full=full)
        history, bars = self._completed_history(ctx, symbol, start, end)
        if start > config.start and has_new_actions(bars, stored):
            self.log.info("%s: new dividend or split, re-fetching the full history", symbol)
            history, bars = self._completed_history(ctx, symbol, config.start, end)
        raw_ref, retrieved_at = self._save(ctx, "prices", symbol, history_payload(history))
        frame = prices_frame(
            history,
            bars,
            source=self.provider.source,
            retrieved_at=retrieved_at,
            collector_version=self.version,
            raw_ref=raw_ref,
        )
        if frame.empty:
            result.warnings.append(f"{symbol}: no completed bars between {start} and {end}")
        self.write(ctx, result, PRICES_DAILY, frame)


class FxCollector(MarketDataCollector):
    """Daily FX closes for ``prices.fx_pairs``."""

    name = "fx"

    def run(self, ctx: RunContext, *, full: bool = False) -> CollectorResult:
        result = self.new_result()
        for pair in ctx.settings.prices.fx_pairs:
            try:
                base, quote_currency = pair.split("/")
                self._collect(ctx, result, base, quote_currency, full=full)
            except Exception as exc:
                self.fail(result, pair, exc)
        return result

    def _collect(
        self,
        ctx: RunContext,
        result: CollectorResult,
        base: str,
        quote_currency: str,
        *,
        full: bool,
    ) -> None:
        stored = ctx.store.read(
            FX_DAILY,
            columns=["date"],
            filter=(pc.field("base") == base) & (pc.field("quote") == quote_currency),
        )
        last = max(stored["date"]) if not stored.empty else None
        start, end = fetch_window(
            last, today=ctx.now().date(), config=ctx.settings.prices, full=full
        )
        symbol = fx_symbol(base, quote_currency)
        history, bars = self._completed_history(ctx, symbol, start, end)
        raw_ref, retrieved_at = self._save(ctx, "fx", symbol, history_payload(history))
        frame = fx_frame(
            base,
            quote_currency,
            history,
            bars,
            source=self.provider.source,
            retrieved_at=retrieved_at,
            collector_version=self.version,
            raw_ref=raw_ref,
        )
        self.write(ctx, result, FX_DAILY, frame)


class SharesOutstandingCollector(MarketDataCollector):
    """Shares outstanding of every investee, used to turn shares held into % owned."""

    name = "shares_outstanding"

    def run(self, ctx: RunContext, *, full: bool = False) -> CollectorResult:
        result = self.new_result()
        listings = list(investee_listings(ctx.settings))
        if not listings:
            result.warnings.append("no investees with a price ticker configured")
            return result
        for company_id, symbol in listings:
            try:
                self._collect(ctx, result, company_id, symbol, full=full)
            except Exception as exc:
                self.fail(result, f"{company_id} ({symbol})", exc)
        return result

    def _collect(
        self, ctx: RunContext, result: CollectorResult, company_id: str, symbol: str, *, full: bool
    ) -> None:
        stored = ctx.store.read(
            SHARES_OUTSTANDING,
            columns=["as_of_date"],
            filter=(pc.field("company_id") == company_id)
            & (pc.field("source") == self.provider.source),
        )
        start = ctx.settings.prices.start
        if not full and not stored.empty:
            start = max(start, max(stored["as_of_date"]) - SHARES_LOOKBACK)
        shares = self.provider.shares_outstanding(
            symbol, start, ctx.now().date() + timedelta(days=1)
        )
        payload = json.dumps(
            {"symbol": symbol, "points": shares.points.to_dict(orient="records")}, default=str
        ).encode()
        raw_ref, retrieved_at = self._save(ctx, "shares_outstanding", symbol, payload)
        frame = shares_frame(
            company_id,
            shares,
            source=self.provider.source,
            retrieved_at=retrieved_at,
            collector_version=self.version,
            raw_ref=raw_ref,
        )
        self.write(ctx, result, SHARES_OUTSTANDING, frame)


def investee_listings(settings: Settings) -> Iterator[tuple[str, str]]:
    """``(investee company id, price ticker)`` for every investee of every holding."""
    seen: set[tuple[str, str]] = set()
    for holding in settings.holdings:
        for investee in holding.investees:
            ticker = settings.investee_ticker(investee)
            if ticker and (investee.company, ticker) not in seen:
                seen.add((investee.company, ticker))
                yield investee.company, ticker
