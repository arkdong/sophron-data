"""Daily value and ownership of a parent's stake in each listed investee (method ``computed``).

For every trading day of the investee, using only figures published on or before that day:

* shares held: the latest ``published`` (NAV page or quarterly workbook) or ``reported``
  (manual backfill) figure, by as-of date;
* investee shares outstanding: the latest figure in ``shares_outstanding`` (hand-entered figures
  win over market-data ones for the same date);
* the investee's close from ``prices_daily`` and the rate into the parent's reporting currency
  from ``fx_daily`` (the latest rate at most :data:`FX_MAX_AGE` old).

stake value = shares held x close x FX and % owned = shares held / shares outstanding, with share
counts restated for any split between their as-of date and the day. Every row lists the figures
it used in ``inputs``. The series is rebuilt on every run; unchanged rows are not stored again.
"""

from __future__ import annotations

import bisect
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
import pyarrow.compute as pc

from sophron_data.collectors.base import Collector, CollectorResult, RunContext
from sophron_data.config import Holding, Investee
from sophron_data.provenance import PublishedBasis
from sophron_data.schemas import (
    FX_DAILY,
    HOLDINGS_STAKE,
    PRICES_DAILY,
    SHARES_OUTSTANDING,
)
from sophron_data.storage import Store

SOURCE = "derived"
FX_MAX_AGE = timedelta(days=5)
_SOURCE_PRIORITY = {"manual": 1}


@dataclass(frozen=True, slots=True)
class Figure:
    """A share count as published: what it says, as of when, and when it became public."""

    value: float
    as_of_date: date
    published_at: date
    source: str
    priority: int = 0
    retrieved_at: datetime | None = None

    @property
    def rank(self) -> tuple[date, int, date, float]:
        stamp = self.retrieved_at.timestamp() if self.retrieved_at else 0.0
        return (self.as_of_date, self.priority, self.published_at, stamp)

    def lineage(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "as_of_date": self.as_of_date.isoformat(),
            "published_at": self.published_at.isoformat(),
            "source": self.source,
        }


class KnownAt:
    """The latest figure (by as-of date) among those published on or before a day and stated
    for a date on or before it.

    A figure can be public before the date it is stated for: the NAV page fetched in the evening
    may already carry the next day's date. Such a figure waits until its date comes, and the
    figures before it still count in the meantime. Call :meth:`at` with days in increasing order.
    """

    def __init__(self, figures: Sequence[Figure]) -> None:
        self._figures = sorted(figures, key=lambda f: f.published_at)
        self._next = 0
        self._pending: list[Figure] = []  # published, waiting for their as-of date
        self._best: Figure | None = None

    def at(self, day: date) -> Figure | None:
        while self._next < len(self._figures) and self._figures[self._next].published_at <= day:
            self._pending.append(self._figures[self._next])
            self._next += 1
        due = [f for f in self._pending if f.as_of_date <= day]
        if due:
            self._pending = [f for f in self._pending if f.as_of_date > day]
            for figure in due:
                if self._best is None or figure.rank > self._best.rank:
                    self._best = figure
        return self._best


class SplitFactors:
    """Cumulative split ratio after a date: ``after(t)`` multiplies share counts of date ``t``
    into today's units (and divides prices), as data sources apply splits retroactively."""

    def __init__(self, splits: Sequence[tuple[date, float]]) -> None:
        ordered = sorted((d, r) for d, r in splits if r and r > 0 and r != 1)
        self._dates = [d for d, _ in ordered]
        self._suffix = [1.0] * (len(ordered) + 1)
        for i in range(len(ordered) - 1, -1, -1):
            self._suffix[i] = self._suffix[i + 1] * ordered[i][1]

    def after(self, day: date) -> float:
        return self._suffix[bisect.bisect_right(self._dates, day)]


class FxLookup:
    """Latest rate on or before a day, at most ``max_age`` old."""

    def __init__(self, rates: pd.DataFrame, pair: str, max_age: timedelta = FX_MAX_AGE) -> None:
        ordered = rates.dropna(subset=["rate"]).sort_values("date")
        self._dates: list[date] = list(ordered["date"])
        self._rates: list[float] = [float(r) for r in ordered["rate"]]
        self.pair = pair
        self._max_age = max_age

    def at(self, day: date) -> tuple[float, date] | None:
        index = bisect.bisect_right(self._dates, day) - 1
        if index < 0 or day - self._dates[index] > self._max_age:
            return None
        return self._rates[index], self._dates[index]


def compute_stakes(
    *,
    parent_id: str,
    investee_id: str,
    ticker: str,
    prices: pd.DataFrame,
    held: Sequence[Figure],
    outstanding: Sequence[Figure],
    fx: FxLookup | None,
    reporting_currency: str,
    retrieved_at: datetime,
    collector_version: str,
) -> pd.DataFrame:
    """Daily stake rows. ``prices`` has one row per trading day: date, close, currency,
    stock_splits (latest versions). ``fx`` converts the price currency into the reporting
    currency (None when they are the same)."""
    bars = prices.dropna(subset=["close"]).sort_values("date")
    splits = SplitFactors(
        [(d, float(s)) for d, s in zip(bars["date"], bars["stock_splits"].fillna(0), strict=True)]
    )
    held_at, outstanding_at = KnownAt(held), KnownAt(outstanding)
    rows: list[dict[str, Any]] = []
    for day, close, currency in zip(bars["date"], bars["close"], bars["currency"], strict=True):
        shares = held_at.at(day)
        if shares is None:
            continue
        factor = splits.after(day)
        shares_held = shares.value * splits.after(shares.as_of_date) / factor
        price = float(close) * factor  # the price as quoted on the day
        total = outstanding_at.at(day)
        shares_outstanding = (
            None if total is None else total.value * splits.after(total.as_of_date) / factor
        )
        rate: tuple[float, date] | None = (1.0, day) if fx is None else fx.at(day)
        inputs: dict[str, Any] = {
            "shares_held": shares.lineage(),
            "shares_outstanding": total.lineage() if total else None,
            "price": {"ticker": ticker, "date": day.isoformat(), "close": float(close)},
            "fx": (
                None
                if fx is None or rate is None
                else {"pair": fx.pair, "date": rate[1].isoformat(), "rate": rate[0]}
            ),
        }
        if factor != 1 or splits.after(shares.as_of_date) != factor:
            inputs["split_factor"] = factor
        rows.append(
            {
                "parent_id": parent_id,
                "investee_id": investee_id,
                "as_of_date": day,
                "shares_held": shares_held,
                "pct_owned": shares_held / shares_outstanding if shares_outstanding else None,
                "investee_shares_outstanding": shares_outstanding,
                "share_price": price,
                "share_price_currency": currency,
                "fx_rate": None if rate is None else rate[0],
                "stake_value": None if rate is None else shares_held * price * rate[0],
                "currency": reporting_currency,
                "method": "computed",
                "inputs": json.dumps(inputs, sort_keys=True, separators=(",", ":")),
                "notes": None if rate is not None else "no FX rate within 5 days",
                "source": SOURCE,
                "source_url": None,
                "published_at": day,
                "published_at_basis": PublishedBasis.DERIVED.value,
                "retrieved_at": retrieved_at,
                "collector_version": collector_version,
                "raw_ref": None,
            }
        )
    return pd.DataFrame(rows, columns=HOLDINGS_STAKE.column_names)


def figures(frame: pd.DataFrame, value_column: str) -> list[Figure]:
    clean = frame.dropna(subset=[value_column])
    return [
        Figure(
            value=float(row[value_column]),
            as_of_date=row["as_of_date"],
            published_at=row["published_at"],
            source=str(row["source"]),
            priority=_SOURCE_PRIORITY.get(str(row["source"]), 0),
            retrieved_at=pd.Timestamp(row["retrieved_at"]).to_pydatetime(),
        )
        for _, row in clean.iterrows()
    ]


def fx_lookup(store: Store, local: str, reporting: str) -> FxLookup | None:
    """Rates converting ``local`` into ``reporting`` (direct pair, else the inverted one)."""
    if local == reporting:
        return None
    direct = store.read_latest(
        FX_DAILY,
        columns=["date", "rate"],
        filter=(pc.field("base") == local) & (pc.field("quote") == reporting),
    )
    if not direct.empty:
        return FxLookup(direct, f"{local}/{reporting}")
    inverse = store.read_latest(
        FX_DAILY,
        columns=["date", "rate"],
        filter=(pc.field("base") == reporting) & (pc.field("quote") == local),
    )
    inverse = inverse.assign(rate=1.0 / inverse["rate"])
    return FxLookup(inverse, f"1/({reporting}/{local})")


class StakesCollector(Collector[tuple[Holding, Investee]]):
    """The daily computed stake of every holding in each of its listed investees."""

    name = "stakes"
    tables = (HOLDINGS_STAKE,)
    jobs = ("daily", "weekly")
    requires = "holdings with investees"

    def targets(self, ctx: RunContext) -> list[tuple[Holding, Investee]]:
        return [(h, i) for h in ctx.settings.holdings for i in h.investees]

    def label(self, target: tuple[Holding, Investee]) -> str:
        holding, investee = target
        return f"{holding.parent}/{investee.company}"

    def collect(
        self,
        ctx: RunContext,
        result: CollectorResult,
        target: tuple[Holding, Investee],
        *,
        full: bool,
    ) -> None:
        holding, investee = target
        label = self.label(target)
        ticker = ctx.settings.investee_ticker(investee)
        if ticker is None:
            result.warnings.append(f"{label}: no price ticker configured for the investee")
            return
        prices = ctx.store.read_latest(
            PRICES_DAILY,
            columns=["date", "close", "currency", "stock_splits"],
            filter=pc.field("ticker") == ticker,
        )
        held = figures(
            ctx.store.read(
                HOLDINGS_STAKE,
                columns=["as_of_date", "shares_held", "source", "published_at", "retrieved_at"],
                filter=(pc.field("parent_id") == holding.parent)
                & (pc.field("investee_id") == investee.company)
                & pc.field("method").isin(["published", "reported"]),
            ),
            "shares_held",
        )
        if prices.empty or not held:
            missing = "prices" if prices.empty else "a published or reported share count"
            result.warnings.append(f"{label}: no {missing} yet, stake not computed")
            return
        outstanding = figures(
            ctx.store.read(
                SHARES_OUTSTANDING,
                columns=[
                    "as_of_date",
                    "shares_outstanding",
                    "source",
                    "published_at",
                    "retrieved_at",
                ],
                filter=pc.field("company_id") == investee.company,
            ),
            "shares_outstanding",
        )
        currencies = prices["currency"].dropna()
        local = str(currencies.iloc[-1]) if not currencies.empty else holding.reporting_currency
        frame = compute_stakes(
            parent_id=holding.parent,
            investee_id=investee.company,
            ticker=ticker,
            prices=prices,
            held=held,
            outstanding=outstanding,
            fx=fx_lookup(ctx.store, local, holding.reporting_currency),
            reporting_currency=holding.reporting_currency,
            retrieved_at=ctx.now(),
            collector_version=self.version,
        )
        missing_fx = int(frame["stake_value"].isna().sum()) if not frame.empty else 0
        if missing_fx:
            result.warnings.append(f"{label}: {missing_fx} days without an FX rate")
        self.write(ctx, result, HOLDINGS_STAKE, frame)
