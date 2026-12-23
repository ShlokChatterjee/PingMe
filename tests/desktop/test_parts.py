"""Desktop pieces that need no window: notices, tray state, start at login, one instance."""

from __future__ import annotations

import plistlib
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pingme.clock import iso
from pingme.desktop.autostart import (
    MacLaunchAgent,
    StartAtLogin,
    WindowsRunKey,
    _split_windows,
    launch_command,
)
from pingme.desktop.icons import COLORS, draw_icon, tray_state
from pingme.desktop.instance import ACTIVATE_HEADER, SingleInstance, show_running
from pingme.desktop.notify import (
    DesktopIngestNotices,
    TrayNotifications,
    brief_notice,
    new_teachers_notice,
    session_expired_notice,
)
from pingme.service import StatusSummary
from pingme.storage.models import Briefing, BriefingItem, SourceStatus, Teacher
from tests.fakes import FakePystray, RecordingNotifications

NOW = datetime(2026, 12, 14, 16, 0, tzinfo=UTC)
TZ = "America/Halifax"


# -- notices ------------------------------------------------------------------------------


def brief(kind="daily", due=2, changes=1, emails=1):
    return Briefing(
        type=kind,
        generated_at=iso(NOW),
        changes_since=iso(NOW),
        upcoming=[BriefingItem(f"Lab {i}") for i in range(1, due + 1)],
        changes=[BriefingItem("moved")] * changes,
        email_highlights=[BriefingItem("mail", kind="email")] * emails,
    )


@pytest.mark.parametrize(
    ("email", "ending"),
    [
        ("sent", "Also sent to your inbox."),
        ("failed", "Emailing it failed; click to read it in PingMe."),
        ("off", "Click to read it in PingMe."),
    ],
)
def test_brief_notice_says_what_is_due_and_how_it_was_sent(email, ending):
    notice = brief_notice(brief(), email)
    assert notice.title == "Your daily brief is ready"
    assert notice.body == (
        f"2 items due today or tomorrow, 1 change, 1 new email. First: Lab 1. {ending}"
    )
    assert notice.action == "today"


def test_weekly_and_empty_brief_notices():
    weekly = brief_notice(brief("weekly", due=1, changes=0, emails=3), "off")
    assert weekly.title == "Your weekly brief is ready"
    assert weekly.body.startswith("1 item due this week. First: Lab 1.")  # no email count
    assert weekly.action == "week"
    empty = brief_notice(brief(due=0, changes=0, emails=0), "sent")
    assert empty.body == "Nothing due today or tomorrow. Also sent to your inbox."


def test_session_and_teacher_notices_have_click_actions():
    assert session_expired_notice().action == "signin"
    one = new_teachers_notice([Teacher("CS 2910", "Grace Hopper", "g@upei.ca")])
    assert one.title == "New teacher found" and one.action == "senders"
    assert "Grace Hopper (CS 2910)" in one.body
    many = new_teachers_notice([Teacher("C", f"T{i}") for i in range(5)])
    assert many.title == "New teachers found" and "and 2 more" in many.body
    assert "@" not in one.body  # addresses stay in the app


def test_ingest_notices_go_to_the_desktop():
    shown = RecordingNotifications()
    notices = DesktopIngestNotices(shown)
    notices.session_expired(SourceStatus("moodle", state="expired"))
    notices.new_teachers([Teacher("CS 2910", "Grace Hopper")])
    assert [n.action for n in shown.shown] == ["signin", "senders"]


def test_tray_balloon_fallback():
    icon = FakePystray.Icon("PingMe", None, "PingMe", None)
    TrayNotifications(icon).notify(session_expired_notice())
    assert icon.notified == [("Sign in to Moodle again", session_expired_notice().body)]


# -- tray colour -----------------------------------------------------------------------------


def summary(**overrides):
    values = {
        "sources": [
            SourceStatus("moodle", last_success_at=iso(NOW)),
            SourceStatus("moodle_ics", last_success_at=iso(NOW)),
            SourceStatus("gmail", last_success_at=iso(NOW)),
        ],
        "last_ingestion_at": iso(NOW - timedelta(hours=1)),
        "next_runs": {"daily_brief": datetime(2026, 12, 15, 11, 0, tzinfo=UTC)},
        "last_delivered": {},
        "pending_new_teachers": [],
        "scheduler_running": True,
        "llm_configured": True,
        "email_configured": True,
        "moodle_session_saved": True,
    }
    values.update(overrides)
    return StatusSummary(**values)


def state(**overrides):
    return tray_state(summary(**overrides), NOW, 3, TZ)


def test_green_when_everything_is_fresh():
    s = state()
    assert s.level == "ok"
    assert s.tooltip == "PingMe: up to date, next brief Tue 7:00 AM"


def test_red_when_moodle_needs_a_sign_in():
    expired = [SourceStatus("moodle", state="expired")]
    assert state(sources=expired).level == "signin"
    assert state(sources=expired).tooltip == "PingMe: sign in to Moodle"
    never = state(moodle_session_saved=False)
    assert never.level == "signin" and never.tooltip.endswith("sign in to Moodle to start")


def test_amber_when_data_is_stale_or_a_configured_source_fails():
    old = state(last_ingestion_at=iso(NOW - timedelta(hours=7)))
    assert (old.level, old.tooltip) == ("stale", "PingMe: data is out of date")
    assert state(last_ingestion_at=None).tooltip == "PingMe: no check yet"
    failing = [
        SourceStatus("moodle"),
        SourceStatus("gmail", state="failing", consecutive_failures=3),
    ]
    s = state(sources=failing)
    assert (s.level, s.tooltip) == ("stale", "PingMe: can't reach Gmail")


def test_unconfigured_sources_do_not_turn_the_icon_amber():
    # Gmail is not set up: its failures are expected, not a problem to flag.
    failing = [SourceStatus("moodle"), SourceStatus("gmail", state="failing")]
    assert state(sources=failing, configured_sources=("moodle", "moodle_ics")).level == "ok"


def test_paused_shows_in_the_tooltip():
    assert state(paused=True).tooltip.startswith("PingMe (paused): up to date")


def test_icons_are_drawn_in_each_colour():
    for level, rgb in COLORS.items():
        image = draw_icon(level, 64)
        assert image.size == (64, 64)
        assert image.getpixel((8, 32))[:3] == rgb  # the badge edge, left of the "P"
        assert image.getpixel((0, 0))[3] == 0  # transparent corner


# -- start at login ------------------------------------------------------------------------------


class FakeRegistry:
    """The few winreg calls WindowsRunKey makes, on a dict."""

    HKEY_CURRENT_USER = "HKCU"
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self):
        self.values: dict[tuple[str, str], str] = {}

    class _Key:
        def __init__(self, path):
            self.path = path

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def OpenKey(self, root, path, reserved=0, access=0):  # noqa: N802 - winreg's names
        return self._Key(path)

    def CreateKeyEx(self, root, path, reserved=0, access=0):  # noqa: N802
        return self._Key(path)

    def QueryValueEx(self, key, name):  # noqa: N802
        try:
            return self.values[(key.path, name)], self.REG_SZ
        except KeyError:
            raise FileNotFoundError(name) from None

    def SetValueEx(self, key, name, reserved, kind, value):  # noqa: N802
        self.values[(key.path, name)] = value

    def DeleteValue(self, key, name):  # noqa: N802
        try:
            del self.values[(key.path, name)]
        except KeyError:
            raise FileNotFoundError(name) from None


COMMAND = [
    r"C:\Program Files\Python\pythonw.exe",
    r"C:\Users\Sam\pingme\__main__.py",
    "app",
    "--hidden",
]


def test_run_key_round_trip():
    reg = FakeRegistry()
    key = WindowsRunKey(registry=reg)
    assert key.current() is None
    key.enable(COMMAND)
    stored = reg.values[(r"Software\Microsoft\Windows\CurrentVersion\Run", "PingMe")]
    assert stored.startswith('"C:\\Program Files\\Python\\pythonw.exe" ')
    assert key.current() == COMMAND
    key.disable()
    key.disable()  # already gone: fine
    assert key.current() is None


@pytest.mark.skipif(sys.platform != "win32", reason="real registry")
def test_run_key_on_the_real_registry_in_a_scratch_key():
    import uuid
    import winreg

    path = rf"Software\PingMe-test-{uuid.uuid4().hex}"
    key = WindowsRunKey(key_path=path)
    try:
        key.enable(COMMAND)
        assert key.current() == COMMAND
        key.disable()
        assert key.current() is None
    finally:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)


def test_launch_agent_round_trip(tmp_path):
    agent = MacLaunchAgent(folder=tmp_path / "LaunchAgents")
    assert agent.current() is None
    agent.enable(["/usr/bin/python3", "/x/pingme/__main__.py", "app", "--hidden"])
    plist = plistlib.loads(agent.path.read_bytes())
    assert plist["Label"] == "local.pingme.app" and plist["RunAtLoad"] is True
    assert agent.current() == ["/usr/bin/python3", "/x/pingme/__main__.py", "app", "--hidden"]
    agent.disable()
    assert not agent.path.exists() and agent.current() is None


def test_launch_command_starts_hidden_from_any_folder():
    command = launch_command()
    assert command[-2:] == ["app", "--hidden"]
    assert Path(command[1]).name == "__main__.py" and Path(command[1]).is_absolute()
    if sys.platform == "win32" and Path(sys.executable).with_name("pythonw.exe").is_file():
        assert Path(command[0]).name == "pythonw.exe"
    assert _split_windows('"a b\\c.exe" d "e f"') == ["a b\\c.exe", "d", "e f"]


class FakeBackend:
    def __init__(self, command=None):
        self.command = command
        self.calls: list[str] = []

    def current(self):
        return self.command

    def enable(self, command):
        self.calls.append("enable")
        self.command = command

    def disable(self):
        self.calls.append("disable")
        self.command = None


def test_sync_registers_updates_and_removes():
    backend = FakeBackend()
    login = StartAtLogin(backend, managed=True, command=["pingme", "app", "--hidden"])
    assert login.sync(True) == "enabled"
    assert login.sync(True) == "unchanged" and backend.calls == ["enable"]
    backend.command = ["old", "path"]  # PingMe moved: rewrite it
    assert login.sync(True) == "enabled"
    assert login.registered()
    assert login.sync(False) == "disabled" and backend.command is None
    assert login.sync(False) == "unchanged"


def test_sync_never_touches_an_unmanaged_instance():
    backend = FakeBackend()
    for login in (StartAtLogin(backend, managed=False), StartAtLogin(None, managed=True)):
        assert login.sync(True) == "unmanaged"
        assert not login.available and login.why_unavailable
    assert backend.calls == []


def test_only_the_normal_data_folder_is_managed(isolated_user_data, tmp_path, monkeypatch):
    from pingme.desktop import autostart

    monkeypatch.setattr(autostart, "default_backend", lambda: FakeBackend())
    assert StartAtLogin.for_data_dir(isolated_user_data, environ={}).managed
    assert not StartAtLogin.for_data_dir(tmp_path / "other", environ={}).managed
    dev = StartAtLogin.for_data_dir(isolated_user_data, environ={"PINGME_DEV": "1"})
    assert not dev.managed


# -- one instance -----------------------------------------------------------------------------


def test_second_instance_cannot_take_the_lock(tmp_path):
    first = SingleInstance(tmp_path / "data", folder=tmp_path / "locks")
    second = SingleInstance(tmp_path / "data", folder=tmp_path / "locks")
    other = SingleInstance(tmp_path / "other-data", folder=tmp_path / "locks")
    assert first.acquire() and first.held
    assert not second.acquire()
    assert other.acquire()  # another data folder is another PingMe
    first.release()
    assert second.acquire()
    second.release()
    other.release()


def test_running_instance_is_asked_to_show_its_window(tmp_path):
    first = SingleInstance(tmp_path / "data", folder=tmp_path)
    second = SingleInstance(tmp_path / "data", folder=tmp_path)
    assert first.acquire()
    assert show_running(second) is False  # nothing published yet
    first.publish(54321, "activate-key")
    calls = []

    class Response:
        status_code = 204

    def post(url, headers, timeout):
        calls.append((url, headers))
        return Response()

    assert show_running(second, post=post) is True
    assert calls == [("http://127.0.0.1:54321/instance/show", {ACTIVATE_HEADER: "activate-key"})]

    def refused(url, headers, timeout):
        raise OSError("connection refused")

    assert show_running(second, post=refused) is False
    first.release()
    assert not first.info_path.exists()
