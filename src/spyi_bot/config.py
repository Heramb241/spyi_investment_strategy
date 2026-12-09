"""Strategy configuration: load config/settings.toml, validate, hash.

Money and percentages are Decimal (TOML floats are parsed as Decimal, never binary float).
Unknown keys and contradictory values are rejected, so a typo can't silently change behaviour.
"""

from __future__ import annotations

import hashlib
import tomllib
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

DEFAULT_CONFIG_PATH = Path("config/settings.toml")

PositiveMoney = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2)]
Percent = Annotated[Decimal, Field(gt=0, lt=100)]


class ConfigError(Exception):
    """Configuration is missing, malformed, or contradictory. The bot must not start."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ModeConfig(_Strict):
    dry_run: bool
    live_trading: bool

    @model_validator(mode="after")
    def _v1_is_dry_run_only(self) -> "ModeConfig":
        # Hard rule (CLAUDE.md #1, D23): v1 contains no order code, so live mode can't be configured.
        if not self.dry_run or self.live_trading:
            raise ValueError("v1 is dry-run only: require dry_run = true and live_trading = false")
        return self


class StorageConfig(_Strict):
    database_path: Path
    backup_dir: Path
    log_dir: Path


class TelegramConfig(_Strict):
    daily_summary_time: Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]
    resume_confirmation_minutes: Annotated[int, Field(ge=1, le=60)]


class SessionConfig(_Strict):
    exit_after_close_minutes: Annotated[int, Field(ge=0, le=240)]


class InstrumentConfig(_Strict):
    ticker: Annotated[str, Field(min_length=1)]
    isin: Annotated[str, Field(pattern=r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")]
    currency: Literal["EUR"]


class PricesConfig(_Strict):
    poll_interval_seconds: Annotated[int, Field(ge=30, le=3600)]
    confirmation_polls: Annotated[int, Field(ge=1, le=10)]
    confirmation_min_gap_seconds: Annotated[int, Field(ge=0)]
    max_jump_pct: Percent
    stale_after_minutes: Annotated[int, Field(ge=1)]
    initial_market_high: Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=4)] | None = None
    display_timezone: str

    @field_validator("display_timezone")
    @classmethod
    def _known_timezone(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ValueError(f"unknown timezone {v!r}") from e
        return v

    @model_validator(mode="after")
    def _stale_window_exceeds_poll(self) -> "PricesConfig":
        if self.stale_after_minutes * 60 <= self.poll_interval_seconds:
            raise ValueError("stale_after_minutes must be longer than one poll interval")
        if self.confirmation_min_gap_seconds > self.poll_interval_seconds:
            raise ValueError("confirmation_min_gap_seconds can't exceed poll_interval_seconds")
        return self


class BudgetConfig(_Strict):
    monthly_allocation: PositiveMoney
    regular_monthly: PositiveMoney
    reserve_monthly: PositiveMoney
    regular_cap: PositiveMoney
    reserve_cap: PositiveMoney

    @model_validator(mode="after")
    def _consistent(self) -> "BudgetConfig":
        if self.regular_monthly + self.reserve_monthly != self.monthly_allocation:
            raise ValueError("regular_monthly + reserve_monthly must equal monthly_allocation")
        if self.regular_cap < self.regular_monthly:
            raise ValueError("regular_cap must be >= regular_monthly")
        if self.reserve_cap < self.reserve_monthly:
            raise ValueError("reserve_cap must be >= reserve_monthly")
        return self


class LimitsConfig(_Strict):
    max_order: PositiveMoney
    max_daily: PositiveMoney
    min_spacing_hours: Annotated[int, Field(ge=0, le=168)]


class SmallDipTranche(_Strict):
    drawdown_pct: Percent
    amount: PositiveMoney


class SmallDipsConfig(_Strict):
    max_spend_per_cycle: PositiveMoney
    tranches: Annotated[list[SmallDipTranche], Field(min_length=1)]

    @model_validator(mode="after")
    def _ordered_and_capped(self) -> "SmallDipsConfig":
        _require_strictly_ascending([t.drawdown_pct for t in self.tranches], "small_dips")
        if sum(t.amount for t in self.tranches) > self.max_spend_per_cycle:
            raise ValueError("sum of small_dips tranche amounts exceeds max_spend_per_cycle")
        return self


class FallbackConfig(_Strict):
    enabled: bool
    days_without_buy: Annotated[int, Field(ge=1, le=60)]
    amount: PositiveMoney


class SteepDipTranche(_Strict):
    drawdown_pct: Percent
    reserve_fraction: Annotated[Decimal, Field(gt=0, le=1)]


class SteepDipsConfig(_Strict):
    max_order: PositiveMoney
    tranches: Annotated[list[SteepDipTranche], Field(min_length=1)]

    @model_validator(mode="after")
    def _ordered(self) -> "SteepDipsConfig":
        _require_strictly_ascending([t.drawdown_pct for t in self.tranches], "steep_dips")
        return self


class Settings(_Strict):
    mode: ModeConfig
    storage: StorageConfig
    telegram: TelegramConfig
    session: SessionConfig
    instrument: InstrumentConfig
    prices: PricesConfig
    budget: BudgetConfig
    limits: LimitsConfig
    small_dips: SmallDipsConfig
    fallback: FallbackConfig
    steep_dips: SteepDipsConfig

    @model_validator(mode="after")
    def _cross_section(self) -> "Settings":
        for t in self.small_dips.tranches:
            if t.amount > self.limits.max_order:
                raise ValueError(f"small_dips tranche {t.drawdown_pct}% amount exceeds limits.max_order")
        if self.fallback.amount > self.limits.max_order:
            raise ValueError("fallback.amount exceeds limits.max_order")
        if self.fallback.amount > self.limits.max_daily:
            raise ValueError("fallback.amount exceeds limits.max_daily")
        if self.limits.max_order > self.budget.regular_monthly:
            raise ValueError("limits.max_order exceeds budget.regular_monthly")
        if self.steep_dips.max_order > self.budget.reserve_cap:
            raise ValueError("steep_dips.max_order exceeds budget.reserve_cap")
        deepest_small = self.small_dips.tranches[-1].drawdown_pct
        if self.steep_dips.tranches[0].drawdown_pct <= deepest_small:
            raise ValueError("first steep_dips threshold must be deeper than the last small_dips threshold")
        return self

    @property
    def config_hash(self) -> str:
        """Stable fingerprint recorded with every decision (spec §10)."""
        return hashlib.sha256(self.model_dump_json().encode("utf-8")).hexdigest()[:16]


def _require_strictly_ascending(values: list[Decimal], section: str) -> None:
    if any(b <= a for a, b in zip(values, values[1:])):
        raise ValueError(f"{section} tranches must have strictly ascending drawdown_pct")


def parse_settings(text: str) -> Settings:
    """Parse and validate TOML text. Raises ConfigError with a readable message."""
    try:
        raw = tomllib.loads(text, parse_float=Decimal)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"invalid TOML: {e}") from e
    try:
        return Settings.model_validate(raw)
    except ValidationError as e:
        raise ConfigError(_format_errors(e)) from e


def load_settings(path: Path = DEFAULT_CONFIG_PATH) -> Settings:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise ConfigError(f"cannot read config file {path}: {e}") from e
    return parse_settings(text)


def _format_errors(e: ValidationError) -> str:
    lines = ["invalid configuration:"]
    for err in e.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "(root)"
        lines.append(f"  - {loc}: {err['msg']}")
    return "\n".join(lines)
