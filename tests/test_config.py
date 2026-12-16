from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest

from pingme.clock import FixedClock, format_local, local_day_bounds, normalize_iso, to_local
from pingme.config import SECRET_VARS, ConfigError, Settings, load_settings
from pingme.logging_setup import MASK, SecretMaskingFormatter

FULL_ENV = {
    "MOODLE_ICS_URL": "https://m.example/export?authtoken=tok",
    "GMAIL_ADDRESS": "bot@gmail.com",
    "GMAIL_APP_PASSWORD": "pw-1234",
    "LLM_API_KEY": "sk-ant-xyz",
    "BRIEFING_RECIPIENT": "me@example.com",
}


def load(tmp_path, environ, config_text=None, **kwargs):
    config = tmp_path / "config.yaml"
    if config_text is not None:
        config.write_text(config_text, encoding="utf-8")
    return load_settings(
        env_file=tmp_path / "missing.env", config_file=config, environ=environ, **kwargs
    )


def test_missing_app_password_names_variable_not_value(tmp_path):
    env = {k: v for k, v in FULL_ENV.items() if k != "GMAIL_APP_PASSWORD"}
    with pytest.raises(ConfigError) as err:
        load(tmp_path, env)
    message = str(err.value)
    assert "GMAIL_APP_PASSWORD" in message
    for value in env.values():
        assert value not in message


def test_defaults_without_config_yaml(tmp_path):
    settings = load(tmp_path, FULL_ENV)
    assert settings.timezone == "America/Halifax"
    assert settings.ingest_interval_hours == 3
    assert settings.crunch_min_items == 3
    assert settings.crunch_min_weight == 0.15
    assert settings.crunch_window_hours == 48
    assert settings.crunch_horizon_days == 10
    assert settings.brief_retry_attempts == 3
    assert settings.brief_model == "claude-haiku-5-5"
    assert settings.grade_model == "claude-sonnet-5-5"
    assert settings.gmail_app_password == "pw-1234"


def test_config_yaml_overrides_interval(tmp_path):
    settings = load(tmp_path, FULL_ENV, "ingestion:\n  interval_hours: 2\n")
    assert settings.ingest_interval_hours == 2
    assert settings.crunch_min_items == 3


def test_env_file_is_read(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("\n".join(f"{k}={v}" for k, v in FULL_ENV.items()), encoding="utf-8")
    settings = load_settings(env_file=env_file, config_file=None, environ={})
    assert settings.llm_api_key == "sk-ant-xyz"


def test_required_subset(tmp_path):
    settings = load(tmp_path, {}, required=())
    assert settings.gmail_app_password == ""


def test_invalid_config_values_raise(tmp_path):
    with pytest.raises(ConfigError, match="weekly_day"):
        load(tmp_path, FULL_ENV, "briefs:\n  weekly_day: funday\n")
    with pytest.raises(ConfigError, match="timezone"):
        load(tmp_path, FULL_ENV, "timezone: Mars/Olympus\n")


def test_log_record_masks_api_key():
    settings = Settings(**{k.lower(): v for k, v in FULL_ENV.items()})
    formatter = SecretMaskingFormatter(settings.secret_values(), "%(message)s")
    record = logging.LogRecord(
        "t", logging.ERROR, __file__, 1, "calling with key %s", ("sk-ant-xyz",), None
    )
    rendered = formatter.format(record)
    assert "sk-ant-xyz" not in rendered
    assert MASK in rendered


def test_secret_values_cover_credentials():
    settings = Settings(**{k.lower(): v for k, v in FULL_ENV.items()})
    assert set(settings.secret_values()) == {
        "https://m.example/export?authtoken=tok",
        "pw-1234",
        "sk-ant-xyz",
    }
    assert len(SECRET_VARS) == 5


def test_fixed_clock_dst_switch():
    # 2026-03-08: Halifax springs forward at 02:00 local (06:00 UTC).
    before = FixedClock("2026-03-08T05:30:00Z")
    assert to_local(before.now()).strftime("%H:%M %Z") == "01:30 AST"
    after = FixedClock("2026-03-08T06:30:00Z")
    assert to_local(after.now()).strftime("%H:%M %Z") == "03:30 ADT"


def test_dst_day_is_23_hours():
    start, end = local_day_bounds(datetime(2026, 3, 8).date())
    assert (end - start).total_seconds() == 23 * 3600


def test_normalize_iso_equates_offsets():
    assert normalize_iso("2026-12-18T23:59:00-04:00") == normalize_iso("2026-12-19T03:59:00Z")


def test_format_local():
    dt = datetime(2026, 12, 17, 3, 59, tzinfo=UTC)
    assert format_local(dt) == "Wed Dec 16, 11:59 PM"
