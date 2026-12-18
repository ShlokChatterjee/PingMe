"""The Settings screen's fields and how a submitted form becomes settings.json changes."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from pingme.config import _YAML_FIELDS, BROWSERS, EMAIL_FIELDS, WEEKDAYS, Settings, check_value
from pingme.keychain import KEYCHAIN_VARS

# Settings field -> settings.json key path
SETTING_KEYS: dict[str, tuple[str, ...]] = {name: keys for keys, name in _YAML_FIELDS.items()}
SETTING_KEYS.update({var.lower(): keys for keys, var in EMAIL_FIELDS.items()})

SECRET_LABELS = {
    "MOODLE_ICS_URL": "Moodle calendar URL",
    "GMAIL_APP_PASSWORD": "Gmail app password",
    "LLM_API_KEY": "Claude API key",
}


@dataclass(frozen=True)
class Field:
    name: str  # Settings attribute
    label: str
    kind: str = "text"  # text, email, url, time, select, int, float
    choices: tuple[str, ...] = ()
    help: str = ""
    step: str = "any"

    @property
    def keys(self) -> tuple[str, ...]:
        return SETTING_KEYS[self.name]


@dataclass
class Section:
    title: str
    fields: list[Field] = field(default_factory=list)
    note: str = ""


SECTIONS = [
    Section(
        "Email",
        [
            Field("gmail_address", "PingMe Gmail address", "email"),
            Field("briefing_recipient", "Send briefs to", "email", help="Your personal inbox."),
        ],
    ),
    Section(
        "Schedule",
        [
            Field("daily_time", "Daily brief", "time"),
            Field("weekly_day", "Weekly brief day", "select", WEEKDAYS),
            Field("weekly_time", "Weekly brief time", "time"),
            Field("timezone", "Time zone", help="For example America/Halifax."),
        ],
    ),
    Section(
        "Moodle",
        [
            Field("moodle_base_url", "Moodle address", "url"),
            Field(
                "browser",
                "Browser",
                "select",
                BROWSERS,
                help="auto tries Edge, then Chrome, then Playwright's Chromium.",
            ),
        ],
    ),
    Section(
        "Checking for updates",
        [
            Field("ingest_interval_hours", "Check every (hours)", "float"),
            Field(
                "fresh_before_brief_minutes", "Refresh before a brief if older than (min)", "int"
            ),
            Field("pre_brief_budget_seconds", "Time limit for that refresh (s)", "int"),
        ],
    ),
    Section(
        "Brief delivery",
        [
            Field("brief_retry_attempts", "Send attempts", "int"),
            Field("brief_retry_delay_seconds", "Wait between attempts (s)", "int"),
        ],
    ),
    Section(
        "Crunch warnings",
        [
            Field("crunch_min_items", "Items due close together", "int"),
            Field("crunch_min_weight", "Or this share of the grade (0 to 1)", "float"),
            Field("crunch_window_hours", "Within (hours)", "int"),
            Field("crunch_horizon_days", "Looking ahead (days)", "int"),
        ],
    ),
    Section(
        "Claude",
        [
            Field("brief_model", "Model for briefs"),
            Field("chat_model", "Model for chat"),
            Field("grade_model", "Model for grade weights"),
            Field("llm_timeout_seconds", "Timeout (s)", "float"),
        ],
    ),
]

ALL_FIELDS = [f for section in SECTIONS for f in section.fields]


def field_value(settings: Settings, f: Field) -> str:
    value = getattr(settings, f.name)
    return "" if value is None else str(value)


def parse_settings_form(
    form: Mapping[str, str], settings: Settings
) -> tuple[dict[tuple[str, ...], Any], dict[str, str]]:
    """Changed fields as settings.json updates, plus per-field errors.

    Only values that differ from the current settings are written, so defaults stay
    defaults. A cleared field is removed and falls back to its default.
    """
    defaults = Settings()
    changes: dict[tuple[str, ...], Any] = {}
    errors: dict[str, str] = {}
    for f in ALL_FIELDS:
        if f.name not in form:
            continue
        raw = str(form[f.name]).strip()
        current = getattr(settings, f.name)
        if raw == "":
            if current not in ("", None) and current != getattr(defaults, f.name):
                changes[f.keys] = None
            continue
        value: Any = raw
        try:
            if f.kind == "int":
                value = int(raw)
            elif f.kind == "float":
                value = float(raw)
            elif f.kind == "email":
                check_value(f.name.upper(), raw)
        except ValueError:
            errors[f.name] = "Enter a number."
            continue
        except Exception as exc:  # ConfigError from check_value
            errors[f.name] = str(exc)
            continue
        if f.kind == "select" and value not in f.choices:
            errors[f.name] = "Choose one of the options."
            continue
        if value != current:
            changes[f.keys] = value
    return changes, errors


def parse_secrets_form(form: Mapping[str, str]) -> tuple[dict[str, str], list[str], dict[str, str]]:
    """(secrets to store, secrets to clear, errors). A blank field leaves a secret as is."""
    to_set: dict[str, str] = {}
    to_clear: list[str] = []
    errors: dict[str, str] = {}
    for name in KEYCHAIN_VARS:
        if form.get(f"clear_{name}"):
            to_clear.append(name)
            continue
        value = str(form.get(f"secret_{name}", "")).strip()
        if not value:
            continue
        try:
            check_value(name, value)
        except Exception as exc:
            errors[name] = str(exc)
            continue
        to_set[name] = value
    return to_set, to_clear, errors
