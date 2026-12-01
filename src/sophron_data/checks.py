"""Data-quality checks run after every scheduled refresh.

Each check returns one or more :class:`CheckResult` with status ``ok``, ``warn`` or ``fail``.
``sophron-data check`` prints them and exits non-zero on a failure, which makes the scheduled
workflow open an issue.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date
from itertools import pairwise
from typing import Literal

import numpy as np
import pandas as pd

from sophron_data.api import DataLayer
from sophron_data.collectors.prices import fx_symbol
from sophron_data.ownership.nav_page import SOURCE as NAV_PAGE_SOURCE
from sophron_data.schemas import TABLES

Status = Literal["ok", "warn", "fail"]


@dataclass(frozen=True, slots=True)
class CheckResult:
    check: str
    status: Status
    message: str


def _day(value: object) -> date:
    """A DuckDB/pandas date value (Timestamp, datetime64, date) as a ``datetime.date``."""
    return pd.Timestamp(value).date()  # type: ignore[arg-type]


def business_days_between(start: date, end: date) -> int:
    """Weekdays after ``start`` up to and including ``end``."""
    return int(np.busday_count(start, end, weekmask="1111100")) if end > start else 0


def check_prices_fresh(data: DataLayer, today: date) -> Iterator[CheckResult]:
    limit = data.settings.checks.stale_price_business_days
    tickers = data.settings.price_tickers()
    latest = data.sql("SELECT ticker, max(date) AS last_date FROM prices_daily GROUP BY ticker")
    last = {t: _day(d) for t, d in zip(latest["ticker"], latest["last_date"], strict=True)}
    for ticker in tickers:
        if ticker not in last:
            yield CheckResult("prices_fresh", "fail", f"{ticker}: no prices stored")
            continue
        lag = business_days_between(last[ticker], today)
        status: Status = "fail" if lag > limit else "ok"
        yield CheckResult(
            "prices_fresh", status, f"{ticker}: last close {last[ticker]} ({lag} business days ago)"
        )


def check_fx_fresh(data: DataLayer, today: date) -> Iterator[CheckResult]:
    limit = data.settings.checks.stale_price_business_days
    latest = data.sql(
        "SELECT base || '/' || quote AS pair, max(date) AS last_date FROM fx_daily GROUP BY 1"
    )
    last = {p: _day(d) for p, d in zip(latest["pair"], latest["last_date"], strict=True)}
    for pair in data.settings.prices.fx_pairs:
        if pair not in last:
            yield CheckResult(
                "fx_fresh", "fail", f"{pair} ({fx_symbol(*pair.split('/'))}): no rates stored"
            )
            continue
        lag = business_days_between(last[pair], today)
        status: Status = "fail" if lag > limit else "ok"
        yield CheckResult(
            "fx_fresh", status, f"{pair}: last rate {last[pair]} ({lag} business days ago)"
        )


def check_price_gaps(data: DataLayer, today: date) -> Iterator[CheckResult]:
    limit = data.settings.checks.max_gap_business_days
    frame = data.sql(
        "SELECT ticker, date FROM prices_daily WHERE date >= CAST(? AS DATE) ORDER BY ticker, date",
        [(pd.Timestamp(today) - pd.Timedelta(days=365)).date().isoformat()],
    )
    for ticker, group in frame.groupby("ticker"):
        dates = [_day(d) for d in group["date"]]
        gaps = [(a, b) for a, b in pairwise(dates) if business_days_between(a, b) - 1 > limit]
        if gaps:
            listed = ", ".join(f"{a} to {b}" for a, b in gaps[:5])
            yield CheckResult(
                "price_gaps",
                "warn",
                f"{ticker}: {len(gaps)} gaps over {limit} business days ({listed})",
            )
        else:
            yield CheckResult(
                "price_gaps", "ok", f"{ticker}: no gaps over {limit} business days in the last year"
            )


def check_price_jumps(data: DataLayer, today: date) -> Iterator[CheckResult]:
    threshold = data.settings.checks.price_jump_threshold
    frame = data.sql(
        """
        SELECT ticker, date, close / prev_close - 1 AS change FROM (
            SELECT ticker, date, close, stock_splits,
                   lag(close) OVER (PARTITION BY ticker ORDER BY date) AS prev_close
            FROM prices_daily
        )
        WHERE date >= CAST(? AS DATE) AND prev_close > 0
          AND abs(close / prev_close - 1) > ? AND coalesce(stock_splits, 0) = 0
        ORDER BY ticker, date
        """,
        [(pd.Timestamp(today) - pd.Timedelta(days=30)).date().isoformat(), threshold],
    )
    if frame.empty:
        yield CheckResult(
            "price_jumps", "ok", f"no daily moves over {threshold:.0%} in the last 30 days"
        )
    for row in frame.to_dict("records"):
        yield CheckResult(
            "price_jumps",
            "warn",
            f"{row['ticker']} {row['date']}: close moved {row['change']:+.1%} without a split",
        )


def check_nav_fresh(data: DataLayer, today: date) -> Iterator[CheckResult]:
    limit = data.settings.checks.nav_snapshot_max_age_days
    for holding in data.settings.holdings:
        if holding.nav_page is None:
            continue
        frame = data.sql(
            "SELECT max(as_of_date) AS last_date FROM holdco_nav "
            "WHERE parent_id = ? AND source = ?",
            [holding.parent, NAV_PAGE_SOURCE],
        )
        last = frame["last_date"].iloc[0]
        if last is None or pd.isna(last):
            yield CheckResult("nav_fresh", "fail", f"{holding.parent}: no NAV page snapshot stored")
            continue
        last = _day(last)
        age = (today - last).days
        status: Status = "fail" if age > limit else "ok"
        yield CheckResult(
            "nav_fresh",
            status,
            f"{holding.parent}: latest NAV page snapshot is for {last} ({age} days old)",
        )


def check_stake_reconciliation(data: DataLayer, today: date) -> Iterator[CheckResult]:
    """Computed stake value vs the value printed in NAV reports on the same or previous day
    (the NAV page values listed holdings at the previous close)."""
    tolerance = data.settings.checks.stake_reconciliation_tolerance
    frame = data.sql(
        """
        WITH published AS (
            SELECT parent_id, investee_id, as_of_date, stake_value, source
            FROM holdings_stake WHERE method = 'published' AND stake_value > 0
        ), computed AS (
            SELECT parent_id, investee_id, as_of_date, stake_value
            FROM holdings_stake WHERE method = 'computed' AND stake_value > 0
        )
        SELECT p.parent_id, p.investee_id, p.as_of_date, p.source,
               p.stake_value AS published_value,
               min(abs(c.stake_value / p.stake_value - 1)) AS deviation
        FROM published p
        JOIN computed c USING (parent_id, investee_id)
        WHERE c.as_of_date BETWEEN p.as_of_date - INTERVAL 4 DAY AND p.as_of_date
        GROUP BY ALL
        ORDER BY p.as_of_date
        """
    )
    if frame.empty:
        yield CheckResult("stake_reconciliation", "ok", "no published stake to reconcile yet")
        return
    off = frame[frame["deviation"] > tolerance]
    for row in off.tail(10).itertuples(index=False):
        yield CheckResult(
            "stake_reconciliation",
            "warn",
            f"{row.parent_id}/{row.investee_id} {row.as_of_date} ({row.source}): computed value "
            f"differs from the published one by {row.deviation:.1%}",
        )
    yield CheckResult(
        "stake_reconciliation",
        "ok" if off.empty else "warn",
        f"{len(frame) - len(off)} of {len(frame)} published stake values match the computed "
        f"series within {tolerance:.0%}",
    )


def check_publication_dates(data: DataLayer, today: date) -> Iterator[CheckResult]:
    """No row may claim a publication date after it was retrieved (look-ahead guard)."""
    bad: list[str] = []
    for spec in TABLES.values():
        count = data.sql(
            f"SELECT count(*) AS n FROM {spec.name}_history "
            "WHERE published_at > CAST(retrieved_at AS DATE) + INTERVAL 1 DAY"
        )["n"].iloc[0]
        if count:
            bad.append(f"{spec.name} ({count})")
    if bad:
        yield CheckResult(
            "publication_dates", "fail", "published after retrieval: " + ", ".join(bad)
        )
    else:
        yield CheckResult("publication_dates", "ok", "no row is published after it was retrieved")


def check_last_runs(data: DataLayer, today: date) -> Iterator[CheckResult]:
    for job in ("daily", "weekly"):
        record = data.store.read_json(f"state/last_run_{job}.json")
        if record is None:
            yield CheckResult("last_run", "warn", f"{job}: no run recorded yet")
            continue
        failed = [c["name"] for c in record.get("collectors", []) if c.get("errors")]
        if failed:
            yield CheckResult(
                "last_run", "fail", f"{job} run {record['run_id']}: errors in {', '.join(failed)}"
            )
        else:
            yield CheckResult(
                "last_run", "ok", f"{job} run {record['run_id']} finished without errors"
            )


CHECKS: tuple[Callable[[DataLayer, date], Iterator[CheckResult]], ...] = (
    check_last_runs,
    check_prices_fresh,
    check_fx_fresh,
    check_price_gaps,
    check_price_jumps,
    check_nav_fresh,
    check_stake_reconciliation,
    check_publication_dates,
)


def run_checks(data: DataLayer, today: date) -> list[CheckResult]:
    results: list[CheckResult] = []
    for check in CHECKS:
        try:
            results.extend(check(data, today))
        except Exception as exc:  # a broken check is itself a failure, not a crash
            results.append(
                CheckResult(check.__name__.removeprefix("check_"), "fail", f"check failed: {exc}")
            )
    return results
