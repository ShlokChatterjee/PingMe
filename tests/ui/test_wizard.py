"""The first-run setup wizard, step by step (desktop phase 5)."""

from __future__ import annotations

import json
import smtplib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pingme.config import load_settings
from pingme.ingest import IngestResult, SourceResult
from pingme.keychain import SERVICE
from pingme.service import PingMeService
from pingme.sources.errors import SourceError
from pingme.ui.server import TOKEN_HEADER, create_app
from pingme.ui.tasks import TaskRunner
from tests.fakes import FakeLLM, FakeMoodleBrowser

PORT = 8766
TOKEN = "wizard-token-0123456789"
BASE = "https://moodle.example.edu"
FIXTURES = Path(__file__).parent.parent / "fixtures" / "moodle"
DASHBOARD = f"""<html><body><nav>
<a href="{BASE}/course/view.php?id=101">CS 2910</a>
<a href="{BASE}/course/view.php?id=202">MATH 2920</a></nav></body></html>"""
COURSE_PAGE = f'<a href="{BASE}/mod/resource/view.php?id=1">CS2910 Outline File</a>'


class FakeSender:
    def __init__(self, error: Exception | None = None):
        self.error = error
        self.sent: list[tuple[str, str]] = []

    def send(self, subject, html, text):
        if self.error:
            raise self.error
        self.sent.append((subject, text))


class FakeIngestor:
    def __init__(self):
        self.runs = 0

    def run(self, deadline=None, progress=None):
        self.runs += 1
        results = []
        for source, outcome in (
            ("moodle_ics", SourceResult("moodle_ics", found=12, new=12)),
            ("gmail", SourceResult("gmail", error="login rejected (check the app password)")),
            ("moodle", SourceResult("moodle", found=30, new=30)),
        ):
            if progress:
                progress(source, None)
                progress(source, outcome)
            results.append(outcome)
        return IngestResult(results)


@pytest.fixture
def wizard(tmp_path, fake_keyring, clock, monkeypatch):
    data_dir = tmp_path / "PingMe"
    monkeypatch.setattr(
        PingMeService, "system_timezone", staticmethod(lambda fallback="": "America/Toronto")
    )

    data_dir.mkdir()
    (data_dir / "settings.json").write_text(
        json.dumps({"version": 1, "moodle": {"base_url": BASE}, "setup": {"in_progress": True}}),
        encoding="utf-8",
    )

    def load():
        return load_settings(required=(), environ={}, data_dir=data_dir)

    browser = FakeMoodleBrowser(
        {
            "/my/": DASHBOARD,
            "/calendar/export.php": (FIXTURES / "calendar_export_form_standard.html").read_text(
                encoding="utf-8"
            ),
            "/course/view.php": COURSE_PAGE,
        },
        after_submit=(FIXTURES / "calendar_export_url_standard.html").read_text(encoding="utf-8"),
    )
    logins: list[str] = []
    outcome = {"login": True}

    def login(base_url, path, preference):
        logins.append(base_url)
        if outcome["login"]:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}", encoding="utf-8")
        return outcome["login"]

    settings = load()
    service = PingMeService(
        settings,
        clock=clock,
        settings_loader=load,
        login_flow=login,
        browser_factory=lambda: browser,
        sender=FakeSender(),
        ingestor=FakeIngestor(),
        llm=FakeLLM(),
    )
    app = create_app(service, TOKEN, PORT, runner=TaskRunner(inline=True))
    client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")
    client.get(f"/?token={TOKEN}", follow_redirects=False)

    class W:
        pass

    w = W()
    w.service, w.client, w.browser, w.logins, w.outcome = service, client, browser, logins, outcome
    w.keyring, w.data_dir = fake_keyring, data_dir
    return w


def post(w, url, data=None):
    return w.client.post(url, data=data or {}, headers={TOKEN_HEADER: TOKEN})


def stored(w) -> dict:
    return json.loads((w.data_dir / "settings.json").read_text(encoding="utf-8"))


# -- when the wizard appears ----------------------------------------------------------


def test_no_settings_file_means_first_run(tmp_path, clock):
    service = PingMeService(
        load_settings(required=(), environ={}, data_dir=tmp_path / "fresh"), clock=clock
    )
    assert service.setup_needed()


def test_first_run_sends_every_page_to_the_wizard(wizard):
    assert wizard.service.setup_needed()
    response = wizard.client.get("/status", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/setup"
    assert wizard.client.get("/settings", follow_redirects=False).status_code == 303
    htmx = wizard.client.get("/status/panel", headers={"HX-Request": "true"})
    assert htmx.headers["HX-Redirect"] == "/setup"
    page = wizard.client.get("/setup").text  # follows to /setup/welcome
    assert "Welcome to PingMe" in page
    assert "never sees or stores your UPEI password" in page
    assert 'aria-current="step"' in page
    assert 'href="/settings"' not in page  # no main navigation during setup


def test_existing_settings_skip_the_wizard(tmp_path, fake_keyring, clock):
    data_dir = tmp_path / "PingMe"
    data_dir.mkdir()
    (data_dir / "settings.json").write_text('{"version": 1}', encoding="utf-8")
    service = PingMeService(load_settings(required=(), environ={}, data_dir=data_dir), clock=clock)
    assert not service.setup_needed()
    client = TestClient(create_app(service, TOKEN, PORT), base_url=f"http://127.0.0.1:{PORT}")
    client.get(f"/?token={TOKEN}", follow_redirects=False)
    assert client.get("/status").status_code == 200


def test_a_restart_mid_wizard_returns_to_it(wizard):
    (wizard.data_dir / "settings.json").unlink()
    post(wizard, "/setup/start")
    assert stored(wizard)["setup"] == {"in_progress": True}
    assert wizard.service.setup_needed()
    assert wizard.client.get("/status", follow_redirects=False).headers["location"] == "/setup"


# -- Moodle ---------------------------------------------------------------------------


def test_sign_in_then_courses_are_listed(wizard):
    response = post(wizard, "/setup/start")
    assert response.headers["HX-Redirect"] == "/setup/moodle"
    assert "Use my saved sign-in" not in wizard.client.get("/setup/moodle").text

    page = post(wizard, "/setup/moodle/signin").text
    assert wizard.logins == [BASE]
    assert "found 2 course(s)" in page
    assert "CS 2910" in page and "MATH 2920" in page
    assert wizard.browser.closed
    assert "Use my saved sign-in" in wizard.client.get("/setup/moodle").text
    assert "found 2 course(s)" in post(wizard, "/setup/moodle/check").text


def test_failed_sign_in_says_what_to_do(wizard):
    wizard.outcome["login"] = False
    page = post(wizard, "/setup/moodle/signin").text
    assert "window was closed or the 5-minute limit" in page
    assert 'role="alert"' in page


# -- calendar --------------------------------------------------------------------------


def test_calendar_address_is_generated_and_stored_as_a_secret(wizard):
    page = post(wizard, "/setup/calendar/auto").text
    assert "Calendar connected" in page
    stored_url = wizard.keyring.store[(SERVICE, "MOODLE_ICS_URL")]
    assert "authtoken=0123456789abcdef" in stored_url
    assert "preset_time=recentupcoming" in stored_url
    assert "0123456789abcdef" not in page  # never shown
    assert "already stored" in wizard.client.get("/setup/calendar").text


def test_calendar_generation_failure_points_to_paste(wizard):
    wizard.browser.pages["/calendar/export.php"] = "<p>Export is turned off</p>"
    page = post(wizard, "/setup/calendar/auto").text
    assert "unexpected layout" in page
    assert "Paste it yourself" in wizard.client.get("/setup/calendar").text


def test_pasted_calendar_address_is_checked(wizard):
    bad = post(wizard, "/setup/calendar/paste", {"ics_url": "http://moodle/x"}).text
    assert "must start with https://" in bad
    other = post(wizard, "/setup/calendar/paste", {"ics_url": "https://example.com/feed"}).text
    assert "not a Moodle calendar export address" in other
    url = f"{BASE}/calendar/export_execute.php?userid=1&authtoken=abc"
    assert "Calendar connected" in post(wizard, "/setup/calendar/paste", {"ics_url": url}).text
    assert wizard.keyring.store[(SERVICE, "MOODLE_ICS_URL")] == url


# -- email ----------------------------------------------------------------------------


def test_email_is_saved_and_a_test_message_sent(wizard):
    response = post(
        wizard,
        "/setup/email",
        {
            "briefing_recipient": "me@example.com",
            "gmail_address": "bot@gmail.com",
            "gmail_app_password": "abcd efgh ijkl mnop",
        },
    )
    assert "Saved" in response.text
    assert stored(wizard)["email"] == {
        "briefing_recipient": "me@example.com",
        "gmail_address": "bot@gmail.com",
    }
    assert wizard.keyring.store[(SERVICE, "GMAIL_APP_PASSWORD")] == "abcd efgh ijkl mnop"
    assert "abcd efgh" not in wizard.client.get("/setup/email").text

    page = post(wizard, "/setup/email/test").text
    assert "Sent a test email to me@example.com" in page
    assert wizard.service.sender.sent[0][0] == "PingMe test email"


def test_email_problems_are_explained(wizard):
    assert (
        "must be an email address"
        in post(wizard, "/setup/email", {"briefing_recipient": "nope"}).text
    )
    page = post(wizard, "/setup/email/test").text
    assert "First fill in the PingMe Gmail address, the Gmail app password and where" in page
    post(
        wizard,
        "/setup/email",
        {
            "briefing_recipient": "me@example.com",
            "gmail_address": "bot@gmail.com",
            "gmail_app_password": "wrong",
        },
    )
    wizard.service._sender = FakeSender(smtplib.SMTPAuthenticationError(535, b"bad"))
    page = post(wizard, "/setup/email/test").text
    assert "Gmail refused the address or app password" in page
    assert "wrong" not in page


# -- schedule and extras ----------------------------------------------------------------


def test_schedule_defaults_to_the_computer_timezone(wizard):
    page = wizard.client.get("/setup/schedule").text
    assert 'value="America/Toronto"' in page
    response = post(
        wizard,
        "/setup/schedule",
        {
            "daily_time": "06:30",
            "weekly_day": "sat",
            "weekly_time": "18:00",
            "timezone": "America/Toronto",
        },
    )
    assert response.headers["HX-Redirect"] == "/setup/extras"
    s = wizard.service.settings
    assert (s.daily_time, s.weekly_day, s.weekly_time, s.timezone) == (
        "06:30",
        "sat",
        "18:00",
        "America/Toronto",
    )


def test_bad_schedule_is_rejected(wizard):
    page = post(
        wizard,
        "/setup/schedule",
        {"daily_time": "07:00", "weekly_day": "sun", "weekly_time": "19:00", "timezone": "Mars/X"},
    ).text
    assert "Unknown timezone" in page
    assert wizard.service.settings.timezone == "America/Halifax"


def test_extras_are_optional(wizard):
    response = post(wizard, "/setup/extras", {})
    assert response.headers["HX-Redirect"] == "/setup/finish"
    assert (SERVICE, "LLM_API_KEY") not in wizard.keyring.store
    assert stored(wizard)["setup"]["want_grades"] is False

    post(
        wizard,
        "/setup/extras",
        {"llm_api_key": "sk-ant-x", "want_grades": "1", "want_senders": "1"},
    )
    assert wizard.keyring.store[(SERVICE, "LLM_API_KEY")] == "sk-ant-x"
    page = wizard.client.get("/setup/finish").text
    assert "Set up grade weights" in page and "Set up professor email" in page


# -- first check and finishing ---------------------------------------------------------------


def test_first_check_shows_progress_and_a_brief_preview(wizard):
    page = post(wizard, "/setup/finish/run").text
    assert wizard.service.ingestor.runs == 1
    assert "Moodle calendar feed" in page and "(12 items)" in page
    assert "login rejected (check the app password)" in page
    assert "Problem" in page and "Done" in page
    assert "Your first daily brief" in page
    assert "PingMe Daily brief" in page


def test_running_step_keeps_polling(wizard):
    from pingme.ui.tasks import Task

    task = Task("t1", "first_check", "Checking Moodle...")
    task.steps = [{"label": "PingMe Gmail", "state": "running", "detail": ""}]
    wizard.service._ingestor = None
    runner = wizard.client.app.state.runner
    runner._tasks[task.id] = task
    page = wizard.client.get(f"/setup/task/{task.id}").text
    assert 'hx-trigger="every 1s"' in page
    assert "Checking Moodle..." in page and "Checking" in page
    task.state = "failed"
    task.error = "Moodle is down."
    page = wizard.client.get(f"/setup/task/{task.id}").text
    assert "every 1s" not in page and "Moodle is down." in page
    assert "no longer running" in wizard.client.get("/setup/task/missing").text


def test_finishing_opens_the_status_screen(wizard):
    post(wizard, "/setup/start")
    response = post(wizard, "/setup/complete")
    assert response.headers["HX-Redirect"] == "/status"
    assert not wizard.service.setup_needed()
    assert "completed_at" in stored(wizard)["setup"]
    assert wizard.client.get("/status").status_code == 200


def test_only_one_slow_step_at_a_time(wizard):
    runner = TaskRunner()
    import threading

    gate = threading.Event()
    first = runner.start("signin", "Signing in", lambda t: gate.wait(5))
    second = runner.start("calendar", "Calendar", lambda t: None)
    assert second is first
    gate.set()


# -- grade weights and professor email --------------------------------------------------------


def test_grade_weights_find_propose_confirm(wizard, clock):
    from pingme.clock import iso
    from pingme.intelligence.ranking import confirmed_weights

    now = iso(clock.now())
    with wizard.service.db.connect() as conn:
        item = conn.execute(
            "INSERT INTO scraped_items (source, item_type, item_id, title, course, metadata, "
            "first_seen_at, last_seen_at) VALUES ('moodle', 'assignment', 'assign:1', 'A1', "
            "'CS 2910', '{\"course_id\": 101}', ?, ?)",
            (now, now),
        ).lastrowid
    post(wizard, "/setup/extras", {"llm_api_key": "sk-ant-x", "want_grades": "1"})
    wizard.service._llm = FakeLLM(
        [
            {
                "components": [
                    {"name": "Assignments", "weight_percent": 40, "type": "assignment", "count": 1},
                    {"name": "Final", "weight_percent": 60, "type": "exam", "count": 0},
                ],
                "mapping": [{"assignment_id": item, "component": "Assignments"}],
            }
        ]
    )

    class Response:
        ok, status = True, 200
        headers = {"content-type": "text/plain"}

        def body(self):
            return b"Assignments 40%, Final 60%"

    class Request:
        def get(self, url):
            return Response()

    class Context:
        request = Request()

    wizard.browser.context = Context()

    page = wizard.client.get("/setup/grades").text
    assert "CS 2910" in page
    found = post(wizard, "/setup/grades/find", {"course": "CS 2910"}).text
    assert "CS2910 Outline" in found
    proposed = post(wizard, "/setup/grades/propose", {"course": "CS 2910", "candidate": "0"}).text
    assert 'name="pct::Assignments"' in proposed and 'value="40.0"' in proposed

    bad = post(
        wizard, "/setup/grades/confirm", {"course": "CS 2910", "pct::Assignments": "10"}
    ).text
    assert "not about 100%" in bad
    assert confirmed_weights(wizard.service.db) == {}
    ok = post(wizard, "/setup/grades/confirm", {"course": "CS 2910", "pct::Assignments": "40"}).text
    assert "Saved the CS 2910 grade weights" in ok
    assert confirmed_weights(wizard.service.db) == {item: pytest.approx(0.4)}


def test_grades_need_the_claude_key(wizard):
    assert "Add a Claude API key" in wizard.client.get("/setup/grades").text


def test_professor_email_lists_senders_and_clears_warnings(wizard, clock):
    from pingme.sender_list import pending_new_teachers, store_outline_contacts
    from pingme.storage.models import Teacher

    store_outline_contacts(
        wizard.service.db,
        "CS 2910",
        [
            Teacher(
                "CS 2910", "Grace Hopper", "ghopper@upei.ca", role="instructor", source="outline"
            )
        ],
        clock,
    )
    wizard.service.allowlist_add("coop.upei.ca")
    page = wizard.client.get("/setup/senders").text
    assert "ghopper@upei.ca; coop.upei.ca" in page
    assert 'data-copy="sender-list"' in page
    assert pending_new_teachers(wizard.service.db)
    assert "Noted" in post(wizard, "/setup/senders/done").text
    assert not pending_new_teachers(wizard.service.db)


def test_test_email_error_type_is_a_source_error(wizard):
    with pytest.raises(SourceError):
        wizard.service.send_test_email()
