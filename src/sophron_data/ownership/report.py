"""A holding company's NAV statement, independent of where it was read from.

The Prosus NAV page, its quarterly NAV workbook and archived copies of the page print the same
statement: listed holdings (shares held, share price, value), unlisted holdings by segment, asset
value, net cash or debt, NAV in several currencies, NAV per share, shares in issue and exchange
rates. Each parser turns its layout into :class:`ReportLine` rows (label, nesting level, numbers
as printed); :func:`build_report` classifies the lines into a :class:`NavReport`, and
:func:`report_frames` turns the report into rows for ``holdco_nav``, ``holdco_nav_items`` and
``holdings_stake``.
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import TYPE_CHECKING, Any

import pandas as pd

from sophron_data.config import Holding
from sophron_data.provenance import Provenance
from sophron_data.schemas import HOLDCO_NAV, HOLDCO_NAV_ITEMS, HOLDINGS_STAKE, TableSpec

if TYPE_CHECKING:
    from sophron_data.collectors.base import Collector, CollectorResult, RunContext

BILLION = 1e9
MILLION = 1e6

LISTED = "listed"
UNLISTED = "unlisted"
SEGMENT = "segment"
SUBTOTAL = "subtotal"
TOTAL = "total"
NET_CASH = "net_cash"
CASH = "cash"
DEBT = "debt"
NAV_PER_SHARE = "nav_per_share"
SHARES_IN_ISSUE = "shares_in_issue"
FX_RATE = "fx_rate"
SEGMENT_SUMMARY = "segment_summary"

_MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name} | {
    name.lower(): i for i, name in enumerate(calendar.month_abbr) if name
}
_LONG_DATE = re.compile(r"(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(\d{4})")
_SUPERSCRIPTS = str.maketrans("", "", "⁰¹²³⁴⁵⁶⁷⁸⁹")
_FOOTNOTE = re.compile(r"(?<=[A-Za-z)])\d{1,2}$")
_DATE_SUFFIX = re.compile(r"\s+-\s+\d{1,2}\s+[A-Za-z]{3,9}\.?\s+\d{4}$")
_FX_PAIR = re.compile(r"^([A-Z]{3})\s*/?\s*([A-Z]{3})$")


@dataclass(frozen=True, slots=True)
class ReportLine:
    """One printed line of a NAV statement, with numbers in the units printed."""

    label: str
    level: int = 0
    """0 for a top-level line; 1 for a line indented under the closest shallower line; ..."""

    shares_m: float | None = None
    """Shares held, in millions."""

    price: float | None = None
    """Share price in the listing's local currency."""

    value: float | None = None
    """Value in billions of the reporting currency (or a rate, an amount per share, ...)."""


@dataclass(frozen=True, slots=True)
class NavLine:
    """A classified line, in full units."""

    item: str
    item_label: str
    category: str
    segment: str | None = None
    shares_held: float | None = None
    share_price: float | None = None
    value: float | None = None
    currency: str | None = None


@dataclass(frozen=True)
class NavReport:
    parent_id: str
    as_of_date: date
    currency: str
    lines: tuple[NavLine, ...] = ()
    asset_value: float | None = None
    listed_asset_value: float | None = None
    unlisted_asset_value: float | None = None
    net_cash: float | None = None
    net_asset_value: float | None = None
    nav_per_share: float | None = None
    nav_per_share_currency: str | None = None
    shares_in_issue: float | None = None
    shares_in_issue_date: date | None = None
    warnings: tuple[str, ...] = field(default=(), compare=False)

    def listed(self, label: str) -> NavLine | None:
        """The listed holding printed as ``label`` (case-insensitive, footnotes ignored)."""
        wanted = clean_label(label).casefold()
        for line in self.lines:
            if line.category == LISTED and line.item.casefold() == wanted:
                return line
        return None


@dataclass(frozen=True)
class _Rule:
    pattern: re.Pattern[str]
    category: str | None
    """None for header lines that are not stored themselves (exchange rates, notes)."""

    section: str | None
    """What the lines nested under this one are: listed, unlisted, net_cash, fx, ..."""

    item: str | None = None
    """Canonical item name; None keeps the printed label."""

    summary: str | None = None
    """NavReport field filled from the line's value."""


_STOP = "stop"
_RULES: tuple[_Rule, ...] = (
    _Rule(re.compile(r"^notes?$"), None, _STOP),
    _Rule(re.compile(r"^exchange rates?\b"), None, "fx"),
    _Rule(
        re.compile(r"segmental summary"), SUBTOTAL, SEGMENT_SUMMARY, "Asset value segmental summary"
    ),
    _Rule(
        re.compile(r"^listed asset value$"),
        SUBTOTAL,
        None,
        "Listed asset value",
        "listed_asset_value",
    ),
    _Rule(
        re.compile(r"^unlisted asset value$"),
        SUBTOTAL,
        None,
        "Unlisted asset value",
        "unlisted_asset_value",
    ),
    _Rule(re.compile(r"^listed assets\b"), SUBTOTAL, LISTED, "Listed assets", "listed_asset_value"),
    _Rule(
        re.compile(r"^unlisted assets\b"),
        SUBTOTAL,
        UNLISTED,
        "Unlisted assets",
        "unlisted_asset_value",
    ),
    _Rule(re.compile(r"^(total )?asset value$"), TOTAL, None, "Asset value", "asset_value"),
    _Rule(re.compile(r"^net (cash|debt)\b"), NET_CASH, NET_CASH, "Net cash / (debt)", "net_cash"),
    _Rule(re.compile(r"^net asset value per share\b"), NAV_PER_SHARE, None),
    _Rule(re.compile(r"^net asset value\b"), TOTAL, None),
    _Rule(
        re.compile(r"^(net )?(total )?shares in issue\b"),
        SHARES_IN_ISSUE,
        None,
        "Net total shares in issue",
        "shares_in_issue",
    ),
)


def normalize_space(text: str) -> str:
    return " ".join(text.split())


def clean_label(text: str) -> str:
    """Printed label -> item name: no footnote markers, no trailing ``- 30 September 2026``."""
    label = normalize_space(text.translate(_SUPERSCRIPTS))
    label = _DATE_SUFFIX.sub("", label)
    label = _FOOTNOTE.sub("", label)
    return label.rstrip(" :").strip()


def parse_number(value: Any) -> float | None:
    """``2 039.5`` -> 2039.5, ``( 6.7)`` -> -6.7; blanks and dashes -> None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return None if pd.isna(value) else float(value)
    text = normalize_space(str(value)).replace("−", "-").replace(",", "").replace(" ", "")
    if text in {"", "-", "–", "—", "n/a", "na"}:
        return None
    negative = text.startswith("(") and text.endswith(")")
    text = text.strip("()")
    try:
        number = float(text)
    except ValueError:
        return None
    return -number if negative else number


def parse_long_date(text: str) -> date | None:
    """The first ``30 September 2026`` style date in ``text``."""
    for day, month, year in _LONG_DATE.findall(text):
        month_number = _MONTHS.get(month.lower())
        if month_number:
            try:
                return date(int(year), month_number, int(day))
            except ValueError:
                continue
    return None


def label_currency(label: str) -> str | None:
    lowered = label.lower()
    if "€" in label or "eur" in lowered:
        return "EUR"
    if "zar" in lowered or "r'bn" in lowered:
        return "ZAR"
    if "$" in label or "usd" in lowered:
        return "USD"
    return None


def _has_numbers(line: ReportLine) -> bool:
    return any(v is not None for v in (line.shares_m, line.price, line.value))


def _money(value: float | None) -> float | None:
    return None if value is None else round(value * BILLION, 2)


def _shares(value: float | None) -> float | None:
    return None if value is None else float(round(value * MILLION))


def build_report(
    parent_id: str,
    as_of_date: date,
    lines: Sequence[ReportLine],
    *,
    currency: str = "USD",
    nav_per_share_currency: str = "EUR",
) -> NavReport:
    """Classify printed lines into a :class:`NavReport`.

    Top-level lines are matched against known labels (listed assets, asset value, net cash,
    NAV, ...); any other top-level line is a holding, or a segment when lines are nested under it
    and it has no share data (the layout used from 2025). Nested lines take their meaning from
    the section they are in.
    """
    items: list[NavLine] = []
    seen: set[tuple[str, str | None, str]] = set()
    summary: dict[str, Any] = {}
    per_share: list[NavLine] = []
    section: str | None = None
    segments: dict[int, str] = {}

    def add(line: NavLine) -> None:
        key = (line.category, line.segment, line.item)
        if key not in seen:  # a statement can repeat a line (e.g. asset value); keep the first
            seen.add(key)
            items.append(line)

    for index, line in enumerate(lines):
        printed = normalize_space(line.label)
        if not printed:
            continue
        item = clean_label(printed)
        has_children = index + 1 < len(lines) and lines[index + 1].level > line.level
        holding_data = line.shares_m is not None or line.price is not None
        segment = next(
            (segments[lvl] for lvl in sorted(segments, reverse=True) if lvl < line.level), None
        )
        for lvl in [lvl for lvl in segments if lvl >= line.level]:
            del segments[lvl]

        if line.level == 0:
            rule = next((r for r in _RULES if r.pattern.search(item.lower())), None)
            if rule is not None:
                if rule.section == _STOP:
                    break
                section = rule.section
                if rule.category is None or line.value is None:
                    continue
                nav_line = _summary_line(rule, item, printed, line.value, currency)
                add(nav_line)
                if rule.summary and rule.summary not in summary:
                    summary[rule.summary] = nav_line.value
                if (
                    rule.category == TOTAL
                    and rule.summary is None
                    and nav_line.currency == currency
                ):
                    summary.setdefault("net_asset_value", nav_line.value)
                if rule.category == NAV_PER_SHARE:
                    per_share.append(nav_line)
                if rule.category == SHARES_IN_ISSUE:
                    summary.setdefault("shares_in_issue_date", parse_long_date(printed))
                continue
            section = None

        if section == "fx":
            pair = _FX_PAIR.match(item.upper())
            if pair and line.value is not None:
                name = f"{pair.group(1)}/{pair.group(2)}"
                add(NavLine(name, printed, FX_RATE, value=line.value))
            continue
        if section == NET_CASH:
            category = DEBT if "debt" in item.lower() else CASH
            if line.value is not None:
                add(
                    NavLine(
                        item,
                        printed,
                        category,
                        segment,
                        value=_money(line.value),
                        currency=currency,
                    )
                )
            continue

        if has_children and not holding_data:
            category = SEGMENT_SUMMARY if section == SEGMENT_SUMMARY else SEGMENT
            segments[line.level] = item
            if line.value is not None:
                add(
                    NavLine(
                        item,
                        printed,
                        category,
                        segment,
                        value=_money(line.value),
                        currency=currency,
                    )
                )
            continue
        if not _has_numbers(line):
            continue
        if section == SEGMENT_SUMMARY:
            category = SEGMENT_SUMMARY
        elif section == LISTED or holding_data:
            category = LISTED
        else:
            category = UNLISTED
        add(
            NavLine(
                item,
                printed,
                category,
                segment,
                shares_held=_shares(line.shares_m),
                share_price=line.price,
                value=_money(line.value),
                currency=currency,
            )
        )

    nav_per_share = next((p for p in per_share if p.currency == nav_per_share_currency), None)
    if nav_per_share is None and per_share:
        nav_per_share = per_share[0]
    report = NavReport(
        parent_id=parent_id,
        as_of_date=as_of_date,
        currency=currency,
        lines=tuple(items),
        asset_value=summary.get("asset_value"),
        listed_asset_value=summary.get("listed_asset_value"),
        unlisted_asset_value=summary.get("unlisted_asset_value"),
        net_cash=summary.get("net_cash"),
        net_asset_value=summary.get("net_asset_value"),
        nav_per_share=nav_per_share.value if nav_per_share else None,
        nav_per_share_currency=nav_per_share.currency if nav_per_share else None,
        shares_in_issue=summary.get("shares_in_issue"),
        shares_in_issue_date=summary.get("shares_in_issue_date"),
    )
    return _with_warnings(report)


def _summary_line(rule: _Rule, item: str, printed: str, value: float, currency: str) -> NavLine:
    if rule.category == SHARES_IN_ISSUE:
        count = _shares(value) if value < MILLION else float(round(value))  # printed in millions
        return NavLine(rule.item or item, printed, SHARES_IN_ISSUE, value=count)
    line_currency = label_currency(printed) or currency
    if rule.category == NAV_PER_SHARE:
        name = f"Net asset value per share ({line_currency})"
        return NavLine(name, printed, NAV_PER_SHARE, value=value, currency=line_currency)
    if rule.category == TOTAL and rule.item is None:
        name = f"Net asset value ({line_currency})"
        return NavLine(name, printed, TOTAL, value=_money(value), currency=line_currency)
    assert rule.category is not None
    return NavLine(
        rule.item or item, printed, rule.category, value=_money(value), currency=currency
    )


def _with_warnings(report: NavReport, tolerance: float = 0.01) -> NavReport:
    """Arithmetic cross-checks of the statement; mismatches usually mean a layout change."""
    warnings: list[str] = []

    def check(name: str, expected: float | None, actual: float | None) -> None:
        if expected is None or actual is None or expected == 0:
            return
        if abs(actual / expected - 1) > tolerance:
            warnings.append(f"{report.parent_id} {report.as_of_date}: {name} does not add up")

    if report.listed_asset_value is not None and report.unlisted_asset_value is not None:
        check(
            "asset value",
            report.asset_value,
            report.listed_asset_value + report.unlisted_asset_value,
        )
    if report.asset_value is not None and report.net_cash is not None:
        check("net asset value", report.net_asset_value, report.asset_value + report.net_cash)
    if report.net_asset_value is None:
        warnings.append(f"{report.parent_id} {report.as_of_date}: no net asset value found")
    return replace(report, warnings=tuple(warnings))


@dataclass(frozen=True)
class ReportFrames:
    nav: pd.DataFrame
    items: pd.DataFrame
    stakes: pd.DataFrame

    def tables(self) -> list[tuple[TableSpec, pd.DataFrame]]:
        return [
            (HOLDCO_NAV, self.nav),
            (HOLDCO_NAV_ITEMS, self.items),
            (HOLDINGS_STAKE, self.stakes),
        ]


def report_frames(report: NavReport, holding: Holding, provenance: Provenance) -> ReportFrames:
    columns = provenance.columns()
    nav = pd.DataFrame(
        [
            {
                "parent_id": report.parent_id,
                "as_of_date": report.as_of_date,
                "currency": report.currency,
                "asset_value": report.asset_value,
                "listed_asset_value": report.listed_asset_value,
                "unlisted_asset_value": report.unlisted_asset_value,
                "net_cash": report.net_cash,
                "net_asset_value": report.net_asset_value,
                "nav_per_share": report.nav_per_share,
                "nav_per_share_currency": report.nav_per_share_currency,
                "shares_in_issue": report.shares_in_issue,
                "shares_in_issue_date": report.shares_in_issue_date,
                **columns,
            }
        ],
        columns=HOLDCO_NAV.column_names,
    )
    items = pd.DataFrame(
        [
            {
                "parent_id": report.parent_id,
                "as_of_date": report.as_of_date,
                "item": line.item,
                "item_label": line.item_label,
                "category": line.category,
                "segment": line.segment,
                "shares_held": line.shares_held,
                "share_price": line.share_price,
                "value": line.value,
                "currency": line.currency,
                **columns,
            }
            for line in report.lines
        ],
        columns=HOLDCO_NAV_ITEMS.column_names,
    )
    stakes = pd.DataFrame(
        _published_stakes(report, holding, columns),
        columns=HOLDINGS_STAKE.column_names,
    )
    return ReportFrames(nav, items, stakes)


def _published_stakes(
    report: NavReport, holding: Holding, provenance: dict[str, Any]
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for investee in holding.investees:
        line = report.listed(investee.nav_label)
        if line is None or line.shares_held is None:
            continue
        fx_rate = None
        if line.value and line.share_price:
            fx_rate = line.value / (line.shares_held * line.share_price)
        rows.append(
            {
                "parent_id": report.parent_id,
                "investee_id": investee.company,
                "as_of_date": report.as_of_date,
                "shares_held": line.shares_held,
                "pct_owned": None,
                "investee_shares_outstanding": None,
                "share_price": line.share_price,
                "share_price_currency": investee.price_currency,
                "fx_rate": fx_rate,
                "stake_value": line.value,
                "currency": line.currency,
                "method": "published",
                "inputs": None,
                "notes": "fx_rate implied by the published value" if fx_rate else None,
                **provenance,
            }
        )
    return rows


def write_report(
    collector: Collector[Any],
    ctx: RunContext,
    result: CollectorResult,
    report: NavReport,
    holding: Holding,
    provenance: Provenance,
) -> None:
    """Write a parsed report to the three NAV tables and pass on its cross-check warnings."""
    for spec, frame in report_frames(report, holding, provenance).tables():
        collector.write(ctx, result, spec, frame)
    result.warnings.extend(report.warnings)
