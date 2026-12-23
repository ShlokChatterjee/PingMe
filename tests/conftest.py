from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import keyring
import pytest

from pingme import paths
from pingme.clock import FixedClock
from pingme.config import Settings
from tests.fakes import FakeKeyring, RecordingNotifications

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def isolated_user_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """No test touches the real keychain or the real per-user data folder."""
    user_data = tmp_path / "user-data"
    monkeypatch.setattr(paths, "default_data_dir", lambda: user_data)
    monkeypatch.delenv(paths.DEV_ENV, raising=False)
    previous = keyring.get_keyring()
    keyring.set_keyring(FakeKeyring())
    # Never register a real login item or show a real notification from a test.
    from pingme.desktop import app as desktop_app
    from pingme.desktop import autostart

    monkeypatch.setattr(autostart, "default_backend", lambda: None)
    # Never ask GitHub for the latest Release from a test.
    from pingme import updates

    def no_network() -> dict:
        raise OSError("no network in tests")

    monkeypatch.setattr(updates, "fetch_latest", no_network)
    monkeypatch.setattr(
        desktop_app, "make_notifications", lambda *args, **kwargs: RecordingNotifications()
    )
    yield user_data
    keyring.set_keyring(previous)


@pytest.fixture
def fake_keyring() -> FakeKeyring:
    backend = keyring.get_keyring()
    assert isinstance(backend, FakeKeyring)
    return backend


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        moodle_ics_url="https://moodle.example.edu/calendar/export_execute.php?userid=7&authtoken=SECRETTOKEN123",
        gmail_address="pingme.bot@gmail.com",
        gmail_app_password="abcd efgh ijkl mnop",
        llm_api_key="sk-ant-test-KEY-0123456789",
        briefing_recipient="student@example.com",
        moodle_base_url="https://moodle.example.edu",
        db_path=tmp_path / "pingme.db",
        browser_state_path=tmp_path / "browser_state" / "moodle.json",
        outlines_dir=tmp_path / "outlines",
        log_file=None,
        brief_retry_delay_seconds=0,
    )


@pytest.fixture
def clock() -> FixedClock:
    # Monday Dec 14 2026, 12:00 Halifax (AST, UTC-4)
    return FixedClock("2026-12-14T16:00:00+00:00")
