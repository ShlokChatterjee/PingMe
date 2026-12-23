"""The desktop window's local API: token checks, Status, Settings, export, delete-all."""

from __future__ import annotations

import json
import logging
import zipfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pingme.clock import iso
from pingme.config import load_settings
from pingme.keychain import SERVICE
from pingme.service import PingMeService
from pingme.ui.launcher import LocalServer
from pingme.ui.server import TOKEN_COOKIE, TOKEN_HEADER, create_app

PORT = 8765
TOKEN = "test-token-0123456789abcdef"
ICS = "https://moodle.example.edu/calendar/export_execute.php?authtoken=SECRET-ICS"
APP_PASSWORD = "abcd efgh ijkl mnop"
API_KEY = "sk-ant-test-KEY-0123456789"


@pytest.fixture
def data_dir(tmp_path) -> Path:
    folder = tmp_path / "PingMe"
    folder.mkdir()
    (folder / "settings.json").write_text(
        json.dumps(
            {
                "version": 1,
                "email": {"gmail_address": "bot@gmail.com", "briefing_recipient": "me@example.com"},
                "moodle": {"base_url": "https://moodle.example.edu"},
            }
        ),
        encoding="utf-8",
    )
    return folder


@pytest.fixture
def ui(data_dir, fake_keyring, clock, tmp_path):
    for name, value in (
        ("MOODLE_ICS_URL", ICS),
        ("GMAIL_APP_PASSWORD", APP_PASSWORD),
        ("LLM_API_KEY", API_KEY),
    ):
        fake_keyring.set_password(SERVICE, name, value)

    def load():
        return load_settings(required=(), environ={}, data_dir=data_dir)

    opened: list[Path] = []
    deleted: list[bool] = []
    service = PingMeService(load(), clock=clock, settings_loader=load, opener=opened.append)
    app = create_app(
        service,
        TOKEN,
        PORT,
        on_deleted=lambda: deleted.append(True),
        export_dir=tmp_path / "Downloads",
    )
    client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")

    class UI:
        pass

    ui = UI()
    ui.service, ui.client, ui.opened, ui.deleted = service, client, opened, deleted
    ui.keyring, ui.data_dir, ui.downloads = fake_keyring, data_dir, tmp_path / "Downloads"
    return ui


def signed_in(client: TestClient) -> TestClient:
    response = client.get(f"/?token={TOKEN}", follow_redirects=False)
    assert response.status_code == 303
    return client


def post(client: TestClient, url: str, data: dict | None = None):
    return client.post(url, data=data or {}, headers={TOKEN_HEADER: TOKEN})


# -- the token --------------------------------------------------------------------


@pytest.mark.parametrize(
    "path", ["/", "/status", "/settings", "/status/panel", "/static/style.css"]
)
def test_every_page_needs_the_token(ui, path):
    assert ui.client.get(path).status_code == 403
    assert ui.client.get(path, headers={TOKEN_HEADER: "wrong"}).status_code == 403


def test_launch_url_moves_token_into_a_strict_cookie(ui):
    response = ui.client.get(f"/status?token={TOKEN}", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/status"  # the token leaves the address
    cookie = response.headers["set-cookie"]
    assert f"{TOKEN_COOKIE}={TOKEN}" in cookie
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie
    page = ui.client.get("/status")
    assert page.status_code == 200
    assert "Moodle calendar feed" in page.text
    assert page.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]


def test_wrong_token_in_address_is_refused(ui):
    assert ui.client.get("/?token=nope", follow_redirects=False).status_code == 403


def test_changes_need_the_header_not_just_the_cookie(ui):
    client = signed_in(ui.client)
    assert client.post("/status/open-logs").status_code == 403  # cookie alone: refused
    assert post(client, "/status/open-logs").status_code == 200
    assert ui.opened == [ui.data_dir]


def test_other_host_names_are_refused(ui):
    client = TestClient(ui.client.app, base_url=f"http://evil.example:{PORT}")
    response = client.get("/status", headers={TOKEN_HEADER: TOKEN})
    assert response.status_code == 403
    other_port = TestClient(ui.client.app, base_url="http://127.0.0.1:9999")
    assert other_port.get("/status", headers={TOKEN_HEADER: TOKEN}).status_code == 403


def test_favicon_request_is_answered_quietly(ui):
    assert signed_in(ui.client).get("/favicon.ico").status_code == 204


def test_pages_carry_the_token_for_htmx(ui):
    page = signed_in(ui.client).get("/settings").text
    assert f'"X-PingMe-Token": "{TOKEN}"' in page
    assert '<script src="/static/htmx.min.js"' in page
    assert ui.client.get("/static/htmx.min.js").status_code == 200


# -- Status ------------------------------------------------------------------------


def test_status_shows_sources_errors_session_and_brief_times(ui):
    db, clock = ui.service.db, ui.service.clock
    status = db.get_source_status("gmail")
    status.known = True
    status.state = "failing"
    status.last_attempt_at = iso(clock.now())
    status.consecutive_failures = 3
    status.last_error = "login rejected (check the app password)"
    db.save_source_status(status)

    page = signed_in(ui.client).get("/status").text
    assert "login rejected (check the app password)" in page
    assert "3 times in a row" in page
    assert "Failing" in page
    assert "Not run yet" in page  # moodle_ics never ran
    assert "No Moodle sign-in saved yet" in page
    # Monday Dec 14 12:00 Halifax: next daily Tuesday 7:00 AM, weekly Sunday 7:00 PM.
    assert "Tue Dec 15, 7:00 AM" in page
    assert "Sun Dec 20, 7:00 PM" in page
    assert "Open log folder" in page


def test_status_reports_saved_and_expired_session(ui):
    state = ui.service.settings.browser_state_path
    state.parent.mkdir(parents=True)
    state.write_text("{}", encoding="utf-8")
    client = signed_in(ui.client)
    assert "Signed in" in client.get("/status/panel").text

    moodle = ui.service.db.get_source_status("moodle")
    moodle.state = "expired"
    ui.service.db.save_source_status(moodle)
    panel = client.get("/status/panel").text
    assert "Moodle sign-in has expired" in panel
    assert panel.startswith('<div id="status-panel"')  # a partial for htmx, not a page


# -- Settings ----------------------------------------------------------------------


def test_settings_show_every_setting_and_never_a_secret(ui):
    page = signed_in(ui.client).get("/settings").text
    for value in (ICS, APP_PASSWORD, API_KEY):
        assert value not in page
    assert page.count("•••••••• stored") == 3
    for label in ("Daily brief", "Browser", "Model for chat", "Crunch warnings", "Send briefs to"):
        assert label in page
    assert 'value="bot@gmail.com"' in page
    assert str(ui.data_dir.resolve()) in page


def test_saving_settings_writes_only_changes_and_applies_them(ui):
    client = signed_in(ui.client)
    response = post(client, "/settings", {"daily_time": "06:30", "crunch_min_items": "3"})
    assert "Saved 1 change(s)." in response.text
    stored = json.loads((ui.data_dir / "settings.json").read_text(encoding="utf-8"))
    assert stored["briefs"] == {"daily_time": "06:30"}
    assert "crunch" not in stored  # an unchanged default is not pinned
    assert ui.service.settings.daily_time == "06:30"
    assert "Tue Dec 15, 6:30 AM" in client.get("/status").text

    # Clearing a field goes back to the default.
    post(client, "/settings", {"daily_time": ""})
    assert ui.service.settings.daily_time == "07:00"


def test_invalid_settings_are_rejected_and_nothing_is_saved(ui):
    client = signed_in(ui.client)
    before = json.loads((ui.data_dir / "settings.json").read_text(encoding="utf-8"))
    response = post(client, "/settings", {"weekly_day": "funday", "crunch_min_items": "lots"})
    assert "Choose one of the options." in response.text
    assert "Enter a number." in response.text
    assert 'aria-invalid="true"' in response.text

    response = post(client, "/settings", {"timezone": "Mars/Olympus"})
    assert "Unknown timezone" in response.text
    after = json.loads((ui.data_dir / "settings.json").read_text(encoding="utf-8"))
    assert {k: v for k, v in after.items() if k != "version"} == {
        k: v for k, v in before.items() if k != "version"
    }
    assert ui.service.settings.timezone == "America/Halifax"


def test_secrets_are_stored_in_the_keychain_and_can_be_removed(ui):
    client = signed_in(ui.client)
    response = post(client, "/settings", {"secret_LLM_API_KEY": "sk-ant-NEW-KEY"})
    assert "Saved 1 change(s)." in response.text
    assert "sk-ant-NEW-KEY" not in response.text
    assert ui.keyring.store[(SERVICE, "LLM_API_KEY")] == "sk-ant-NEW-KEY"
    assert ui.service.settings.llm_api_key == "sk-ant-NEW-KEY"

    post(client, "/settings", {"clear_LLM_API_KEY": "1"})
    assert (SERVICE, "LLM_API_KEY") not in ui.keyring.store
    assert ui.service.secret_status()["LLM_API_KEY"] is False

    response = post(client, "/settings", {"secret_MOODLE_ICS_URL": "http://insecure"})
    assert "must start with https://" in response.text
    assert ui.keyring.store[(SERVICE, "MOODLE_ICS_URL")] == ICS


# -- export and delete ---------------------------------------------------------------


def test_export_zips_data_without_the_moodle_session(ui):
    state = ui.service.settings.browser_state_path
    state.parent.mkdir(parents=True)
    state.write_text('{"cookies": "live"}', encoding="utf-8")
    (ui.data_dir / "outlines").mkdir()
    (ui.data_dir / "outlines" / "cs.pdf").write_bytes(b"%PDF")
    ui.service.allowlist_add("coop.upei.ca")

    client = signed_in(ui.client)
    response = post(client, "/settings/export")
    assert "Exported to" in response.text
    [archive] = list(ui.downloads.glob("pingme-export-*.zip"))
    with zipfile.ZipFile(archive) as z:
        names = set(z.namelist())
        assert {"pingme.db", "settings.json", "outlines/cs.pdf"} <= names
        assert not any(n.startswith("browser_state") for n in names)
        db_copy = ui.downloads / "copy.db"
        db_copy.write_bytes(z.read("pingme.db"))
    from pingme.sender_list import allowlist_entries
    from pingme.storage.database import Database

    assert allowlist_entries(Database(db_copy)) == [("coop.upei.ca", None)]

    post(client, "/settings/export/show")
    assert ui.opened == [ui.downloads]


def test_delete_needs_the_typed_confirmation(ui):
    client = signed_in(ui.client)
    response = post(client, "/settings/delete", {"confirm": "delete"})
    assert "Nothing was deleted" in response.text
    assert (ui.data_dir / "pingme.db").is_file()
    assert ui.deleted == []


def test_delete_all_data(ui):
    data = ui.data_dir
    (data / "browser_state").mkdir()
    (data / "browser_state" / "moodle.json").write_text("{}", encoding="utf-8")
    (data / "notes.txt").write_text("not PingMe's", encoding="utf-8")
    # An open log file, as in the running app (Windows refuses to delete open files).
    handler = logging.FileHandler(data / "pingme.log", encoding="utf-8")
    logging.getLogger().addHandler(handler)
    try:
        logging.getLogger("pingme.test").warning("hello")
        client = signed_in(ui.client)
        response = post(client, "/settings/delete", {"confirm": "DELETE"})
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()

    assert response.headers["HX-Redirect"] == "/status"
    assert ui.deleted == [True]
    assert sorted(p.name for p in data.iterdir()) == ["notes.txt"]  # only others' files left
    assert ui.keyring.store == {}
    page = client.get("/status").text
    assert "All PingMe data was deleted" in page
    assert "pingme.db" in page and "LLM_API_KEY (keychain)" in page
    assert post(client, "/settings", {"daily_time": "05:00"}).text.count("deleted") >= 1
    assert not (data / "settings.json").exists()


def test_delete_removes_the_folder_when_only_pingme_used_it(ui):
    post(signed_in(ui.client), "/settings/delete", {"confirm": "DELETE"})
    assert not ui.data_dir.exists()


# -- launcher ---------------------------------------------------------------------


def test_local_server_binds_loopback_on_a_free_port(ui):
    server = LocalServer(ui.service)
    assert server.sock.getsockname()[0] == "127.0.0.1"
    server.start()
    try:
        # The first page imports the Claude SDK, which can take seconds on Windows.
        with httpx.Client(follow_redirects=True, timeout=30) as http:
            assert http.get(f"http://127.0.0.1:{server.port}/status").status_code == 403
            response = http.get(server.launch_url)
            assert response.status_code == 200
            assert str(response.url) == f"http://127.0.0.1:{server.port}/today"
    finally:
        server.stop()
    assert not server.thread.is_alive()


# -- desktop app hooks (phase 7) -------------------------------------------------------------


class FakeStartAtLogin:
    def __init__(self, available=True):
        self.available = available
        self.why_unavailable = "Start at login is set only for the normal PingMe data folder."
        self.synced: list[bool] = []

    def sync(self, enabled):
        self.synced.append(enabled)
        return "enabled" if enabled else "disabled"


def desktop_ui(ui, start_at_login=None, shown=None):
    app = create_app(
        ui.service,
        TOKEN,
        PORT,
        activation_key="activate-123",
        on_show=(lambda: shown.append(True)) if shown is not None else None,
        start_at_login=start_at_login,
    )
    return signed_in(TestClient(app, base_url=f"http://127.0.0.1:{PORT}"))


def test_start_at_login_toggle_saves_and_applies(ui):
    login = FakeStartAtLogin()
    client = desktop_ui(ui, start_at_login=login)
    page = client.get("/settings").text
    assert "Start PingMe when I sign in to this computer" in page
    assert 'name="start_at_login" checked' in page  # on by default

    off = post(client, "/settings/start-at-login", {}).text
    assert "start by itself" in off and 'name="start_at_login" checked' not in off
    assert login.synced == [False]
    stored = json.loads((ui.data_dir / "settings.json").read_text(encoding="utf-8"))
    assert stored["app"] == {"start_at_login": False}
    assert ui.service.settings.start_at_login is False

    on = post(client, "/settings/start-at-login", {"start_at_login": "on"}).text
    assert "will start when you sign in" in on and login.synced == [False, True]


def test_start_at_login_explains_when_it_is_not_managed(ui):
    unmanaged = desktop_ui(ui, start_at_login=FakeStartAtLogin(available=False))
    assert "only for the normal PingMe data folder" in unmanaged.get("/settings").text
    no_app = desktop_ui(ui)
    assert "takes effect when PingMe runs as the desktop app" in no_app.get("/settings").text


def test_activation_endpoint_only_shows_the_window(ui):
    shown: list[bool] = []
    app = create_app(
        ui.service, TOKEN, PORT, activation_key="activate-123", on_show=lambda: shown.append(True)
    )
    raw = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")  # no launch token at all
    assert raw.post("/instance/show").status_code == 403
    assert raw.post("/instance/show", headers={"X-PingMe-Activate": "wrong"}).status_code == 403
    assert (
        raw.get("/instance/show", headers={"X-PingMe-Activate": "activate-123"}).status_code == 403
    )
    assert (
        raw.post("/instance/show", headers={"X-PingMe-Activate": "activate-123"}).status_code == 204
    )
    # The key opens nothing else.
    assert raw.get("/status", headers={"X-PingMe-Activate": "activate-123"}).status_code == 403
    import time

    deadline = time.monotonic() + 3
    while not shown and time.monotonic() < deadline:
        time.sleep(0.02)
    assert shown == [True]
    no_key = TestClient(create_app(ui.service, TOKEN, PORT), base_url=f"http://127.0.0.1:{PORT}")
    assert no_key.post("/instance/show", headers={"X-PingMe-Activate": ""}).status_code == 403


def test_senders_page_outside_the_wizard(ui, clock):
    from pingme.sender_list import store_outline_contacts
    from pingme.storage.models import Teacher

    store_outline_contacts(
        ui.service.db,
        "CS 2910",
        [
            Teacher(
                "CS 2910", "Grace Hopper", "ghopper@upei.ca", role="instructor", source="outline"
            )
        ],
        clock,
    )
    client = signed_in(ui.client)
    page = client.get("/senders").text
    assert "ghopper@upei.ca" in page and 'data-copy="sender-list"' in page
    assert 'class="steps"' not in page  # the normal window, not the wizard
    status = client.get("/status").text
    assert 'href="/senders"' in status


def test_status_shows_pause_and_tray_sign_in(ui):
    client = signed_in(ui.client)
    page = client.get("/status").text
    assert "Sign in to Moodle</strong> from the PingMe tray icon" in page
    assert "Paused from the tray" not in page
    ui.service.pause()
    assert "Paused from the tray" in client.get("/status/panel").text


# -- update banner ----------------------------------------------------------------


class FakeUpdates:
    def __init__(self, available=None):
        self.available = available
        self.checks = 0

    def check(self):
        self.checks += 1
        return self.available


def updates_ui(ui, updates, opened_links):
    ui.service._link_opener = opened_links.append
    app = create_app(ui.service, TOKEN, PORT, updates=updates)
    return signed_in(TestClient(app, base_url=f"http://127.0.0.1:{PORT}"))


def test_update_banner_shows_a_newer_release_and_opens_its_page(ui):
    from pingme.updates import Update

    links: list[str] = []
    release = Update("9.0.0", "https://github.com/ShlokChatterjee/PingMe/releases/tag/v9.0.0")
    client = updates_ui(ui, FakeUpdates(release), links)
    page = client.get("/status").text
    assert "PingMe 9.0.0 is available." in page and 'data-dismiss="update-banner"' in page
    assert "Opened the download page" in post(client, "/update/open").text
    assert links == [release.url]


def test_no_banner_without_an_update_or_when_turned_off(ui):
    from pingme.updates import Update

    links: list[str] = []
    assert "update-banner" not in updates_ui(ui, FakeUpdates(), links).get("/status").text

    updates = FakeUpdates(Update("9.0.0", "https://github.com/ShlokChatterjee/PingMe/releases"))
    client = updates_ui(ui, updates, links)
    settings_page = client.get("/settings").text
    assert 'name="check_updates" checked' in settings_page  # on by default
    off = post(client, "/settings/check-updates", {}).text
    assert 'name="check_updates" checked' not in off and "Saved." in off
    stored = json.loads((ui.data_dir / "settings.json").read_text(encoding="utf-8"))
    assert stored["app"] == {"check_updates": False}
    assert "update-banner" not in client.get("/status").text
    assert "No update is known" in post(client, "/update/open").text
    assert links == []


# -- feedback ---------------------------------------------------------------------


def test_settings_offers_feedback_with_a_preview_and_opens_a_prefilled_issue(ui):
    links: list[str] = []
    ui.service._link_opener = links.append
    client = signed_in(ui.client)
    page = client.get("/settings").text
    assert "Send feedback" in page and "GitHub issues are <strong>public</strong>" in page
    assert "Recent warnings and errors:" in page

    assert "Opened the feedback form" in post(client, "/feedback/open").text
    assert len(links) == 1
    assert links[0].startswith("https://github.com/ShlokChatterjee/PingMe/issues/new?")
    assert "template=beta-feedback.yml" in links[0]
