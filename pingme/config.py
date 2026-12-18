"""Settings: secrets from `.env`, everything else from an optional `config.yaml`.

Secrets are never put in error messages: a missing variable is reported by name only.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import dotenv_values

SECRET_VARS = (
    "MOODLE_ICS_URL",
    "GMAIL_ADDRESS",
    "GMAIL_APP_PASSWORD",
    "LLM_API_KEY",
    "BRIEFING_RECIPIENT",
)

# Values that grant access to something. GMAIL_ADDRESS and BRIEFING_RECIPIENT are
# configuration rather than credentials, so they are not masked in logs.
MASKED_VARS = ("MOODLE_ICS_URL", "GMAIL_APP_PASSWORD", "LLM_API_KEY")

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

# moodle.browser: "auto" tries Edge, then Chrome, then Playwright's bundled Chromium.
BROWSERS = ("auto", "msedge", "chrome", "chromium")


class ConfigError(Exception):
    """Configuration is missing or invalid. Messages name variables, never values."""


@dataclass(frozen=True)
class Settings:
    # Secrets (from .env or the process environment)
    moodle_ics_url: str = ""
    gmail_address: str = ""
    gmail_app_password: str = ""
    llm_api_key: str = ""
    briefing_recipient: str = ""

    # General
    timezone: str = "America/Halifax"
    moodle_base_url: str = "https://moodle31.upei.ca"
    browser: str = "auto"

    # Ingestion (KTD-9, KTD-11)
    ingest_interval_hours: float = 3
    fresh_before_brief_minutes: int = 60
    pre_brief_budget_seconds: int = 300

    # Briefs (KTD-9)
    daily_time: str = "07:00"
    weekly_day: str = "sun"
    weekly_time: str = "19:00"
    brief_retry_attempts: int = 3
    brief_retry_delay_seconds: int = 300

    # Crunch detection (KTD-9)
    crunch_min_items: int = 3
    crunch_min_weight: float = 0.15
    crunch_window_hours: int = 48
    crunch_horizon_days: int = 10

    # LLM (KTD-12)
    brief_model: str = "claude-haiku-5-5"
    chat_model: str = "claude-haiku-5-5"
    grade_model: str = "claude-sonnet-5-5"
    llm_timeout_seconds: float = 20

    # Paths
    db_path: Path = field(default_factory=lambda: Path("data/pingme.db"))
    browser_state_path: Path = field(default_factory=lambda: Path("data/browser_state/moodle.json"))
    outlines_dir: Path = field(default_factory=lambda: Path("data/outlines"))
    log_file: Path | None = field(default_factory=lambda: Path("data/pingme.log"))

    def secret_values(self) -> list[str]:
        """Values that must never appear in logs or error messages."""
        values = [getattr(self, name.lower()) for name in MASKED_VARS]
        return [v for v in values if v]

    @staticmethod
    def parse_hhmm(value: str) -> tuple[int, int]:
        hour, minute = value.split(":")
        return int(hour), int(minute)


# config.yaml key path -> Settings field
_YAML_FIELDS: dict[tuple[str, ...], str] = {
    ("timezone",): "timezone",
    ("moodle", "base_url"): "moodle_base_url",
    ("moodle", "browser"): "browser",
    ("ingestion", "interval_hours"): "ingest_interval_hours",
    ("ingestion", "fresh_before_brief_minutes"): "fresh_before_brief_minutes",
    ("ingestion", "pre_brief_budget_seconds"): "pre_brief_budget_seconds",
    ("briefs", "daily_time"): "daily_time",
    ("briefs", "weekly_day"): "weekly_day",
    ("briefs", "weekly_time"): "weekly_time",
    ("briefs", "retry_attempts"): "brief_retry_attempts",
    ("briefs", "retry_delay_seconds"): "brief_retry_delay_seconds",
    ("crunch", "min_items"): "crunch_min_items",
    ("crunch", "min_weight"): "crunch_min_weight",
    ("crunch", "window_hours"): "crunch_window_hours",
    ("crunch", "horizon_days"): "crunch_horizon_days",
    ("llm", "brief_model"): "brief_model",
    ("llm", "chat_model"): "chat_model",
    ("llm", "grade_model"): "grade_model",
    ("llm", "timeout_seconds"): "llm_timeout_seconds",
    ("paths", "database"): "db_path",
    ("paths", "browser_state"): "browser_state_path",
    ("paths", "outlines"): "outlines_dir",
    ("paths", "log_file"): "log_file",
}

_PATH_FIELDS = {"db_path", "browser_state_path", "outlines_dir", "log_file"}


def _dig(data: Mapping[str, Any], path: tuple[str, ...]) -> Any:
    node: Any = data
    for key in path:
        if not isinstance(node, Mapping) or key not in node:
            return _MISSING
        node = node[key]
    return node


_MISSING = object()


def _coerce(name: str, value: Any, default: Any) -> Any:
    if name in _PATH_FIELDS:
        return Path(value) if value else None
    try:
        if isinstance(default, bool):
            return bool(value)
        if isinstance(default, int) and not isinstance(default, bool):
            return int(value)
        if isinstance(default, float):
            return float(value)
        return str(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"config.yaml: '{name}' has an invalid value") from exc


def load_settings(
    env_file: str | Path | None = ".env",
    config_file: str | Path | None = "config.yaml",
    required: Iterable[str] = SECRET_VARS,
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Build Settings from `.env`, the environment, and `config.yaml`.

    `required` names the secrets the calling command needs; each one missing is
    reported by variable name.
    """
    env: dict[str, str] = {}
    if env_file and Path(env_file).is_file():
        env.update({k: v for k, v in dotenv_values(env_file).items() if v is not None})
    source = os.environ if environ is None else environ
    env.update({k: v for k, v in source.items() if k in SECRET_VARS and v})

    missing = [name for name in required if not env.get(name, "").strip()]
    if missing:
        raise ConfigError(
            "Missing required setting(s): "
            + ", ".join(missing)
            + ". Add them to .env (see .env.example)."
        )

    values: dict[str, Any] = {name.lower(): env.get(name, "").strip() for name in SECRET_VARS}

    if config_file and Path(config_file).is_file():
        try:
            data = yaml.safe_load(Path(config_file).read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise ConfigError("config.yaml is not valid YAML") from exc
        if not isinstance(data, Mapping):
            raise ConfigError("config.yaml must be a mapping of settings")
        defaults = Settings()
        for path, name in _YAML_FIELDS.items():
            raw = _dig(data, path)
            if raw is not _MISSING:
                values[name] = _coerce(name, raw, getattr(defaults, name))

    settings = Settings(**values)
    _validate(settings)
    return settings


def _validate(settings: Settings) -> None:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        ZoneInfo(settings.timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"Unknown timezone '{settings.timezone}'") from exc
    if settings.browser not in BROWSERS:
        raise ConfigError("moodle.browser must be one of " + ", ".join(BROWSERS))
    if settings.weekly_day not in WEEKDAYS:
        raise ConfigError("briefs.weekly_day must be one of " + ", ".join(WEEKDAYS))
    for name in ("daily_time", "weekly_time"):
        try:
            hour, minute = Settings.parse_hhmm(getattr(settings, name))
        except ValueError as exc:
            raise ConfigError(f"briefs.{name} must look like HH:MM") from exc
        if not (0 <= hour < 24 and 0 <= minute < 60):
            raise ConfigError(f"briefs.{name} must look like HH:MM")
    if settings.ingest_interval_hours <= 0:
        raise ConfigError("ingestion.interval_hours must be positive")
