"""Schemas, the store, the HTTP client and configuration."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pandas as pd
import pytest

from conftest import Router
from sophron_data.config import ConfigError, Settings
from sophron_data.http import HttpClient, HttpError, RateLimitedError
from sophron_data.provenance import PublishedBasis
from sophron_data.schemas import FX_DAILY, PRICES_DAILY, SchemaError, get_table, row_hashes
from sophron_data.storage import Store

RETRIEVED = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)


def fx_rows(
    rate: float = 0.128, retrieved_at: datetime = RETRIEVED, **extra: object
) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "base": "HKD",
                "quote": "USD",
                "date": date(2026, 11, 24),
                "rate": rate,
                "ticker": "HKDUSD=X",
                "source": "yfinance",
                "source_url": "https://example.com",
                "published_at": date(2026, 11, 24),
                "published_at_basis": PublishedBasis.TRADE_DATE.value,
                "retrieved_at": retrieved_at,
                "collector_version": "fx/test",
                "raw_ref": None,
                **extra,
            }
        ]
    )


class TestSchemas:
    def test_conform_fills_missing_nullable_columns(self) -> None:
        table = FX_DAILY.conform(fx_rows().drop(columns=["ticker", "raw_ref"]))
        assert table.schema == FX_DAILY.write_schema
        assert table.column("ticker").to_pylist() == [None]

    def test_conform_rejects_unknown_columns(self) -> None:
        with pytest.raises(SchemaError, match="unexpected columns"):
            FX_DAILY.conform(fx_rows(extra_column=1))

    def test_conform_rejects_nulls_in_required_columns(self) -> None:
        with pytest.raises(SchemaError, match="nulls in required columns"):
            FX_DAILY.conform(fx_rows(rate=None))

    def test_conform_reports_bad_values(self) -> None:
        with pytest.raises(SchemaError, match=r"fx_daily\.rate"):
            FX_DAILY.conform(fx_rows(rate="not a number"))

    def test_row_hash_ignores_retrieval_metadata(self) -> None:
        first = FX_DAILY.conform(fx_rows())
        later = FX_DAILY.conform(fx_rows(retrieved_at=datetime(2026, 12, 1, tzinfo=UTC)))
        changed = FX_DAILY.conform(fx_rows(rate=0.129))
        hashes = [row_hashes(t, FX_DAILY.hash_columns)[0].as_py() for t in (first, later, changed)]
        assert hashes[0] == hashes[1] != hashes[2]

    def test_get_table_names_known_tables(self) -> None:
        assert get_table("prices_daily") is PRICES_DAILY
        with pytest.raises(SchemaError, match="known tables"):
            get_table("nope")


class TestStore:
    def test_save_raw_stores_each_distinct_payload_once(self, store: Store) -> None:
        args = {"source": "s", "dataset": "d", "key": "k/1", "extension": "json"}
        later = datetime(2026, 11, 26, tzinfo=UTC)
        first = store.save_raw(payload=b'{"a": 1}', retrieved_at=RETRIEVED, **args)
        again = store.save_raw(payload=b'{"a": 1}', retrieved_at=later, **args)
        changed = store.save_raw(payload=b'{"a": 2}', retrieved_at=later, **args)
        assert first.is_new and not again.is_new and changed.is_new
        assert again.path == first.path
        assert first.path.startswith("raw/s/d/k_1/") and first.path.endswith(".json.gz")
        assert store.read_raw(first.path) == b'{"a": 1}'
        assert store.raw_files("s", "d", "k/1") == [first.path, changed.path]

    def test_append_skips_rows_already_stored(self, store: Store) -> None:
        assert store.append(FX_DAILY, fx_rows()).written == 1
        result = store.append(FX_DAILY, fx_rows(retrieved_at=datetime(2026, 12, 1, tzinfo=UTC)))
        assert (result.written, result.skipped) == (0, 1)
        assert store.append(FX_DAILY, fx_rows(rate=0.129)).written == 1
        assert store.count_rows(FX_DAILY) == 2

    def test_append_drops_duplicates_within_a_batch(self, store: Store) -> None:
        result = store.append(FX_DAILY, pd.concat([fx_rows(), fx_rows()]))
        assert (result.written, result.skipped) == (1, 1)

    def test_read_latest_keeps_the_newest_retrieval(self, store: Store) -> None:
        store.append(FX_DAILY, fx_rows(rate=0.128))
        store.append(FX_DAILY, fx_rows(rate=0.129, retrieved_at=datetime(2026, 11, 26, tzinfo=UTC)))
        latest = store.read_latest(FX_DAILY, columns=["date", "rate"])
        assert latest.to_dict("records") == [{"date": date(2026, 11, 24), "rate": 0.129}]

    def test_compact_merges_files_and_keeps_rows(self, store: Store) -> None:
        store.append(FX_DAILY, fx_rows(rate=0.128))
        store.append(FX_DAILY, fx_rows(rate=0.129))
        assert store.compact(FX_DAILY) == 2
        assert len(store.table_files("fx_daily")) == 1
        assert store.count_rows(FX_DAILY) == 2
        assert store.append(FX_DAILY, fx_rows(rate=0.129)).written == 0

    def test_read_of_an_empty_table_has_the_schema(self, store: Store) -> None:
        frame = store.read(PRICES_DAILY, columns=["ticker", "date"])
        assert list(frame.columns) == ["ticker", "date"] and frame.empty

    def test_works_on_any_fsspec_filesystem(self) -> None:
        store = Store("memory://sophron-tests")
        store.append(FX_DAILY, fx_rows())
        assert not store.is_local
        assert store.read(FX_DAILY)["rate"].tolist() == [0.128]
        store.write_json("state/x.json", {"a": 1})
        assert store.read_json("state/x.json") == {"a": 1}
        assert store.read_json("state/missing.json") is None


class TestHttpClient:
    def test_retries_rate_limits_honouring_retry_after(self) -> None:
        calls: list[int] = []
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(1)
            if len(calls) < 3:
                return httpx.Response(429, headers={"Retry-After": "7"}, content=b"slow down")
            return httpx.Response(200, json={"ok": True})

        client = HttpClient(
            user_agent="t", transport=httpx.MockTransport(handler), sleep=sleeps.append
        )
        assert client.get_json("https://api.example.com/x") == {"ok": True}
        assert sleeps == [7.0, 7.0]

    def test_gives_up_with_a_clear_error(self) -> None:
        router = Router().add("https://api.example.com", "busy", status=429)
        client = HttpClient(
            user_agent="t",
            transport=httpx.MockTransport(router),
            sleep=lambda _: None,
            max_retries=1,
        )
        with pytest.raises(RateLimitedError, match="HTTP 429"):
            client.get("https://api.example.com/x")
        assert len(router.requests) == 2

    def test_does_not_retry_client_errors(self) -> None:
        router = Router()
        client = HttpClient(
            user_agent="t", transport=httpx.MockTransport(router), sleep=lambda _: None
        )
        with pytest.raises(HttpError) as error:
            client.get("https://api.example.com/missing")
        assert error.value.status == 404
        assert len(router.requests) == 1

    def test_throttles_per_host_and_sends_host_user_agent(self) -> None:
        sleeps: list[float] = []
        ticks = iter([0.0, 1.0, 1.0, 1.0, 1.0])
        router = Router().add("https", "{}")
        client = HttpClient(
            user_agent="default-agent",
            transport=httpx.MockTransport(router),
            sleep=sleeps.append,
            clock=lambda: next(ticks),
            min_intervals={"data.sec.gov": 5.0},
            user_agents={"data.sec.gov": "Firm contact@example.com"},
        )
        client.get("https://data.sec.gov/a")
        client.get("https://data.sec.gov/b")
        client.get("https://other.example.com/c")
        assert sleeps == [4.0]
        agents = [r.headers["User-Agent"] for r in router.requests]
        assert agents == ["Firm contact@example.com", "Firm contact@example.com", "default-agent"]


class TestSettings:
    def test_load_applies_environment_overrides(self, tmp_path: Path) -> None:
        path = tmp_path / "sophron.yaml"
        path.write_text(
            "companies:\n  - {id: prosus, name: Prosus, lei: 635400Z5LQ5F9OLVT688}\n"
            "holdings:\n  - parent: prosus\n"
        )
        settings = Settings.load(
            path,
            env={"SOPHRON_STORAGE_ROOT": "s3://bucket/data", "SOPHRON_SEC_USER_AGENT": "A a@b.c"},
        )
        assert settings.storage.root == "s3://bucket/data"
        assert settings.http.sec_user_agent == "A a@b.c"
        assert settings.company("prosus").news_query is None  # no query, no news

    def test_rejects_unknown_references_and_bad_identifiers(self) -> None:
        with pytest.raises(ValueError, match="not a configured company"):
            Settings.model_validate({"holdings": [{"parent": "nobody"}]})
        with pytest.raises(ValueError, match="not a valid LEI"):
            Settings.model_validate({"companies": [{"id": "x", "name": "X", "lei": "123"}]})
        with pytest.raises(ValueError, match="Extra inputs"):
            Settings.model_validate({"storage": {"rooot": "typo"}})

    def test_missing_config_file_is_an_error(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="not found"):
            Settings.load(tmp_path / "missing.yaml")

    def test_price_tickers_include_investee_overrides(self, settings: Settings) -> None:
        assert settings.price_tickers() == ["PRX.AS", "0700.HK"]
