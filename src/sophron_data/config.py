"""Configuration: storage location, company universe, holdings and per-source options.

The company universe is the entity registry of the data layer: every company has an ``id`` used
in every table and API call, and one identifier per source that should cover it (``tickers`` for
prices, ``lei`` for ESEF filings, ``cik``/``sec_ticker`` for SEC EDGAR, ``news_query`` for GDELT,
``ids`` for anything else). A source collects for exactly the companies that have its identifier,
so adding a company, or a source to a company, is a configuration change.

Settings come from a YAML file (``sophron.yaml`` by default) plus environment variables for
anything deployment-specific or secret:

* ``SOPHRON_CONFIG`` - path of the YAML file.
* ``SOPHRON_STORAGE_ROOT`` - overrides ``storage.root`` (a local path or ``s3://``/``gs://`` URL).
* ``SOPHRON_SEC_USER_AGENT`` - the User-Agent sent to SEC EDGAR; SEC requires contact details.

Cloud credentials are never read from the file: fsspec picks them up from the usual environment
variables (``AWS_ACCESS_KEY_ID``, ``GOOGLE_APPLICATION_CREDENTIALS``, ...).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from sophron_data import __version__

CONFIG_ENV = "SOPHRON_CONFIG"
STORAGE_ROOT_ENV = "SOPHRON_STORAGE_ROOT"
SEC_USER_AGENT_ENV = "SOPHRON_SEC_USER_AGENT"
DEFAULT_CONFIG_FILE = "sophron.yaml"

CompanyId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_]*$")]
Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]


class ConfigError(ValueError):
    """Raised when the configuration is invalid or incomplete for the requested action."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class StorageConfig(_Model):
    root: str = "./data"
    """Local directory or fsspec URL (``s3://bucket/prefix``, ``gs://bucket/prefix``)."""

    options: dict[str, Any] = Field(default_factory=dict)
    """Extra fsspec storage options, e.g. ``{"endpoint_url": "https://<id>.r2.cloudflarestorage.com"}``."""


class HttpConfig(_Model):
    user_agent: str = f"Mozilla/5.0 (compatible; research-data-collector/{__version__})"
    """Sent to every source except SEC. Deliberately generic: it names no organisation."""

    sec_user_agent: str | None = None
    """SEC asks for ``"Company Name contact@company.com"``; set via ``SOPHRON_SEC_USER_AGENT``."""

    timeout_seconds: float = 60.0
    max_retries: int = 4
    backoff_seconds: float = 2.0
    min_interval_seconds: dict[str, float] = Field(
        default_factory=lambda: {
            "www.sec.gov": 0.15,
            "data.sec.gov": 0.15,
            "api.gdeltproject.org": 6.0,
            "web.archive.org": 4.0,
        }
    )
    """Minimum seconds between requests to the same host (SEC allows 10/s, GDELT 1 per 5 s)."""

    default_min_interval_seconds: float = 0.5


class Company(_Model):
    """A company the data layer collects for (an entity). Its ``id`` names it in every table."""

    model_config = ConfigDict(extra="forbid", frozen=True, coerce_numbers_to_str=True)

    id: CompanyId
    name: str
    cik: int | None = None
    """SEC Central Index Key, for companies that file with the SEC."""

    sec_ticker: str | None = None
    """Resolve the CIK from SEC's ticker list instead of giving ``cik``."""

    lei: str | None = None
    """Legal Entity Identifier, used to find ESEF filings on filings.xbrl.org."""

    tickers: list[str] = Field(default_factory=list)
    """Price-source symbols; the first one is the primary listing."""

    news_query: str | None = None
    """GDELT query, e.g. ``"Prosus"`` or ``("Prosus" OR "Naspers")``; no query, no news."""

    ids: dict[str, str] = Field(default_factory=dict)
    """Other identifiers by scheme (``isin``, ``figi``, ...) for sources that need them."""

    @field_validator("lei")
    @classmethod
    def _check_lei(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"[A-Z0-9]{20}", value):
            raise ValueError(f"not a valid LEI: {value!r}")
        return value

    def __str__(self) -> str:
        return self.id

    @property
    def primary_ticker(self) -> str | None:
        return self.tickers[0] if self.tickers else None

    def identifier(self, scheme: str) -> str | None:
        """The company's identifier in ``scheme``: ``cik``, ``sec_ticker``, ``lei``,
        ``news_query``, ``ticker`` (the primary listing) or a key of ``ids``."""
        if scheme == "ticker":
            return self.primary_ticker
        if scheme in ("cik", "sec_ticker", "lei", "news_query"):
            value = getattr(self, scheme)
            return None if value is None else str(value)
        return self.ids.get(scheme)


class NavPageConfig(_Model):
    url: str
    parser: Literal["prosus"] = "prosus"
    """Page layout parser. Prosus's ``nav_rprt`` layout is the only one implemented so far."""


class Investee(_Model):
    company: CompanyId
    """Company id of the investee (must be listed under ``companies``)."""

    nav_label: str
    """Label of the holding in the parent's NAV report, e.g. ``Tencent``."""

    ticker: str | None = None
    """Price symbol used to value the stake; defaults to the investee's primary ticker."""

    price_currency: Currency | None = None
    """Currency of the share price printed in the parent's NAV report (e.g. ``HKD``)."""


class Holding(_Model):
    """A holding company whose NAV and stakes in listed investees are tracked."""

    parent: CompanyId
    reporting_currency: Currency = "USD"
    nav_per_share_currency: Currency = "EUR"
    nav_page: NavPageConfig | None = None
    quarterly_nav_url: str | None = None
    """Workbook with the quarterly NAV history. Discovered from the NAV page when not set."""

    investees: list[Investee] = Field(default_factory=list)

    def __str__(self) -> str:
        return self.parent


class EdgarConfig(_Model):
    include_older_filings: bool = False
    """Also fetch the paginated submissions files that hold filings older than the recent ~1000."""

    taxonomies: list[str] | None = None
    """Limit companyfacts to these taxonomies (None = all)."""


class EsefConfig(_Model):
    base_url: str = "https://filings.xbrl.org"
    include_text_facts: bool = True
    """Keep non-numeric facts (text blocks hold notes such as stake percentages)."""


class PricesConfig(_Model):
    start: date = date(2015, 1, 1)
    overlap_days: int = 7
    """Re-fetch this many days before the last stored date to catch late corrections."""

    fx_pairs: list[str] = Field(default_factory=lambda: ["HKD/USD", "EUR/USD", "ZAR/USD"])
    """Pairs as ``BASE/QUOTE``: the rate is QUOTE per one BASE."""

    @field_validator("fx_pairs")
    @classmethod
    def _check_pairs(cls, pairs: list[str]) -> list[str]:
        for pair in pairs:
            if not re.fullmatch(r"[A-Z]{3}/[A-Z]{3}", pair):
                raise ValueError(f"FX pair must look like 'HKD/USD', got {pair!r}")
        return pairs


class NewsConfig(_Model):
    enabled: bool = True
    lookback_days: int = Field(default=3, ge=1, le=90)
    """Window fetched when a company has no articles yet (the DOC API keeps ~3 months)."""

    overlap_hours: int = 6
    max_records: int = Field(default=250, ge=1, le=250)
    tone_window_days: int = Field(default=10, ge=1, le=90)


class DamodaranConfig(_Model):
    files: dict[str, str] = Field(
        default_factory=lambda: {
            "US": "https://pages.stern.nyu.edu/~adamodar/pc/datasets/wacc.xls",
            "Europe": "https://pages.stern.nyu.edu/~adamodar/pc/datasets/waccEurope.xls",
            "Global": "https://pages.stern.nyu.edu/~adamodar/pc/datasets/waccGlobal.xls",
            "Emerging": "https://pages.stern.nyu.edu/~adamodar/pc/datasets/waccemerg.xls",
            "China": "https://pages.stern.nyu.edu/~adamodar/pc/datasets/waccChina.xls",
        }
    )
    """Region -> URL of a Damodaran cost-of-capital workbook."""


class ManualConfig(_Model):
    directory: str = "backfill"
    """Folder with the hand-entered CSV files (relative to the working directory)."""


class ChecksConfig(_Model):
    stale_price_business_days: int = 4
    max_gap_business_days: int = 5
    price_jump_threshold: float = 0.25
    stake_reconciliation_tolerance: float = 0.05
    nav_snapshot_max_age_days: int = 4


class Settings(_Model):
    storage: StorageConfig = Field(default_factory=StorageConfig)
    http: HttpConfig = Field(default_factory=HttpConfig)
    companies: list[Company] = Field(default_factory=list)
    holdings: list[Holding] = Field(default_factory=list)
    edgar: EdgarConfig = Field(default_factory=EdgarConfig)
    esef: EsefConfig = Field(default_factory=EsefConfig)
    prices: PricesConfig = Field(default_factory=PricesConfig)
    news: NewsConfig = Field(default_factory=NewsConfig)
    damodaran: DamodaranConfig = Field(default_factory=DamodaranConfig)
    manual: ManualConfig = Field(default_factory=ManualConfig)
    checks: ChecksConfig = Field(default_factory=ChecksConfig)

    @model_validator(mode="after")
    def _check_references(self) -> Settings:
        ids = [c.id for c in self.companies]
        duplicates = {i for i in ids if ids.count(i) > 1}
        if duplicates:
            raise ValueError(f"duplicate company ids: {sorted(duplicates)}")
        known = set(ids)
        for holding in self.holdings:
            if holding.parent not in known:
                raise ValueError(f"holding parent {holding.parent!r} is not a configured company")
            for investee in holding.investees:
                if investee.company not in known:
                    raise ValueError(
                        f"investee {investee.company!r} of {holding.parent!r} is not a configured "
                        "company"
                    )
        return self

    def company(self, company_id: str) -> Company:
        for company in self.companies:
            if company.id == company_id:
                return company
        raise ConfigError(f"unknown company id {company_id!r}")

    def holding(self, parent_id: str) -> Holding:
        for holding in self.holdings:
            if holding.parent == parent_id:
                return holding
        raise ConfigError(f"no holding configured for parent {parent_id!r}")

    def price_tickers(self) -> list[str]:
        """Every symbol to collect prices for: company listings plus investee overrides."""
        tickers: list[str] = []
        for company in self.companies:
            tickers.extend(company.tickers)
        for holding in self.holdings:
            tickers.extend(i.ticker for i in holding.investees if i.ticker)
        return list(dict.fromkeys(tickers))

    def listings(self, company_id: str) -> list[str]:
        """Price symbols of one company: its ``tickers`` plus investee ticker overrides."""
        tickers = list(self.company(company_id).tickers)
        for holding in self.holdings:
            tickers.extend(
                i.ticker for i in holding.investees if i.company == company_id and i.ticker
            )
        return list(dict.fromkeys(tickers))

    def find_company(self, name: str) -> tuple[Company, str] | None:
        """The company called ``name`` (its id, any case) or listed as ``name`` (a ticker or
        ``sec_ticker``, any case), with how it matched: ``"id"`` or the matching symbol."""
        wanted = name.strip()
        for company in self.companies:
            if company.id == wanted.lower():
                return company, "id"
        upper = wanted.upper()
        for company in self.companies:
            for ticker in self.listings(company.id):
                if ticker.upper() == upper:
                    return company, ticker
            if company.sec_ticker and company.sec_ticker.upper() == upper:
                return company, company.sec_ticker
        return None

    def investee_ticker(self, investee: Investee) -> str | None:
        return investee.ticker or self.company(investee.company).primary_ticker

    @classmethod
    def load(cls, path: str | Path | None = None, env: Mapping[str, str] | None = None) -> Settings:
        """Load settings from YAML (if found) and apply environment overrides."""
        environ = os.environ if env is None else env
        config_path = _resolve_config_path(path, environ)
        data: dict[str, Any] = {}
        if config_path is not None:
            loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
            if loaded is not None and not isinstance(loaded, dict):
                raise ConfigError(f"{config_path}: top level must be a mapping")
            data = loaded or {}
        settings = cls.model_validate(data)
        return settings.with_env_overrides(environ)

    def with_env_overrides(self, environ: Mapping[str, str]) -> Settings:
        updates: dict[str, Any] = {}
        if root := environ.get(STORAGE_ROOT_ENV):
            updates["storage"] = self.storage.model_copy(update={"root": root})
        if sec_agent := environ.get(SEC_USER_AGENT_ENV):
            updates["http"] = self.http.model_copy(update={"sec_user_agent": sec_agent})
        return self.model_copy(update=updates) if updates else self


def _resolve_config_path(path: str | Path | None, environ: Mapping[str, str]) -> Path | None:
    if path is not None:
        resolved = Path(path)
        if not resolved.is_file():
            raise ConfigError(f"config file not found: {resolved}")
        return resolved
    if env_path := environ.get(CONFIG_ENV):
        resolved = Path(env_path)
        if not resolved.is_file():
            raise ConfigError(f"{CONFIG_ENV} points to a missing file: {resolved}")
        return resolved
    default = Path(DEFAULT_CONFIG_FILE)
    return default if default.is_file() else None
