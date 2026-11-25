"""Holding-company NAV sources and the computed daily stake."""

from __future__ import annotations

import io
import json
from datetime import UTC, date, datetime
from pathlib import Path

import openpyxl
import pandas as pd
import pytest

from conftest import NAV_PAGE_URL, Clock, Router, fixture_bytes, fixture_json
from sophron_data.collectors.base import RunContext
from sophron_data.config import Settings
from sophron_data.ownership.manual import (
    ManualCollector,
    ManualDataError,
    load_holdings_stake,
    load_publication_dates,
    pdf_candidates,
)
from sophron_data.ownership.nav_page import NavPageCollector, parse_nav_page, quarterly_nav_url
from sophron_data.ownership.quarterly import QuarterlyNavCollector, parse_quarterly_workbook
from sophron_data.ownership.report import (
    CASH,
    DEBT,
    FX_RATE,
    SEGMENT,
    SEGMENT_SUMMARY,
    UNLISTED,
    NavReport,
    clean_label,
    parse_long_date,
    parse_number,
)
from sophron_data.ownership.stakes import (
    Figure,
    FxLookup,
    KnownAt,
    SplitFactors,
    StakesCollector,
    compute_stakes,
)
from sophron_data.ownership.wayback import CDX_URL, WaybackNavCollector, parse_cdx
from sophron_data.schemas import (
    FX_DAILY,
    HOLDCO_NAV,
    HOLDCO_NAV_ITEMS,
    HOLDINGS_STAKE,
    PRICES_DAILY,
    SHARES_OUTSTANDING,
)

WORKBOOK_URL = "https://naspers-cloud-storage.cm.invdcloud-is.co.uk/ProsusNAV-300926.xlsx"


def nav_html(day: str = "25 November 2026") -> str:
    return fixture_bytes("prosus_nav_page.html").decode().replace("25 November 2026", day)


def quarterly_workbook() -> bytes:
    """Rebuild the quarterly NAV workbook from the captured cell values."""
    workbook = openpyxl.Workbook()
    workbook.active.title = "Contents"
    for name, cells in fixture_json("prosus_quarterly_nav_cells.json")["sheets"].items():
        sheet = workbook.create_sheet(name)
        for ref, value in cells:
            sheet[ref] = value
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def line(report: NavReport, item: str, category: str | None = None):  # type: ignore[no-untyped-def]
    matches = [
        x for x in report.lines if x.item == item and (category is None or x.category == category)
    ]
    assert len(matches) == 1, (item, matches)
    return matches[0]


class TestHelpers:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("2 039.5", 2039.5),
            ("( 6.7)", -6.7),
            ("(16.3)", -16.3),
            ("-", None),
            ("", None),
            (1.5, 1.5),
        ],
    )
    def test_parse_number(self, text: object, expected: float | None) -> None:
        assert parse_number(text) == expected

    def test_clean_label(self) -> None:
        assert clean_label("Listed assets1") == "Listed assets"
        assert clean_label("Net cash / (debt)4") == "Net cash / (debt)"
        assert clean_label("Net cash / (debt) - 30 September 2026") == "Net cash / (debt)"
        assert (
            clean_label("Exchange rates - source: Bloomberg:")
            == "Exchange rates - source: Bloomberg"
        )
        assert clean_label("Trip.com") == "Trip.com"

    def test_parse_long_date(self) -> None:
        assert parse_long_date("NAV Calculation for Prosus - 25 November 2026") == date(
            2026, 11, 25
        )
        assert parse_long_date("as at 1 Sept 2025") is None
        assert parse_long_date("as at 1 Sep 2025") == date(2025, 9, 1)


class TestNavPage:
    def test_statement(self) -> None:
        report = parse_nav_page(nav_html(), parent_id="prosus")
        assert report.as_of_date == date(2026, 11, 25)
        assert report.listed_asset_value == 94.6e9
        assert report.unlisted_asset_value == 33.1e9
        assert report.asset_value == 127.7e9
        assert report.net_cash == -6.7e9
        assert report.net_asset_value == 121.0e9
        assert (report.nav_per_share, report.nav_per_share_currency) == (53.1, "EUR")
        assert report.shares_in_issue == 2_072_000_000
        assert report.shares_in_issue_date == date(2026, 11, 20)
        assert report.warnings == ()

    def test_lines(self) -> None:
        report = parse_nav_page(nav_html(), parent_id="prosus")
        tencent = report.listed("Tencent")
        assert tencent is not None
        assert (tencent.shares_held, tencent.share_price, tencent.value) == (
            2_039_500_000,
            338.8,
            88.1e9,
        )
        assert line(report, "LatAm", SEGMENT).value == 8.3e9
        assert line(report, "iFood").segment == "LatAm"
        assert line(report, "iFood").category == UNLISTED
        other = [x for x in report.lines if x.item.startswith("Other (Stack Overflow")]
        assert other[0].category == UNLISTED and other[0].segment is None
        assert line(report, "Pro-forma cash").category == CASH
        assert line(report, "Debt").category == DEBT
        assert line(report, "USD/HKD").category == FX_RATE
        assert line(report, "USD/HKD").value == 7.84
        assert line(report, "Tencent", SEGMENT_SUMMARY).value == 88.1e9
        assert line(report, "Net asset value (ZAR)").value == 2122.0e9

    def test_quarterly_link(self) -> None:
        assert quarterly_nav_url(nav_html(), NAV_PAGE_URL) == WORKBOOK_URL

    def test_a_page_without_report_tables_is_an_error(self) -> None:
        with pytest.raises(ValueError, match="report date"):
            parse_nav_page("<html><body>maintenance</body></html>", parent_id="prosus")

    def test_collector(self, ctx: RunContext, router: Router) -> None:
        router.add(NAV_PAGE_URL, nav_html())
        result = NavPageCollector().run(ctx)
        assert result.ok, result.errors
        nav = ctx.store.read(HOLDCO_NAV)
        assert nav[["as_of_date", "published_at", "published_at_basis", "source"]].to_dict(
            "records"
        ) == [
            {
                "as_of_date": date(2026, 11, 25),
                "published_at": date(2026, 11, 25),
                "published_at_basis": "stated",
                "source": "prosus_nav_page",
            }
        ]
        stake = ctx.store.read(HOLDINGS_STAKE)
        assert stake["method"].tolist() == ["published"]
        assert stake["share_price_currency"].tolist() == ["HKD"]
        assert stake["fx_rate"].iloc[0] == pytest.approx(1 / 7.84, rel=0.01)
        assert ctx.store.count_rows(HOLDCO_NAV_ITEMS) > 30
        assert NavPageCollector().run(ctx).written == {
            "holdco_nav": 0,
            "holdco_nav_items": 0,
            "holdings_stake": 0,
        }


class TestQuarterlyWorkbook:
    def test_every_layout(self) -> None:
        reports = dict(parse_quarterly_workbook(quarterly_workbook(), parent_id="prosus"))
        assert sorted(reports) == [
            "NAV - June 2024",
            "NAV - September 2021",
            "NAV - September 2026",
        ]

        latest = reports["NAV - September 2026"]
        assert latest.as_of_date == date(2026, 9, 30)
        tencent = latest.listed("Tencent")
        assert tencent is not None and tencent.segment is None
        assert (tencent.shares_held, tencent.share_price) == (2_045_440_300, 431)
        assert latest.listed("Swiggy").segment == "India"  # type: ignore[union-attr]
        assert line(latest, "iFood").category == UNLISTED
        assert latest.net_asset_value == pytest.approx(146.714e9, rel=1e-4)
        assert latest.shares_in_issue == 2_091_134_630
        assert latest.listed_asset_value == pytest.approx(119.44e9, rel=1e-4)
        assert line(latest, "USD/HKD").value == 7.8468
        assert latest.warnings == ()

        mid_2024 = reports["NAV - June 2024"]
        assert mid_2024.listed("Tencent").shares_held == 2_285_031_300  # type: ignore[union-attr]
        assert line(mid_2024, "Food Delivery", UNLISTED).value == 8.032e9
        assert line(mid_2024, "Food Delivery", SEGMENT_SUMMARY).value == pytest.approx(
            13.694e9, rel=1e-3
        )
        assert mid_2024.warnings == ()

        early = reports["NAV - September 2021"]
        assert early.listed("Delivery Hero") is not None
        assert early.nav_per_share == pytest.approx(129.63, rel=1e-4)
        assert early.warnings == ()

    def test_collector_keeps_first_seen_dates_and_applies_overrides(
        self, ctx: RunContext, router: Router, clock: Clock, settings: Settings
    ) -> None:
        router.add(NAV_PAGE_URL, nav_html()).add(WORKBOOK_URL, quarterly_workbook())
        assert QuarterlyNavCollector().run(ctx).ok
        nav = ctx.store.read(HOLDCO_NAV)
        assert set(nav["published_at"]) == {date(2026, 11, 25)}
        assert set(nav["published_at_basis"]) == {"first_seen"}

        clock.advance(days=3)
        assert QuarterlyNavCollector().run(ctx).written["holdco_nav"] == 0  # dates kept stable

        backfill = settings.manual.directory
        (Path(backfill) / "publication_dates.csv").write_text(
            "parent_id,as_of_date,source,published_at,notes\n"
            "prosus,2024-06-30,prosus_quarterly_nav,2024-08-21,trading statement\n"
        )
        result = QuarterlyNavCollector().run(ctx)
        assert result.written["holdco_nav"] == 1
        june = ctx.store.read_latest(HOLDCO_NAV)
        june = june[june["as_of_date"] == date(2024, 6, 30)].iloc[0]
        assert (june["published_at"], june["published_at_basis"]) == (
            date(2024, 8, 21),
            "document_date",
        )


class TestWayback:
    def test_cdx_rows(self) -> None:
        captures = parse_cdx(fixture_json("wayback_cdx_prosus_nav.json"))
        assert [c.timestamp for c in captures] == [
            "20241107223326",
            "20250118042719",
            "20261117170152",
        ]
        assert captures[0].snapshot_url == (
            "https://web.archive.org/web/20241107223326id_/"
            "https://www.prosus.com/investors/investing-in-prosus/net-asset-value"
        )

    def test_backfill(self, ctx: RunContext, router: Router) -> None:
        router.add(CDX_URL, fixture_bytes("wayback_cdx_prosus_nav.json"))
        router.add("https://web.archive.org/web/20241107", nav_html("7 November 2024"))
        router.add("https://web.archive.org/web/20250118", "<html><body>old layout</body></html>")
        router.add("https://web.archive.org/web/20261117", nav_html("17 November 2026"))
        result = WaybackNavCollector().run(ctx)
        assert result.ok and len(result.warnings) == 1  # the unrecognised layout
        nav = ctx.store.read(HOLDCO_NAV).sort_values("as_of_date")
        assert nav["as_of_date"].tolist() == [date(2024, 11, 7), date(2026, 11, 17)]
        assert set(nav["source"]) == {"prosus_nav_page_wayback"}
        assert (
            nav["source_url"].iloc[0].startswith("https://web.archive.org/web/20241107223326id_/")
        )

        router.requests.clear()
        WaybackNavCollector().run(ctx)
        snapshots = [u for u in router.urls() if "/web/" in u]
        assert snapshots == ["https://web.archive.org/web/20250118042719id_/" + NAV_PAGE_URL]


class TestManual:
    def test_stakes_are_converted_from_report_units(self, settings: Settings) -> None:
        content = (
            b"# Prosus annual report 2021, p. 10\n"
            b"parent_id,investee_id,as_of_date,published_at,shares_held_m,percent_owned,source_url\n"
            b"prosus,tencent,2021-03-31,2021-06-21,2769.3,28.9,https://example.com/ar2021.pdf#page=10\n"
        )
        frame = load_holdings_stake(content, settings, {"source": "manual"})
        row = frame.iloc[0]
        assert (row["shares_held"], row["pct_owned"], row["method"]) == (
            2_769_300_000,
            0.289,
            "reported",
        )
        assert (row["published_at"], row["published_at_basis"]) == (
            date(2021, 6, 21),
            "document_date",
        )

    @pytest.mark.parametrize(
        ("row", "message"),
        [
            ("prosus,tencent,2021-31-03,2021-06-21", "line 2, as_of_date: not a YYYY-MM-DD date"),
            (
                "prosus,nobody,2021-03-31,2021-06-21",
                "line 2, investee_id: 'nobody' is not a configured",
            ),
            ("prosus,tencent,2021-03-31,2021-01-01", "line 2, published_at: 2021-01-01 is before"),
        ],
    )
    def test_errors_name_the_line(self, settings: Settings, row: str, message: str) -> None:
        content = f"parent_id,investee_id,as_of_date,published_at\n{row}\n".encode()
        with pytest.raises(ManualDataError, match=message):
            load_holdings_stake(content, settings, {})

    def test_unknown_columns_are_rejected(self, settings: Settings) -> None:
        content = b"parent_id,investee_id,as_of_date,published_at,shares\n"
        with pytest.raises(ManualDataError, match="unknown columns"):
            load_holdings_stake(content, settings, {})

    def test_publication_dates(self) -> None:
        dates = load_publication_dates(
            b"parent_id,as_of_date,source,published_at\nprosus,2024-06-30,prosus_quarterly_nav,2024-08-21\n"
        )
        assert dates[("prosus", date(2024, 6, 30), "prosus_quarterly_nav")].published_at == date(
            2024, 8, 21
        )

    def test_collector(self, ctx: RunContext, backfill_dir: Path) -> None:
        (backfill_dir / "shares_outstanding.csv").write_text(
            "company_id,as_of_date,shares_outstanding_m,published_at,source_url\n"
            "tencent,2026-09-30,9150.5,2026-10-06,https://www.hkexnews.hk/x.pdf\n"
        )
        (backfill_dir / "holdco_nav.csv").write_text(
            "parent_id,as_of_date,currency,published_at,net_asset_value_bn\n"
            "prosus,2021-03-31,USD,2021-06-21,oops\n"
        )
        result = ManualCollector().run(ctx)
        assert result.written["shares_outstanding"] == 1
        assert result.errors == [
            "holdco_nav.csv: ManualDataError: holdco_nav.csv line 2, net_asset_value_bn: "
            "not a number: 'oops'"
        ]
        assert ctx.store.read(SHARES_OUTSTANDING)["shares_outstanding"].tolist() == [9_150_500_000]

    def test_pdf_candidates(self, tmp_path: Path) -> None:
        path = tmp_path / "report.pdf"
        path.write_bytes(
            tiny_pdf(
                [
                    "Prosus held 2 769.3 million Tencent shares (28.9%)",
                    "Tencent is a leading internet company",
                    "Revenue grew 12%",
                ]
            )
        )
        found = list(pdf_candidates(path, ["tencent"]))
        assert [c.text for c in found] == ["Prosus held 2 769.3 million Tencent shares (28.9%)"]
        assert found[0].page == 1


def tiny_pdf(lines: list[str]) -> bytes:
    """A one-page PDF with the given lines of text (enough for pypdf's text extraction)."""
    body = " ".join(f"({text}) Tj 0 -16 Td" for text in lines)
    content = f"BT /F1 11 Tf 72 720 Td {body} ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(content)} >>\nstream\n{content}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{obj}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return out


def figure(value: float, as_of: date, published: date, source: str = "x") -> Figure:
    return Figure(value, as_of, published, source)


class TestStakeMath:
    def test_known_at_only_sees_published_figures(self) -> None:
        known = KnownAt(
            [
                figure(100, date(2026, 3, 31), date(2026, 6, 20)),  # annual report, published late
                figure(90, date(2026, 5, 1), date(2026, 5, 1)),  # daily page
            ]
        )
        assert known.at(date(2026, 4, 30)) is None
        assert known.at(date(2026, 5, 1)).value == 90  # type: ignore[union-attr]
        # Published later but about an earlier date: the newer as-of date still wins.
        assert known.at(date(2026, 6, 30)).value == 90  # type: ignore[union-attr]

    def test_known_at_waits_for_a_figure_dated_after_the_day(self) -> None:
        known = KnownAt(
            [
                figure(100, date(2026, 9, 30), date(2026, 11, 25)),  # quarterly sheet
                figure(90, date(2026, 11, 26), date(2026, 11, 25)),  # evening page, next day's date
            ]
        )
        assert known.at(date(2026, 11, 25)).value == 100  # type: ignore[union-attr]
        assert known.at(date(2026, 11, 26)).value == 90  # type: ignore[union-attr]

    def test_split_factors(self) -> None:
        splits = SplitFactors([(date(2026, 6, 1), 5.0), (date(2026, 9, 1), 2.0)])
        assert splits.after(date(2026, 5, 31)) == 10.0
        assert splits.after(date(2026, 6, 1)) == 2.0
        assert splits.after(date(2026, 9, 1)) == 1.0

    def test_fx_lookup_has_a_maximum_age(self) -> None:
        fx = FxLookup(pd.DataFrame({"date": [date(2026, 11, 2)], "rate": [0.128]}), "HKD/USD")
        assert fx.at(date(2026, 11, 6)) == (0.128, date(2026, 11, 2))
        assert fx.at(date(2026, 11, 9)) is None
        assert fx.at(date(2026, 11, 1)) is None

    def test_stake_series_with_a_split(self) -> None:
        prices = pd.DataFrame(
            {
                "date": [date(2026, 5, 29), date(2026, 6, 1), date(2026, 6, 2)],
                # Split-adjusted closes, as a data source shows them after a 5:1 split on 1 June.
                "close": [100.0, 101.0, 102.0],
                "currency": ["HKD"] * 3,
                "stock_splits": [0.0, 5.0, 0.0],
            }
        )
        frame = compute_stakes(
            parent_id="prosus",
            investee_id="tencent",
            ticker="0700.HK",
            prices=prices,
            held=[figure(1_000, date(2026, 5, 29), date(2026, 5, 29))],
            outstanding=[figure(10_000, date(2026, 5, 29), date(2026, 5, 29))],
            fx=FxLookup(pd.DataFrame({"date": [date(2026, 5, 29)], "rate": [0.128]}), "HKD/USD"),
            reporting_currency="USD",
            retrieved_at=datetime(2026, 6, 3, tzinfo=UTC),
            collector_version="stakes/test",
        )
        before, after = frame.iloc[0], frame.iloc[1]
        assert (before["shares_held"], before["share_price"]) == (1_000, 500.0)  # pre-split units
        assert (after["shares_held"], after["share_price"]) == (5_000, 101.0)
        assert after["stake_value"] == pytest.approx(5_000 * 101.0 * 0.128)
        assert before["pct_owned"] == after["pct_owned"] == 0.1
        assert json.loads(after["inputs"])["shares_held"]["as_of_date"] == "2026-05-29"
        assert set(frame["published_at_basis"]) == {"derived"}
        HOLDINGS_STAKE.conform(frame)


class TestStakesCollector:
    def test_daily_series_from_the_nav_page(
        self, ctx: RunContext, router: Router, clock: Clock
    ) -> None:
        router.add(NAV_PAGE_URL, nav_html("24 November 2026"))
        clock.current = datetime(2026, 11, 24, 20, 0, tzinfo=UTC)
        NavPageCollector().run(ctx)
        provenance = {
            "source": "test",
            "source_url": None,
            "retrieved_at": clock.current,
            "collector_version": "t",
            "raw_ref": None,
        }
        days = [date(2026, 11, 23), date(2026, 11, 24), date(2026, 11, 25)]
        ctx.store.append(
            PRICES_DAILY,
            pd.DataFrame(
                {
                    "ticker": "0700.HK",
                    "date": days,
                    "currency": "HKD",
                    "close": [330.0, 338.8, 340.0],
                    "stock_splits": 0.0,
                    "published_at": days,
                    "published_at_basis": "trade_date",
                    **provenance,
                }
            ),
        )
        ctx.store.append(
            FX_DAILY,
            pd.DataFrame(
                {
                    "base": "USD",
                    "quote": "HKD",
                    "date": days,
                    "rate": 7.84,
                    "published_at": days,
                    "published_at_basis": "trade_date",
                    **provenance,
                }
            ),
        )
        ctx.store.append(
            SHARES_OUTSTANDING,
            pd.DataFrame(
                {
                    "company_id": ["tencent"],
                    "as_of_date": [date(2026, 10, 31)],
                    "shares_outstanding": [9.1e9],
                    "published_at": [date(2026, 11, 5)],
                    "published_at_basis": ["document_date"],
                    **provenance,
                }
            ),
        )
        result = StakesCollector().run(ctx)
        assert result.ok, result.errors
        computed = ctx.store.read_latest(HOLDINGS_STAKE)
        computed = computed[computed["method"] == "computed"].sort_values("as_of_date")
        # Nothing before the first published share count (24 November).
        assert computed["as_of_date"].tolist() == [date(2026, 11, 24), date(2026, 11, 25)]
        last = computed.iloc[-1]
        assert last["stake_value"] == pytest.approx(2_039_500_000 * 340.0 / 7.84)
        assert last["pct_owned"] == pytest.approx(2_039_500_000 / 9.1e9)
        assert json.loads(last["inputs"])["fx"]["pair"] == "1/(USD/HKD)"
        assert StakesCollector().run(ctx).written["holdings_stake"] == 0
