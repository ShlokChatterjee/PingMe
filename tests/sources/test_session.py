from __future__ import annotations

import pytest

from pingme.sources.session import (
    MoodleSessionManager,
    SourceTracker,
    is_dashboard_url,
    is_login_url,
)
from pingme.storage.database import Database

BASE = "https://moodle.example.edu"


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "t.db")
    database.initialise()
    return database


class FakeBrowser:
    """Stands in for MoodleBrowser: returns a scripted final URL per dashboard load."""

    def __init__(self, *urls):
        self.urls = list(urls)

    def open_dashboard(self):
        return self.urls.pop(0)


@pytest.fixture
def notices():
    return []


@pytest.fixture
def manager(db, clock, notices):
    return MoodleSessionManager(db, clock, notify=notices.append)


def test_login_redirect_sets_expired_and_notifies_once(manager, notices, clock):
    manager.record_success()
    browser = FakeBrowser(
        "https://login.microsoftonline.com/common/oauth2/authorize?client_id=x",
        f"{BASE}/login/index.php",
    )
    assert manager.check_url(browser.open_dashboard()) is False
    status = manager.status()
    assert status.state == "expired"
    assert status.expired_at == "2026-12-14T16:00:00+00:00"
    assert len(notices) == 1

    clock.advance(hours=3)
    assert manager.check_url(browser.open_dashboard()) is False
    assert len(notices) == 1
    assert manager.status().expired_at == "2026-12-14T16:00:00+00:00"
    assert manager.is_usable() is False


def test_valid_dashboard_url(manager):
    assert manager.check_url(f"{BASE}/my/") is True
    assert manager.status().known is False  # nothing recorded until the scrape finishes


def test_notification_failure_retries_next_time(db, clock):
    calls = []

    def flaky(status):
        calls.append(status)
        if len(calls) == 1:
            raise RuntimeError("smtp down")

    manager = MoodleSessionManager(db, clock, notify=flaky)
    assert manager.record_expired() is False
    assert manager.status().notified_at is None
    assert manager.record_expired() is True
    assert manager.record_expired() is False
    assert len(calls) == 2


def test_successful_relogin_restores_valid(manager, notices):
    manager.record_expired()
    assert manager.relogin(lambda: True) is True
    status = manager.status()
    assert status.state == "valid"
    assert status.expired_at is None and status.notified_at is None
    assert manager.is_usable()

    manager.record_expired()  # a later expiry notifies again
    assert len(notices) == 2


def test_relogin_timeout_leaves_expired(manager):
    manager.record_expired()
    assert manager.relogin(lambda: False) is False
    status = manager.status()
    assert status.state == "expired"
    assert status.last_error == "re-login did not finish"


def test_three_network_errors_set_failing_then_success_recovers(db, clock):
    tracker = SourceTracker(db, clock, "gmail")
    tracker.record_success()
    tracker.record_failure("timeout")
    tracker.record_failure("timeout")
    assert tracker.status().state == "valid"
    tracker.record_failure("timeout")
    status = tracker.status()
    assert status.state == "failing" and status.consecutive_failures == 3
    clock.advance(hours=1)
    tracker.record_success(cursor="777:9")
    status = tracker.status()
    assert status.state == "valid"
    assert status.consecutive_failures == 0
    assert status.cursor == "777:9"
    assert status.last_success_at == "2026-12-14T17:00:00+00:00"


def test_failing_then_login_page_becomes_expired(manager):
    for _ in range(3):
        manager.record_failure("timeout")
    assert manager.status().state == "failing"
    manager.check_url("https://login.microsoftonline.com/x")
    assert manager.status().state == "expired"


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://login.microsoftonline.com/abc/saml2", True),
        (f"{BASE}/login/index.php", True),
        (f"{BASE}/auth/saml2/login.php", True),
        (f"{BASE}/my/", False),
        (f"{BASE}/course/view.php?id=4", False),
    ],
)
def test_is_login_url(url, expected):
    assert is_login_url(url) is expected


def test_is_dashboard_url():
    assert is_dashboard_url(f"{BASE}/my/", BASE)
    assert is_dashboard_url(f"{BASE}/my", BASE)
    assert not is_dashboard_url(f"{BASE}/login/index.php", BASE)
    assert not is_dashboard_url("https://evil.example.com/my/", BASE)


def test_looks_logged_in_accepts_any_moodle_page_with_logout_link():
    from pingme.sources.session import describe_url, looks_logged_in

    base = "https://moodle31.upei.ca"
    assert looks_logged_in("https://moodle31.upei.ca/my/courses.php", base, True)
    assert looks_logged_in("https://moodle31.upei.ca/my/", base, False)
    assert not looks_logged_in("https://moodle31.upei.ca/my/courses.php", base, False)
    assert not looks_logged_in("https://moodle31.upei.ca/login/index.php", base, True)
    assert not looks_logged_in("https://login.microsoftonline.com/x", base, True)
    assert not looks_logged_in("https://other.upei.ca/my/", base, True)
    assert describe_url("https://login.microsoftonline.com/a/b?code=SECRET") == (
        "https://login.microsoftonline.com/a/b"
    )
