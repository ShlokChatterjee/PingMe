"""PingMeService: the operations the CLI and the desktop app share (desktop phase 3)."""

from __future__ import annotations

import copy
import threading
from dataclasses import replace
from typing import Any

import pytest
from apscheduler.schedulers.background import BackgroundScheduler

from pingme.clock import iso
from pingme.config import ConfigError
from pingme.ingest import IngestResult, SourceResult
from pingme.intelligence.grade_weights import GradeImportError
from pingme.intelligence.llm import ChatTurn
from pingme.intelligence.ranking import confirmed_weights
from pingme.service import PingMeService
from pingme.storage.database import Database
from tests.fakes import FakeLLM

BASE = "https://moodle.example.edu"


class FakeSender:
    def __init__(self, ok: bool = True):
        self.ok = ok
        self.sent: list[str] = []

    def send_with_retry(self, subject: str, html: str, text: str) -> bool:
        self.sent.append(subject)
        return self.ok


class FakeIngestor:
    def __init__(self):
        self.calls: list[float | None] = []
        self.ran = threading.Event()

    def run(self, deadline: float | None = None) -> IngestResult:
        self.calls.append(deadline)
        self.ran.set()
        return IngestResult([SourceResult("moodle_ics", found=2, new=2)])


class FakeResponse:
    ok = True
    status = 200
    headers = {"content-type": "text/plain"}

    def body(self) -> bytes:
        return b"Assignments 40%, Final 60%"


class FakeBrowser:
    """Stands in for MoodleBrowser: serves one course page, downloads one file."""

    def __init__(self, html: str):
        self.html = html
        self.visited: list[str] = []
        self.closed = False
        browser = self

        class Page:
            def content(self) -> str:
                return browser.html

        class Request:
            def get(self, url: str) -> FakeResponse:
                browser.visited.append(url)
                return FakeResponse()

        class Context:
            request = Request()

        self.page = Page()
        self.context = Context()

    def goto(self, url: str) -> str:
        self.visited.append(url)
        return url

    def close(self) -> None:
        self.closed = True


COURSE_PAGE = f"""
<a href="{BASE}/mod/resource/view.php?id=1">CS2910 Outline Fall 2026 File</a>
<a href="{BASE}/mod/resource/view.php?id=2">Lecture 1 slides File</a>
"""
FILES_ONLY_PAGE = f'<a href="{BASE}/mod/resource/view.php?id=2">Lecture 1 slides File</a>'

PROPOSAL = {
    "components": [
        {"name": "Assignments", "weight_percent": 40, "type": "assignment", "count": 1},
        {"name": "Final", "weight_percent": 60, "type": "exam", "count": 0},
    ],
    "mapping": [{"assignment_id": 1, "component": "Assignments"}],
    "contacts": [{"name": "Grace Hopper", "email": "ghopper@upei.ca", "role": "instructor"}],
}


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "t.db")
    database.initialise()
    return database


@pytest.fixture
def parts():
    return {
        "llm": FakeLLM(),
        "sender": FakeSender(),
        "ingestor": FakeIngestor(),
        "browser": FakeBrowser(COURSE_PAGE),
        "logins": [],
    }


@pytest.fixture
def service(settings, db, clock, parts):
    def login(base_url, path, browser):
        parts["logins"].append((base_url, path, browser))
        return parts.get("login_ok", True)

    return PingMeService(
        settings,
        db=db,
        clock=clock,
        llm=parts["llm"],
        sender=parts["sender"],
        ingestor=parts["ingestor"],
        login_flow=login,
        browser_factory=lambda: parts["browser"],
    )


def add_moodle_item(db, clock, item_id, item_type, title, course, course_id=101):
    now = iso(clock.now())
    with db.connect() as conn:
        cur = conn.execute(
            "INSERT INTO scraped_items (source, item_type, item_id, title, course, metadata, "
            "first_seen_at, last_seen_at) VALUES ('moodle', ?, ?, ?, ?, ?, ?, ?)",
            (item_type, item_id, title, course, f'{{"course_id": {course_id}}}', now, now),
        )
        return cur.lastrowid


# -- construction ------------------------------------------------------------------


def test_owns_a_database_and_creates_clients_lazily(settings):
    service = PingMeService(settings)
    assert settings.db_path.is_file()
    assert "scraped_items" in service.db.table_names()
    assert service.llm is not None  # the conftest settings carry an API key
    assert service.sender.settings is settings


def test_without_api_key_llm_is_optional_but_chat_requires_it(settings, db):
    service = PingMeService(replace(settings, llm_api_key=""), db=db)
    assert service.llm is None
    with pytest.raises(ConfigError, match="LLM_API_KEY"):
        service.require_llm()
    with pytest.raises(ConfigError, match="LLM_API_KEY"):
        service.new_chat()


def test_default_ingestor_notifies_only_with_a_recipient(settings, db):
    with_recipient = PingMeService(settings, db=db, sender=FakeSender())
    assert with_recipient.ingestor.notifier is not None
    assert with_recipient.ingestor is with_recipient.ingestor  # one shared lock
    without = PingMeService(replace(settings, briefing_recipient=""), db=db)
    assert without.ingestor.notifier is None


# -- ingestion and briefs ----------------------------------------------------------


def test_ingest_runs_one_cycle(service, parts):
    result = service.ingest()
    assert result.results[0].describe() == "moodle_ics: 2 items, 2 new, 0 modified, 0 removed"
    assert parts["ingestor"].calls == [None]


def test_preview_brief_sends_nothing(service, parts, db):
    brief = service.preview_brief("daily")
    assert brief.type == "daily"
    assert parts["sender"].sent == []
    assert db.last_delivered_briefing("daily") is None


def test_send_brief_ingests_when_stale_then_delivers(service, parts, db):
    briefing_id, delivered = service.send_brief("weekly")
    assert delivered
    assert len(parts["ingestor"].calls) == 1 and parts["ingestor"].calls[0] is not None
    assert len(parts["sender"].sent) == 1
    assert db.last_delivered_briefing("weekly")["id"] == briefing_id


# -- Moodle session ----------------------------------------------------------------


def test_relogin_passes_settings_to_the_login_flow(service, parts, settings, db, tmp_path):
    assert service.relogin() is True
    assert parts["logins"] == [(BASE, settings.browser_state_path, "auto")]
    assert db.get_source_status("moodle").state == "valid"

    parts["login_ok"] = False
    assert service.relogin(tmp_path / "copy.json") is False
    assert parts["logins"][-1][1] == tmp_path / "copy.json"
    assert db.get_source_status("moodle").state == "expired"


# -- senders and allowlist -----------------------------------------------------------


def test_allowlist_and_senders(service):
    assert service.allowlist_add("Coop.UPEI.ca", "co-op office") == "coop.upei.ca"
    service.allowlist_add("registrar@upei.ca")
    assert service.allowlist() == [
        ("coop.upei.ca", "co-op office"),
        ("registrar@upei.ca", None),
    ]
    with pytest.raises(ValueError):
        service.allowlist_add("not an address")
    senders = service.senders()
    assert senders.addresses == ["registrar@upei.ca"]
    assert senders.domains == ["coop.upei.ca"]
    assert service.allowlist_remove("coop.upei.ca") is True
    assert service.allowlist_remove("coop.upei.ca") is False


def test_viewing_senders_clears_new_teacher_warnings_only_when_marked(service, parts, tmp_path):
    outline = tmp_path / "outline.txt"
    outline.write_text("Instructor: Grace Hopper, ghopper@upei.ca", encoding="utf-8")
    parts["llm"].json_replies = [{**PROPOSAL, "components": [], "mapping": []}]
    service.propose_grades("CS 2910", outline)
    assert service.status().pending_new_teachers == ["Grace Hopper (CS 2910)"]
    service.senders(mark_printed=False)
    assert service.status().pending_new_teachers == ["Grace Hopper (CS 2910)"]
    service.senders()
    assert service.status().pending_new_teachers == []


# -- grade import, step by step -------------------------------------------------------


def test_grade_courses(service, db, clock):
    assert service.grade_courses() == []
    add_moodle_item(db, clock, "assign:1", "assignment", "A1", "CS 2910")
    add_moodle_item(db, clock, "discussion:1", "announcement", "Hi", "MATH 2920", 202)
    assert service.grade_courses() == ["CS 2910", "MATH 2920"]
    assert service.grade_courses("math 2920") == ["MATH 2920"]
    assert service.grade_courses("BIO 1010") == ["BIO 1010"]


def test_find_and_download_outline(service, parts, db, clock, settings):
    add_moodle_item(db, clock, "assign:1", "assignment", "A1", "CS 2910")
    lookup = service.find_outlines("CS 2910")
    assert lookup.problem is None and lookup.named_like_outline
    assert [c.name for c in lookup.candidates] == ["CS2910 Outline Fall 2026"]
    assert parts["browser"].visited == [f"{BASE}/course/view.php?id=101"]

    path = service.download_outline("CS 2910", lookup.candidates[0])
    assert path.parent == settings.outlines_dir / "CS_2910"
    assert path.read_text(encoding="utf-8") == "Assignments 40%, Final 60%"

    service.close_browser()
    assert parts["browser"].closed


def test_find_outlines_falls_back_to_all_files_or_reports_problem(service, parts, db, clock):
    parts["browser"].html = FILES_ONLY_PAGE
    add_moodle_item(db, clock, "assign:1", "assignment", "A1", "CS 2910")
    lookup = service.find_outlines("CS 2910")
    assert not lookup.named_like_outline
    assert [c.name for c in lookup.candidates] == ["Lecture 1 slides"]

    unknown = service.find_outlines("BIO 1010")
    assert unknown.problem == "course id unknown; rerun ingestion or use --file."
    assert unknown.candidates == []


def test_propose_edit_confirm(service, parts, db, clock, tmp_path):
    item = add_moodle_item(db, clock, "assign:1", "assignment", "A1", "CS 2910")
    reply = copy.deepcopy(PROPOSAL)
    reply["mapping"][0]["assignment_id"] = item
    parts["llm"].json_replies = [reply]
    outline = tmp_path / "outline.txt"
    outline.write_text(
        "Instructor: Grace Hopper, ghopper@upei.ca. Assignments 40%, Final 60%.", encoding="utf-8"
    )

    proposal = service.propose_grades("CS 2910", outline)
    assert proposal.source_name == "outline.txt"
    assert proposal.contacts_saved == 1  # saved before confirmation, as in the CLI
    assert proposal.skip_reason is None and proposal.problem is None
    assert confirmed_weights(db) == {}

    service.edit_grades(proposal, {"Assignments": 30})
    assert proposal.problem  # 30 + 60 is not about 100%
    with pytest.raises(GradeImportError):
        service.confirm_grades(proposal)

    service.edit_grades(proposal, {"Assignments": 40})
    service.confirm_grades(proposal)
    assert confirmed_weights(db) == {item: pytest.approx(0.4)}
    rows = service.grade_weights()
    assert {r["component"] for r in rows} == {"Assignments", "Final"}

    # Zero removes a component and its assignment mapping.
    service.edit_grades(proposal, {"Assignments": 0})
    assert [c.name for c in proposal.proposal.components] == ["Final"]
    assert proposal.proposal.assignments == {}


def test_proposal_without_assignments_cannot_be_confirmed(service, parts, tmp_path):
    parts["llm"].json_replies = [{**PROPOSAL, "mapping": []}]
    outline = tmp_path / "outline.txt"
    outline.write_text("Assignments 40%, Final 60%", encoding="utf-8")
    proposal = service.propose_grades("MATH 2920", outline)
    assert proposal.skip_reason == "no Moodle assignments to weight; breakdown not saved."
    with pytest.raises(GradeImportError, match="no Moodle assignments"):
        service.confirm_grades(proposal)


def test_bad_model_output_raises(service, parts, tmp_path):
    outline = tmp_path / "outline.txt"
    outline.write_text("Final 100%", encoding="utf-8")
    parts["llm"].json_replies = [{"nonsense": 1}, {"nonsense": 2}]
    with pytest.raises(GradeImportError):
        service.propose_grades("CS 2910", outline)


# -- chat --------------------------------------------------------------------------


def test_chat_turns_keep_history(service, parts):
    parts["llm"].chat_replies = [
        ChatTurn("Nothing is due.", [], "end_turn", [{"type": "text", "text": "Nothing."}]),
        ChatTurn("Still nothing.", [], "end_turn", [{"type": "text", "text": "Still."}]),
    ]
    chat = service.new_chat(redact=True)
    assert service.chat_turn(chat, "What's due?").text == "Nothing is due."
    assert service.chat_turn(chat, "And next week?").text == "Still nothing."
    roles = [m["role"] for m in parts["llm"].chat_calls[1]["messages"]]
    assert roles == ["user", "assistant", "user"]
    assert chat.ctx.redact is True


# -- status and scheduler ----------------------------------------------------------------


def test_status_summary_before_anything_ran(service):
    status = service.status()
    assert [s.source for s in status.sources] == ["moodle", "moodle_ics", "gmail"]
    assert all(not s.known for s in status.sources)
    assert status.last_ingestion_at is None
    assert status.last_delivered == {"daily": None, "weekly": None}
    assert not status.scheduler_running
    assert status.needs_sign_in and status.moodle_session == "never"  # no session saved
    assert status.llm_configured and status.email_configured
    # Monday Dec 14, 12:00 Halifax: next daily is Tuesday 07:00, weekly Sunday 19:00.
    daily, weekly = status.next_runs["daily_brief"], status.next_runs["weekly_brief"]
    assert (daily.day, daily.hour, daily.minute) == (15, 7, 0)
    assert (weekly.day, weekly.hour) == (20, 19)
    assert status.next_runs["ingest"] is None


def test_status_reports_expired_session_and_delivered_brief(service, parts):
    parts["login_ok"] = False
    service.relogin()
    service.send_brief("daily")
    status = service.status()
    assert status.needs_sign_in
    assert status.last_delivered["daily"] is not None


def test_background_scheduler_runs_ingestion_and_stops(service, parts, settings):
    scheduler = service.start_scheduler(BackgroundScheduler(timezone=settings.timezone))
    try:
        assert service.start_scheduler() is scheduler  # already running: no second one
        assert parts["ingestor"].ran.wait(10), "ingestion runs once at start"
        status = service.status()
        assert status.scheduler_running
        assert set(status.next_runs) == {"ingest", "daily_brief", "weekly_brief"}
    finally:
        service.stop()
    assert not service.scheduler_running


def test_run_forever_returns_after_stop(service, parts):
    worker = threading.Thread(target=service.run_forever, kwargs={"poll_seconds": 0.05})
    worker.start()
    assert parts["ingestor"].ran.wait(10)
    service.stop()
    worker.join(10)
    assert not worker.is_alive()
    assert not service.scheduler_running


def test_capture_uses_the_browser_and_closes_it(service, parts, tmp_path, monkeypatch):
    import pingme.sources.capture as capture_mod

    seen: dict[str, Any] = {}

    def fake_capture(page, now, tz):
        seen["base"] = page.base_url
        return capture_mod.CaptureResult()

    monkeypatch.setattr(capture_mod, "capture", fake_capture)
    parts["browser"].base_url = BASE
    result, lines, folder = service.capture(tmp_path / "cap")
    assert seen["base"] == BASE
    assert folder == tmp_path / "cap"
    assert result.records == []
    assert parts["browser"].closed


def test_pause_holds_the_scheduler_until_resumed(service, settings):
    service.pause()
    scheduler = service.start_scheduler(BackgroundScheduler(timezone=settings.timezone))
    try:
        from apscheduler.schedulers.base import STATE_PAUSED, STATE_RUNNING

        assert service.paused and service.status().paused
        assert scheduler.state == STATE_PAUSED
        service.resume()
        assert scheduler.state == STATE_RUNNING and not service.status().paused
        service.pause()
        assert scheduler.state == STATE_PAUSED
    finally:
        service.stop()


def test_desktop_notifications_join_email_for_ingestion_notices(service, settings):
    from pingme.desktop.notify import DesktopIngestNotices
    from tests.fakes import RecordingNotifications

    svc = PingMeService(settings, db=service.db, clock=service.clock, sender=FakeSender())
    channels = [type(c).__name__ for c in svc.ingestor.notifier.channels]
    assert channels == ["EmailNotifier"]
    svc.set_notifications(RecordingNotifications())
    channels = svc.ingestor.notifier.channels
    assert [type(c).__name__ for c in channels] == ["EmailNotifier", "DesktopIngestNotices"]
    assert isinstance(channels[1], DesktopIngestNotices)


def test_status_lists_only_configured_sources(service, settings):
    from dataclasses import replace

    assert service.status().configured_sources == ("moodle", "moodle_ics", "gmail")
    service.settings = replace(settings, moodle_ics_url="", gmail_app_password="")
    assert service.status().configured_sources == ("moodle",)
