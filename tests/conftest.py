from __future__ import annotations

from pathlib import Path

import pytest

from pingme.clock import FixedClock
from pingme.config import Settings

FIXTURES = Path(__file__).parent / "fixtures"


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
