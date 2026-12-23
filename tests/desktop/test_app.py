"""The desktop app: hide on close, tray menu, notifications, one instance, delete-all."""

from __future__ import annotations

import json
import time

import httpx
import pytest

from pingme.config import load_settings
from pingme.desktop import app as desktop_app
from pingme.desktop.app import STILL_RUNNING, DesktopApp
from pingme.desktop.instance import ACTIVATE_HEADER, SingleInstance
from pingme.desktop.tray import MENU, Tray
from pingme.service import PingMeService
from pingme.ui.launcher import run_app
from tests.fakes import FakePystray, FakeWebview, RecordingNotifications


class FakeSender:
    def __init__(self):
        self.sent = []

    def send_with_retry(self, subject, html, text):
        self.sent.append(subject)
        return True


class FakeIngestor:
    def __init__(self):
        self.runs = 0

    def run(self, deadline=None, progress=None):
        from pingme.ingest import IngestResult

        self.runs += 1
        return IngestResult([])


class FakeServer:
    port = 49152
    launch_url = "http://127.0.0.1:49152/?token=t"
    on_show = None


class FakeLogin:
    def __init__(self):
        self.calls = 0
        self.ok = True

    def sync(self, enabled):
        self.calls += 1
        self.last = enabled
        return "enabled" if enabled else "disabled"


def wait_for(condition, seconds=3.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def service(tmp_path, clock):
    data_dir = tmp_path / "PingMe"
    data_dir.mkdir()
    (data_dir / "settings.json").write_text(json.dumps({"version": 1}), encoding="utf-8")
    logins = []

    def login(base_url, path, browser):
        logins.append(base_url)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
        return True

    svc = PingMeService(
        load_settings(required=(), environ={}, data_dir=data_dir),
        clock=clock,
        sender=FakeSender(),
        ingestor=FakeIngestor(),
        login_flow=login,
    )
    svc.logins = logins
    svc.started = []
    svc.start_scheduler = lambda *a, **k: svc.started.append(k)  # no real jobs in tests
    return svc


def make_app(service, start_hidden=False, login=None, on_start=None):
    webview = FakeWebview(on_start)
    notifications = RecordingNotifications()
    app = DesktopApp(
        service,
        FakeServer(),
        webview,
        start_hidden=start_hidden,
        tray_factory=lambda a: Tray(a, pystray=FakePystray, refresh_seconds=3600),
        notifications_factory=lambda a: notifications,
        start_at_login=login,
    )
    app.run()
    return app, webview.windows[0], notifications


# -- window and lifecycle ----------------------------------------------------------------------


def test_run_opens_the_window_tray_notifications_and_scheduler(service):
    login = FakeLogin()
    app, window, notifications = make_app(service, login=login)
    assert window.url == FakeServer.launch_url and window.visible
    assert window.kwargs["min_size"] == (720, 520)
    assert app.tray.icon.running
    assert service.notifications is notifications
    assert service.started == [{}]
    assert login.calls == 1 and login.last is True  # on by default


def test_start_hidden_unless_setup_is_needed(service, tmp_path, clock):
    _, window, _ = make_app(service, start_hidden=True)
    assert not window.visible
    (service.settings_file).unlink()  # first run: the wizard must be seen
    _, window, _ = make_app(service, start_hidden=True)
    assert window.visible


def test_closing_the_window_hides_it_and_keeps_running(service):
    app, window, notifications = make_app(service)
    assert window.close_button() is False
    assert wait_for(lambda: "hide" in window.calls)
    assert not window.destroyed
    assert notifications.shown == [STILL_RUNNING]
    window.close_button()
    assert notifications.shown == [STILL_RUNNING]  # told once

    app.quit()
    assert app.tray.icon.stopped and window.destroyed and notifications.closed
    assert window.close_button() is True  # after Quit the close goes through


def test_show_and_notification_clicks_open_the_right_page(service):
    app, window, _ = make_app(service)
    app.show()
    assert window.calls[-2:] == ["show", "restore"] and window.loaded == []
    for action, path in (("today", "/today"), ("week", "/week"), ("senders", "/senders")):
        app.handle_action(action)
        assert window.loaded[-1] == f"http://127.0.0.1:49152{path}"


# -- tray menu -----------------------------------------------------------------------------


def test_tray_menu(service):
    app, _, _ = make_app(service)
    items = [i for i in app.tray.menu.items if i != FakePystray.Menu.SEPARATOR]
    assert tuple(i.text for i in items) == MENU
    assert [i.text for i in items if i.default] == ["Open PingMe"]
    assert app.tray.menu.items[-2] == FakePystray.Menu.SEPARATOR  # before Quit
    pause = items[3]
    assert pause.checked(pause) is False
    pause.action()
    assert service.paused and pause.checked(pause) is True
    pause.action()
    assert not service.paused


def test_tray_icon_follows_the_state(service):
    app, _, _ = make_app(service)
    tray = app.tray
    assert tray.refresh().level == "signin"  # no Moodle session saved yet
    assert "sign in to Moodle" in tray.icon.title
    updates = tray.icon.icon_updates
    tray.refresh()
    assert tray.icon.icon_updates == updates  # same colour: not redrawn
    service.settings.browser_state_path.parent.mkdir(parents=True, exist_ok=True)
    service.settings.browser_state_path.write_text("{}", encoding="utf-8")
    assert tray.refresh().level == "stale"  # signed in, but nothing checked yet
    assert tray.icon.icon_updates == updates + 1


def test_send_todays_brief_now_notifies_even_without_email(service):
    app, _, notifications = make_app(service)
    app.send_brief_now()
    assert wait_for(lambda: notifications.shown)
    notice = notifications.shown[0]
    assert notice.title == "Your daily brief is ready"
    assert notice.body.endswith("Click to read it in PingMe.") and notice.action == "today"
    assert service.sender.sent == []  # email is not set up: nothing sent
    # The notification counts as delivery when there is no email.
    assert wait_for(lambda: service.db.last_delivered_briefing("daily") is not None)


def test_sign_in_from_the_tray_or_a_notification(service):
    app, _, notifications = make_app(service)
    app.handle_action("signin")
    assert wait_for(lambda: notifications.shown)
    assert service.logins == [service.settings.moodle_base_url]
    assert notifications.shown[0].title == "Signed in to Moodle"
    assert wait_for(lambda: service.ingestor.runs == 1)  # fresh data straight away

    service._login_flow = lambda *a: False
    app.sign_in()
    assert wait_for(lambda: len(notifications.shown) == 2)
    failed = notifications.shown[1]
    assert failed.title == "Moodle sign-in not finished" and failed.action == "signin"


def test_delete_all_data_removes_start_at_login_and_quits(service, monkeypatch):
    monkeypatch.setattr(desktop_app, "CLOSE_AFTER_DELETE_SECONDS", 0)
    login = FakeLogin()
    app, window, _ = make_app(service, login=login)
    app.on_deleted()
    assert login.last is False
    assert wait_for(lambda: window.destroyed)


# -- the real server -------------------------------------------------------------------------


def test_run_app_serves_the_window_and_a_second_launch_shows_it(service, tmp_path):
    instance = SingleInstance(service.settings.data_dir, folder=tmp_path / "locks")
    assert instance.acquire()
    seen = {}

    def on_start(window):
        # The page loads through the real server.
        seen["page"] = httpx.get(window.url, follow_redirects=True).status_code
        info = instance.running_info()
        url = f"http://127.0.0.1:{info['port']}/instance/show"
        seen["wrong"] = httpx.post(url, headers={ACTIVATE_HEADER: "nope"}).status_code
        seen["right"] = httpx.post(url, headers={ACTIVATE_HEADER: info["key"]}).status_code
        seen["shown"] = wait_for(lambda: "show" in window.calls)

    notifications = RecordingNotifications()
    code = run_app(
        service,
        webview=FakeWebview(on_start),
        instance=instance,
        start_at_login=None,
        tray_factory=lambda a: Tray(a, pystray=FakePystray, refresh_seconds=3600),
        notifications_factory=lambda a: notifications,
    )
    assert code == 0
    assert seen == {"page": 200, "wrong": 403, "right": 204, "shown": True}
    instance.release()
