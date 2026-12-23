"""Settings for PingMe.

Sources, lowest priority first:

1. Built-in defaults, with every path inside the data folder (see `pingme.paths`).
2. `settings.json` in the data folder: non-secret settings and the two email addresses.
3. The OS keychain: the calendar URL, the Gmail app password, and the Claude key.
4. `config.yaml` and `.env`: read in dev mode (`PINGME_DEV=1`) or when passed explicitly.
5. The process environment (the five variables in SECRET_VARS).

Secrets are never put in error messages: a missing variable is reported by name only.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import dotenv_values

from pingme.keychain import KEYCHAIN_VARS, get_secret
from pingme.paths import SETTINGS_FILE, default_paths, dev_mode, resolve_data_dir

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
    start_at_login: bool = True  # desktop app; managed for the normal data folder only
    check_updates: bool = True  # ask GitHub once a day whether a newer Release is out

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
    data_dir: Path = field(default_factory=lambda: Path("data"))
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
    ("app", "start_at_login"): "start_at_login",
    ("app", "check_updates"): "check_updates",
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

# settings.json key path -> variable. These two are addresses, not credentials.
EMAIL_FIELDS: dict[tuple[str, ...], str] = {
    ("email", "gmail_address"): "GMAIL_ADDRESS",
    ("email", "briefing_recipient"): "BRIEFING_RECIPIENT",
}

SETTINGS_VERSION = 1


class _Auto:
    """Default for load_settings file arguments: read the file only in dev mode."""

    def __repr__(self) -> str:
        return "AUTO"


AUTO: Any = _Auto()


def _dig(data: Mapping[str, Any], path: tuple[str, ...]) -> Any:
    node: Any = data
    for key in path:
        if not isinstance(node, Mapping) or key not in node:
            return _MISSING
        node = node[key]
    return node


_MISSING = object()


def _coerce(name: str, value: Any, default: Any, label: str = "config.yaml") -> Any:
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
        raise ConfigError(f"{label}: '{name}' has an invalid value") from exc


def read_settings_json(path: Path) -> dict[str, Any]:
    """The contents of settings.json, or {} when it does not exist yet."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path} is not valid JSON") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must hold a JSON object")
    return data


def write_settings_json(path: Path, data: Mapping[str, Any]) -> None:
    """Replace settings.json in one step, so a crash never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": SETTINGS_VERSION, **{k: v for k, v in data.items() if k != "version"}}
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def update_settings_json(path: Path, updates: Mapping[tuple[str, ...], Any]) -> None:
    """Set (or, with None, remove) values at nested key paths in settings.json."""
    data = read_settings_json(path)
    for keys, value in updates.items():
        node = data
        for key in keys[:-1]:
            child = node.get(key)
            if not isinstance(child, dict):
                child = node[key] = {}
            node = child
        if value is None:
            node.pop(keys[-1], None)
        else:
            node[keys[-1]] = value
    write_settings_json(path, data)


def _apply(
    values: dict[str, Any],
    data: Mapping[str, Any],
    label: str,
    base: Path | None = None,
) -> None:
    """Copy known settings from a parsed file into `values`.

    Relative paths are resolved against `base` when given (settings.json lives in the
    data folder); config.yaml paths stay relative to the working directory.
    """
    defaults = Settings()
    for path, name in _YAML_FIELDS.items():
        raw = _dig(data, path)
        if raw is _MISSING:
            continue
        value = _coerce(name, raw, getattr(defaults, name), label)
        if isinstance(value, Path) and base is not None and not value.is_absolute():
            value = base / value
        values[name] = value


def _read_yaml(config_file: str | Path) -> Mapping[str, Any]:
    try:
        data = yaml.safe_load(Path(config_file).read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError("config.yaml is not valid YAML") from exc
    if not isinstance(data, Mapping):
        raise ConfigError("config.yaml must be a mapping of settings")
    return data


def load_settings(
    env_file: str | Path | None = AUTO,
    config_file: str | Path | None = AUTO,
    required: Iterable[str] = SECRET_VARS,
    environ: Mapping[str, str] | None = None,
    data_dir: str | Path | None = None,
) -> Settings:
    """Build Settings from the data folder, the keychain, and (in dev mode) the repo files.

    `env_file` and `config_file` default to `.env` and `config.yaml` in dev mode and to
    nothing otherwise; pass a path to read one anyway, or None to skip it. `required`
    names the secrets the calling command needs; each one missing is reported by name.
    """
    source = os.environ if environ is None else environ
    dev = dev_mode(source)
    if env_file is AUTO:
        env_file = ".env" if dev else None
    if config_file is AUTO:
        config_file = "config.yaml" if dev else None
    root = resolve_data_dir(data_dir, source)

    values: dict[str, Any] = {"data_dir": root, **default_paths(root)}
    stored = read_settings_json(root / SETTINGS_FILE)
    _apply(values, stored, SETTINGS_FILE, base=root)
    if config_file and Path(config_file).is_file():
        _apply(values, _read_yaml(config_file), "config.yaml")

    env: dict[str, str] = {}
    for path, name in EMAIL_FIELDS.items():
        raw = _dig(stored, path)
        if isinstance(raw, str) and raw.strip():
            env[name] = raw
    if env_file and Path(env_file).is_file():
        env.update({k: v for k, v in dotenv_values(env_file).items() if v})
    env.update({k: v for k, v in source.items() if k in SECRET_VARS and v})
    for name in KEYCHAIN_VARS:
        if not env.get(name, "").strip():
            secret = get_secret(name)
            if secret:
                env[name] = secret

    missing = [name for name in required if not env.get(name, "").strip()]
    if missing:
        hint = "Set each one with `pingme settings set NAME`"
        if dev or env_file:
            hint += ", or add it to .env (see .env.example)"
        raise ConfigError("Missing required setting(s): " + ", ".join(missing) + ". " + hint + ".")

    values.update({name.lower(): env.get(name, "").strip() for name in SECRET_VARS})
    settings = Settings(**values)
    _validate(settings)
    return settings


def check_value(name: str, value: str) -> None:
    """Reject an obviously wrong value for one of the SECRET_VARS before storing it."""
    if name in {"GMAIL_ADDRESS", "BRIEFING_RECIPIENT"} and "@" not in value:
        raise ConfigError(f"{name} must be an email address")
    if name == "MOODLE_ICS_URL" and not value.startswith("https://"):
        raise ConfigError("MOODLE_ICS_URL must start with https://")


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
