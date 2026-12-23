"""PingMeService: every operation PingMe offers, for the CLI and the desktop app.

The service owns the settings, the database, the LLM client, the email sender, the
ingestor, and a background scheduler. Front ends only collect input and show results;
none of them holds business logic. Nothing here prompts or prints: interactive steps
(such as confirming grade weights) are split into separate calls.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from pingme.clock import Clock, SystemClock
from pingme.config import (
    ConfigError,
    Settings,
    read_settings_json,
    update_settings_json,
    write_settings_json,
)
from pingme.keychain import KEYCHAIN_VARS, delete_secret, set_secret
from pingme.paths import SETTINGS_FILE
from pingme.storage.database import Database
from pingme.storage.models import SOURCES, Briefing, SourceStatus

log = logging.getLogger(__name__)

# (base_url, output path, browser preference) -> True once a logged-in page was saved
LoginFlow = Callable[[str, Path, str], bool]

# Everything PingMe writes in its data folder. Delete-all removes only these, so a
# --data-dir that also holds other files keeps them.
DATA_ENTRIES = (
    "pingme.db",
    "pingme.db-wal",
    "pingme.db-shm",
    "pingme.db-journal",
    SETTINGS_FILE,
    SETTINGS_FILE + ".tmp",
    "browser_state",
    "outlines",
    "captures",
)
# Left out of exports: the saved Moodle session is a live credential.
EXPORT_EXCLUDED = ("browser_state",)


def open_link(url: str) -> None:
    """Open a web page in the system browser (not in the app window)."""
    import webbrowser

    webbrowser.open(url)


def open_folder(path: Path) -> None:
    """Show a folder in the system file manager."""
    if sys.platform == "win32":
        os.startfile(path)  # noqa: S606 - a local folder chosen by PingMe
    elif sys.platform == "darwin":
        subprocess.run(["open", str(path)], check=False)
    else:
        subprocess.run(["xdg-open", str(path)], check=False)


# -- results -----------------------------------------------------------------------


@dataclass
class OutlineLookup:
    """Files on a course page that could be its outline."""

    course: str
    candidates: list[Any] = field(default_factory=list)  # OutlineCandidate
    # False when no file is named like an outline and these are all the course's files.
    named_like_outline: bool = True
    # Why the course page could not be read; the caller asks for a file instead.
    problem: str | None = None


@dataclass
class GradeProposal:
    """A proposed grade breakdown waiting for the student's confirmation."""

    course: str
    proposal: Any  # grade_weights.Proposal; edit with edit_grades()
    source_name: str
    contacts_saved: int = 0  # new or changed teacher addresses (saved right away)
    has_assignments: bool = True

    @property
    def skip_reason(self) -> str | None:
        """Why this proposal cannot be saved at all, or None when it can."""
        if not self.proposal.components:
            return "no grade breakdown in this file; weights skipped."
        if not self.has_assignments:
            return "no Moodle assignments to weight; breakdown not saved."
        return None

    @property
    def problem(self) -> str | None:
        """What must be edited before confirming (for example, not adding up to 100%)."""
        return self.proposal.problem


@dataclass
class BriefView:
    """A brief for the Today / This week screens.

    summary_state: "none" (no Claude key, no summary paragraph), "pending" (not
    written yet: ask brief_view(kind, summarize=True)), "ready", or "failed".
    """

    brief: Briefing
    summary_state: str


@dataclass
class StatusSummary:
    sources: list[SourceStatus]
    last_ingestion_at: str | None
    next_runs: dict[str, datetime | None]  # "ingest", "daily_brief", "weekly_brief"
    last_delivered: dict[str, str | None]  # "daily", "weekly" -> delivered_at
    pending_new_teachers: list[str]  # "Name (COURSE)"
    scheduler_running: bool
    llm_configured: bool
    email_configured: bool
    moodle_session_saved: bool = False
    log_folder: Path | None = None
    paused: bool = False
    # Sources that have what they need to run (a calendar URL, a Gmail login).
    configured_sources: tuple[str, ...] = SOURCES

    @property
    def needs_sign_in(self) -> bool:
        if not self.moodle_session_saved:
            return True
        return any(s.source == "moodle" and s.state == "expired" for s in self.sources)

    @property
    def moodle_session(self) -> str:
        """ "signed_in", "expired", or "never" (no session saved yet)."""
        if not self.moodle_session_saved:
            return "never"
        return "expired" if self.needs_sign_in else "signed_in"


# -- the service -------------------------------------------------------------------


class PingMeService:
    def __init__(
        self,
        settings: Settings,
        db: Database | None = None,
        clock: Clock | None = None,
        llm: Any = None,
        sender: Any = None,
        ingestor: Any = None,
        login_flow: LoginFlow | None = None,
        browser_factory: Callable[[], Any] | None = None,
        settings_loader: Callable[[], Settings] | None = None,
        opener: Callable[[Path], None] | None = None,
        link_opener: Callable[[str], None] | None = None,
    ):
        self.settings = settings
        if db is None:
            db = Database(settings.db_path)
            db.initialise()
        self.db = db
        self.clock = clock or SystemClock()
        self._llm = llm
        self._sender = sender
        self._ingestor = ingestor
        self._login_flow = login_flow
        self._browser_factory = browser_factory
        self._settings_loader = settings_loader
        self._opener = opener or open_folder
        self._link_opener = link_opener or open_link
        # Desktop notifications (pingme.desktop.notify), set by the desktop app.
        self.notifications: Any = None
        self._paused = False
        # Last summary written per brief kind, keyed by the facts Claude was given, so
        # reopening Today does not ask Claude again until something changes.
        self._summaries: dict[str, tuple[str, str, list[str | None]]] = {}
        # Clients built from the settings are rebuilt when the settings change;
        # ones passed in (tests) are kept.
        given = {"_llm": llm, "_sender": sender, "_ingestor": ingestor}
        self._rebuild = [name for name, value in given.items() if value is None]
        self.deleted = False
        self._browser: Any = None
        self._scheduler: Any = None
        self._stop = threading.Event()

    # -- collaborators, created on first use --------------------------------------

    @property
    def llm(self) -> Any:
        """The Claude client, or None when no API key is configured."""
        if self._llm is None and self.settings.llm_api_key:
            from pingme.intelligence.llm import AnthropicLLM

            self._llm = AnthropicLLM(
                self.settings.llm_api_key, timeout=self.settings.llm_timeout_seconds
            )
        return self._llm

    def require_llm(self) -> Any:
        llm = self.llm
        if llm is None:
            raise ConfigError("Missing required setting(s): LLM_API_KEY.")
        return llm

    @property
    def sender(self) -> Any:
        if self._sender is None:
            from pingme.delivery.email_sender import EmailSender

            self._sender = EmailSender(self.settings)
        return self._sender

    @property
    def ingestor(self) -> Any:
        """One ingestor, so its lock keeps scheduler and manual cycles from overlapping."""
        if self._ingestor is None:
            from pingme.ingest import EmailNotifier, Ingestor, NotifierGroup

            channels: list[Any] = []
            if self.settings.briefing_recipient:
                channels.append(EmailNotifier(self.sender, self.settings))
            if self.notifications is not None:
                from pingme.desktop.notify import DesktopIngestNotices

                channels.append(DesktopIngestNotices(self.notifications))
            notifier = NotifierGroup(channels) if channels else None
            self._ingestor = Ingestor(self.db, self.settings, self.clock, notifier=notifier)
        return self._ingestor

    def set_notifications(self, notifications: Any) -> None:
        """Use desktop notifications for briefs, Moodle sign-in and new teachers."""
        self.notifications = notifications
        if "_ingestor" in self._rebuild:
            self._ingestor = None  # rebuilt with the new channel

    # -- ingestion and briefs ---------------------------------------------------------

    def ingest(
        self,
        deadline: float | None = None,
        progress: Callable[[str, Any], None] | None = None,
    ) -> Any:
        """Run one ingestion cycle (IngestResult).

        `progress(source, None)` is called as each source starts and
        `progress(source, SourceResult)` as it finishes.
        """
        if progress is None:
            return self.ingestor.run(deadline)
        return self.ingestor.run(deadline, progress=progress)

    def preview_brief(self, kind: str) -> Briefing:
        """Build a brief without sending or saving it."""
        from pingme.intelligence.brief_builder import build_brief

        return build_brief(self.db, self.settings, self.clock, kind, self.llm)

    def brief_view(self, kind: str, summarize: bool = False) -> BriefView:
        """The brief as of now, from the same builder as the emailed brief.

        Without `summarize` this never calls Claude: a summary already written for
        exactly these facts is reused, otherwise the state is "pending".
        """
        import hashlib

        from pingme.intelligence.brief_builder import add_summary, assemble_brief, summary_facts

        brief, emails = assemble_brief(self.db, self.settings, self.clock, kind)
        if self.llm is None:
            return BriefView(brief, "none")
        key = hashlib.sha256(summary_facts(brief, emails).encode("utf-8")).hexdigest()
        cached = self._summaries.get(kind)
        if cached is not None and cached[0] == key:
            _, brief.summary, details = cached
            brief.summary_available = True
            for item, detail in zip(brief.email_highlights, details, strict=False):
                item.detail = detail
            return BriefView(brief, "ready")
        if not summarize:
            return BriefView(brief, "pending")
        add_summary(brief, emails, self.llm, self.settings.brief_model)
        if not brief.summary_available:
            return BriefView(brief, "failed")
        self._summaries[kind] = (
            key,
            brief.summary,
            [item.detail for item in brief.email_highlights],
        )
        return BriefView(brief, "ready")

    def item(self, item_id: int) -> Any:
        """One stored item (StoredItem) by database id, or None."""
        found = self.db.get_items_by_ids([item_id])
        return found[0] if found else None

    def item_link(self, item: Any) -> str | None:
        """The item's Moodle page, if it has one on the configured Moodle site."""
        from urllib.parse import urlparse

        url = str((item.metadata or {}).get("url") or "")
        home = urlparse(self.settings.moodle_base_url)
        target = urlparse(url)
        if target.scheme != "https" or target.netloc.lower() != home.netloc.lower():
            return None
        return url

    def open_web_page(self, url: str) -> None:
        """Open a page in the system browser (the update banner's Release page)."""
        self._link_opener(url)

    def open_item_link(self, item_id: int) -> bool:
        """Open the item's Moodle page in the system browser. False if it has none."""
        item = self.item(item_id)
        url = self.item_link(item) if item is not None else None
        if url is None:
            return False
        self._link_opener(url)
        return True

    def send_brief(self, kind: str) -> tuple[int, bool]:
        """Fresh ingestion if stale, then build, send, and record. Returns (id, delivered)."""
        from pingme.scheduler.jobs import run_brief_job

        return run_brief_job(
            kind,
            self.db,
            self.settings,
            self.clock,
            lambda deadline: self.ingest(deadline),
            self.llm,
            self.sender,
            notify=self._brief_notice if self.notifications is not None else None,
        )

    def _brief_notice(self, brief: Briefing, email: str) -> bool:
        from pingme.desktop.notify import brief_notice

        self.notifications.notify(brief_notice(brief, email))
        return True

    # -- Moodle session ---------------------------------------------------------------

    def relogin(self, output: Path | None = None) -> bool:
        """Open the sign-in window; True once the session is saved."""
        from pingme.sources.session import MoodleSessionManager

        flow = self._login_flow
        if flow is None:
            from pingme.sources.browser import interactive_login

            def flow(base_url: str, path: Path, browser: str) -> bool:
                return interactive_login(base_url, path, browser_preference=browser)

        target = output or self.settings.browser_state_path
        manager = MoodleSessionManager(self.db, self.clock)
        return manager.relogin(
            lambda: flow(self.settings.moodle_base_url, target, self.settings.browser)
        )

    def _open_browser(self) -> Any:
        if self._browser is None:
            if self._browser_factory is not None:
                self._browser = self._browser_factory()
            else:
                from pingme.sources.browser import MoodleBrowser

                self._browser = MoodleBrowser(
                    self.settings.moodle_base_url,
                    self.settings.browser_state_path,
                    browser=self.settings.browser,
                ).__enter__()
        return self._browser

    def close_browser(self) -> None:
        if self._browser is not None:
            browser, self._browser = self._browser, None
            browser.close()

    def capture(self, out_dir: Path | None = None) -> tuple[Any, list[str], Path]:
        """Save scrubbed Moodle pages. Returns (CaptureResult, report lines, folder)."""
        from pingme.sources.capture import capture, write_capture
        from pingme.sources.moodle_parser import PlaywrightMoodlePage

        now = self.clock.now()
        stamp = now.astimezone().strftime("%Y%m%d-%H%M%S")
        folder = out_dir or self.settings.data_dir / "captures" / stamp
        from pingme.sources.capture import capture_calendar_export

        try:
            browser = self._open_browser()
            result = capture(PlaywrightMoodlePage(browser), now, self.settings.timezone)
            capture_calendar_export(result, browser)
        finally:
            self.close_browser()
        return result, write_capture(result, folder), folder

    # -- senders and allowlist ----------------------------------------------------

    def senders(self, mark_printed: bool = True) -> Any:
        """The Outlook rule's sender list (SenderList).

        With `mark_printed`, the student has now seen every address, so pending
        new-teacher warnings clear.
        """
        from pingme import sender_list as sl

        senders = sl.build_sender_list(self.db)
        if mark_printed and senders.addresses:
            sl.mark_printed(self.db)
        return senders

    def allowlist(self) -> list[tuple[str, str | None]]:
        from pingme.sender_list import allowlist_entries

        return allowlist_entries(self.db)

    def allowlist_add(self, pattern: str, label: str | None = None) -> str:
        """Add an address or domain; ValueError when it is neither."""
        from pingme.sender_list import allowlist_add

        return allowlist_add(self.db, pattern, label)

    def allowlist_remove(self, pattern: str) -> bool:
        from pingme.sender_list import allowlist_remove

        return allowlist_remove(self.db, pattern)

    # -- grade weights, one step at a time ------------------------------------------

    def grade_weights(self) -> list[dict]:
        from pingme.intelligence.grade_weights import stored_weights

        return stored_weights(self.db)

    def grade_courses(self, only: str | None = None) -> list[str]:
        """Courses to import: every course with Moodle data, or just `only`."""
        courses = sorted({i.course for i in self.db.items(source="moodle") if i.course})
        if only:
            courses = [c for c in courses if c.lower() == only.lower()] or [only]
        return courses

    def find_outlines(self, course: str) -> OutlineLookup:
        """Read the course page for files that look like its outline."""
        from pingme.sources import outline_fetcher as of

        course_id = next(
            (
                i.metadata.get("course_id")
                for i in self.db.items(source="moodle")
                if i.course == course and i.metadata.get("course_id")
            ),
            None,
        )
        if course_id is None:
            problem = "course id unknown; rerun ingestion or use --file."
            return OutlineLookup(course, problem=problem)
        base = self.settings.moodle_base_url
        browser = self._open_browser()
        browser.goto(f"{base}/course/view.php?id={course_id}")
        html = browser.page.content()
        candidates = of.find_outline_candidates(html, base)
        if candidates:
            return OutlineLookup(course, candidates)
        return OutlineLookup(course, of.course_files(html, base), named_like_outline=False)

    def download_outline(self, course: str, candidate: Any) -> Path:
        from pingme.sources import outline_fetcher as of

        dest = self.settings.outlines_dir / of.safe_filename(course)
        return of.download_outline(self._open_browser(), candidate, dest)

    def propose_grades(self, course: str, path: Path, llm: Any = None) -> GradeProposal:
        """Read an outline and propose a breakdown. Teacher contacts are saved now.

        Raises GradeImportError when the model's answer cannot be used.
        """
        from pingme.intelligence import grade_weights as gw
        from pingme.sender_list import store_outline_contacts
        from pingme.sources.outline_fetcher import extract_text

        assignments = [
            i
            for i in self.db.items(source="moodle")
            if i.item_type == "assignment" and i.course == course
        ]
        text = extract_text(Path(path))
        proposal = gw.propose_weights(
            llm or self.require_llm(), self.settings.grade_model, course, text, assignments
        )
        saved = 0
        if proposal.contacts:
            saved = len(store_outline_contacts(self.db, course, proposal.contacts, self.clock))
        return GradeProposal(
            course, proposal, Path(path).name, saved, has_assignments=bool(assignments)
        )

    def edit_grades(self, proposal: GradeProposal, percents: Mapping[str, float]) -> None:
        """Set component percentages by name; 0 removes a component."""
        p = proposal.proposal
        for comp in p.components:
            if comp.name in percents:
                comp.weight = float(percents[comp.name]) / 100.0
        p.components = [c for c in p.components if c.weight > 0]
        names = {c.name for c in p.components}
        p.assignments = {i: v for i, v in p.assignments.items() if v[0] in names}
        p.recompute_shares()

    def confirm_grades(self, proposal: GradeProposal) -> None:
        """Save a confirmed breakdown. Raises GradeImportError if it cannot be saved."""
        from pingme.intelligence import grade_weights as gw

        if proposal.skip_reason:
            raise gw.GradeImportError(f"{proposal.course}: {proposal.skip_reason}")
        semester = gw.current_semester(self.clock.now(), self.settings.timezone)
        gw.save_weights(self.db, proposal.proposal, semester, self.clock)

    # -- chat -----------------------------------------------------------------------

    def new_chat(self, redact: bool = False) -> Any:
        """A conversation (ChatAgent) that keeps its own history."""
        from pingme.intelligence.chat_agent import ChatAgent

        return ChatAgent(self.db, self.settings, self.clock, self.require_llm(), redact=redact)

    def chat_turn(self, chat: Any, question: str) -> Any:
        """Answer one question in a conversation (ChatAnswer). Raises LLMError."""
        return chat.ask(question)

    # -- status -----------------------------------------------------------------------

    def status(self) -> StatusSummary:
        from pingme.delivery.email_sender import email_configured
        from pingme.sender_list import pending_new_teachers

        s = self.settings
        configured = ["moodle"]
        if s.moodle_ics_url:
            configured.append("moodle_ics")
        if s.gmail_address and s.gmail_app_password:
            configured.append("gmail")
        last = {}
        for kind in ("daily", "weekly"):
            row = self.db.last_delivered_briefing(kind)
            last[kind] = row["delivered_at"] if row is not None else None
        return StatusSummary(
            sources=[self.db.get_source_status(s) for s in SOURCES],
            last_ingestion_at=self.db.last_ingestion_at(),
            next_runs=self.next_runs(),
            last_delivered=last,
            pending_new_teachers=[f"{t.name} ({t.course})" for t in pending_new_teachers(self.db)],
            scheduler_running=self.scheduler_running,
            llm_configured=bool(self.settings.llm_api_key),
            email_configured=email_configured(s),
            moodle_session_saved=s.browser_state_path.is_file(),
            log_folder=self.log_folder,
            paused=self._paused,
            configured_sources=tuple(c for c in SOURCES if c in configured),
        )

    def next_runs(self) -> dict[str, datetime | None]:
        """When each job runs next: from the scheduler if running, else from the settings."""
        if self._scheduler is not None and self._scheduler.running:
            return {job.id: job.next_run_time for job in self._scheduler.get_jobs()}
        from apscheduler.triggers.cron import CronTrigger

        s = self.settings
        now = self.clock.now()
        daily_h, daily_m = Settings.parse_hhmm(s.daily_time)
        weekly_h, weekly_m = Settings.parse_hhmm(s.weekly_time)
        daily = CronTrigger(hour=daily_h, minute=daily_m, timezone=s.timezone)
        weekly = CronTrigger(
            day_of_week=s.weekly_day, hour=weekly_h, minute=weekly_m, timezone=s.timezone
        )
        return {
            "ingest": None,
            "daily_brief": daily.get_next_fire_time(None, now),
            "weekly_brief": weekly.get_next_fire_time(None, now),
        }

    # -- first-run setup ----------------------------------------------------------------

    def setup_needed(self) -> bool:
        """True before the setup wizard has finished (no settings yet, or mid-wizard)."""
        path = self.settings_file
        if not path.is_file():
            return True
        setup = read_settings_json(path).get("setup")
        return isinstance(setup, dict) and bool(setup.get("in_progress"))

    def begin_setup(self) -> None:
        """Mark the wizard as started, so a restart mid-way returns to it."""
        update_settings_json(self.settings_file, {("setup", "in_progress"): True})

    def finish_setup(self) -> None:
        from pingme.clock import iso

        update_settings_json(
            self.settings_file,
            {("setup", "in_progress"): None, ("setup", "completed_at"): iso(self.clock.now())},
        )

    def detect_courses(self) -> list[tuple[str, str]]:
        """(short name, full name) of each current course, read with the saved session."""
        from pingme.sources.moodle_parser import PlaywrightMoodlePage, list_courses

        try:
            courses = list_courses(PlaywrightMoodlePage(self._open_browser()))
        finally:
            self.close_browser()
        return [(c.shortname, c.fullname) for c in courses]

    def connect_calendar(self) -> None:
        """Generate the calendar feed address from the session and store it as a secret."""
        from pingme.sources.calendar_export import export_calendar

        try:
            export = export_calendar(self._open_browser())
        finally:
            self.close_browser()
        self.set_secret("MOODLE_ICS_URL", export.url)

    def send_test_email(self) -> str:
        """Send a short test message to the brief recipient; returns the address.

        Raises SourceError with a readable reason (never the password).
        """
        import smtplib

        from pingme.sources.errors import SourceError

        s = self.settings
        missing = [
            label
            for label, value in (
                ("the PingMe Gmail address", s.gmail_address),
                ("the Gmail app password", s.gmail_app_password),
                ("where to send briefs", s.briefing_recipient),
            )
            if not value
        ]
        if missing:
            listed = ", ".join(missing[:-1]) + " and " if len(missing) > 1 else ""
            raise SourceError("email", "first fill in " + listed + missing[-1])
        text = (
            "This is a test from PingMe. Your daily brief will arrive at this address "
            f"at {s.daily_time} and your weekly brief on {s.weekly_day} at {s.weekly_time}."
        )
        html = f"<p>{text}</p>"
        try:
            self.sender.send("PingMe test email", html, text)
        except smtplib.SMTPAuthenticationError:
            raise SourceError(
                "email", "Gmail refused the address or app password; check both"
            ) from None
        except (smtplib.SMTPException, OSError) as exc:
            raise SourceError("email", f"could not send ({type(exc).__name__})") from None
        return s.briefing_recipient

    @staticmethod
    def system_timezone(fallback: str = "America/Halifax") -> str:
        """The computer's IANA time zone, or `fallback` if it cannot be read."""
        from zoneinfo import ZoneInfo

        try:
            import tzlocal

            name = tzlocal.get_localzone_name()
            ZoneInfo(name)
            return name
        except Exception:
            return fallback

    # -- settings and data ---------------------------------------------------------------

    def secret_status(self) -> dict[str, bool]:
        """Which secrets are set. Never the values."""
        return {name: bool(getattr(self.settings, name.lower())) for name in KEYCHAIN_VARS}

    @property
    def settings_file(self) -> Path:
        return self.settings.data_dir / SETTINGS_FILE

    def reload_settings(self) -> Settings:
        """Load the settings again and rebuild what depends on them."""
        if self._settings_loader is None:
            raise ConfigError("PingMe was started without a way to reload its settings.")
        new = self._settings_loader()
        running = self.scheduler_running
        if running:
            self._scheduler.shutdown(wait=True)
            self._scheduler = None
        self.settings = new
        for name in self._rebuild:
            setattr(self, name, None)
        if running:
            self.start_scheduler(ingest_now=False)
        return new

    def update_settings(self, changes: Mapping[tuple[str, ...], Any]) -> Settings:
        """Write changes to settings.json and apply them; invalid changes are rolled back.

        Keys are settings.json paths such as ("briefs", "daily_time"); None removes a value.
        """
        path = self.settings_file
        existed = path.is_file()
        before = read_settings_json(path)
        update_settings_json(path, changes)
        try:
            return self.reload_settings()
        except ConfigError:
            if existed:
                write_settings_json(path, before)
            else:
                path.unlink(missing_ok=True)
            raise

    def set_secret(self, name: str, value: str) -> None:
        """Store a secret in the OS keychain and apply it."""
        set_secret(name, value)
        if self._settings_loader is not None:
            self.reload_settings()

    def clear_secret(self, name: str) -> bool:
        removed = delete_secret(name)
        if self._settings_loader is not None:
            self.reload_settings()
        return removed

    @property
    def log_folder(self) -> Path:
        log_file = self.settings.log_file
        return log_file.parent if log_file is not None else self.settings.data_dir

    def open_log_folder(self) -> Path:
        folder = self.log_folder
        folder.mkdir(parents=True, exist_ok=True)
        self._opener(folder)
        return folder

    def open_folder(self, folder: Path) -> None:
        self._opener(folder)

    def export_data(self, dest_dir: Path | None = None) -> Path:
        """Zip the data folder (without the Moodle session) and return the zip's path.

        The database is copied with SQLite's backup API, so a live database exports
        consistently.
        """
        if dest_dir is None:
            import platformdirs

            dest_dir = Path(platformdirs.user_downloads_dir())
        dest_dir.mkdir(parents=True, exist_ok=True)
        stamp = to_local_stamp(self.clock.now(), self.settings.timezone)
        target = dest_dir / f"pingme-export-{stamp}.zip"
        root = self.settings.data_dir
        with (
            tempfile.TemporaryDirectory() as tmp,
            zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive,
        ):
            if self.settings.db_path.is_file():
                copy = Path(tmp) / "pingme.db"
                with sqlite3.connect(self.settings.db_path) as src, sqlite3.connect(copy) as dst:
                    src.backup(dst)
                src.close()
                dst.close()
                archive.write(copy, "pingme.db")
            for path in sorted(root.rglob("*")) if root.is_dir() else []:
                relative = path.relative_to(root)
                if (
                    not path.is_file()
                    or path.resolve() == target.resolve()
                    or relative.parts[0] in EXPORT_EXCLUDED
                    or relative.name.startswith("pingme.db")
                ):
                    continue
                archive.write(path, relative.as_posix())
        return target

    def delete_all_data(self) -> list[str]:
        """Remove PingMe's files, its keychain secrets, and stop everything.

        Only PingMe's own entries in the data folder are removed. Returns what went.
        After this the service is unusable; the app closes.
        """
        from pingme.logging_setup import close_file_logs

        root = self.settings.data_dir.resolve()
        if root == Path.home().resolve() or root == Path(root.anchor):
            raise ConfigError(f"Refusing to delete from {root}: not a PingMe data folder.")
        self.stop()
        close_file_logs(root)
        removed: list[str] = []
        for name in KEYCHAIN_VARS:
            if delete_secret(name):
                removed.append(f"{name} (keychain)")
        log_names = {self.settings.log_file.name} if self.settings.log_file else set()
        for path in sorted(root.iterdir()) if root.is_dir() else []:
            is_log = any(path.name.startswith(n) for n in log_names)
            if path.name not in DATA_ENTRIES and not is_log:
                continue
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            removed.append(path.name)
        if root.is_dir() and not any(root.iterdir()):
            root.rmdir()
        self.deleted = True
        log.info("deleted all PingMe data: %s", ", ".join(removed) or "nothing")
        return removed

    # -- background scheduler ---------------------------------------------------------

    @property
    def scheduler_running(self) -> bool:
        return self._scheduler is not None and self._scheduler.running

    def start_scheduler(self, scheduler: Any = None, ingest_now: bool = True) -> Any:
        """Start ingestion and briefs in the background; returns the scheduler.

        `ingest_now` runs one ingestion straight away (at launch, not on a reload).
        """
        from pingme.scheduler.jobs import configure_scheduler, make_background_scheduler

        if self.scheduler_running:
            return self._scheduler
        self._stop.clear()
        self._scheduler = configure_scheduler(
            scheduler or make_background_scheduler(self.settings),
            self.settings,
            self._ingest_job,
            self._brief_job,
            ingest_now=ingest_now,
        )
        if self._paused:
            self._scheduler.start(paused=True)
        else:
            self._scheduler.start()
        s = self.settings
        log.info(
            "PingMe running: ingestion every %s h, daily brief %s, weekly brief %s %s (%s)",
            s.ingest_interval_hours,
            s.daily_time,
            s.weekly_day,
            s.weekly_time,
            s.timezone,
        )
        return self._scheduler

    @property
    def paused(self) -> bool:
        return self._paused

    def pause(self) -> None:
        """Stop checking and sending briefs until resume() (briefs sent by hand still go)."""
        self._paused = True
        if self.scheduler_running:
            self._scheduler.pause()
        log.info("paused: no checks or scheduled briefs until resumed")

    def resume(self) -> None:
        self._paused = False
        if self.scheduler_running:
            self._scheduler.resume()
        log.info("resumed")

    def _ingest_job(self) -> None:
        self.ingest()

    def _brief_job(self, kind: str) -> None:
        self.send_brief(kind)

    def run_forever(self, poll_seconds: float = 1.0) -> None:
        """Start the scheduler and block until stop() or Ctrl+C."""
        self.start_scheduler()
        try:
            # A short wait keeps Ctrl+C responsive on Windows.
            while not self._stop.wait(poll_seconds):
                pass
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def stop(self) -> None:
        """Stop the scheduler (waiting for running jobs) and close the browser."""
        self._stop.set()
        if self._scheduler is not None and self._scheduler.running:
            self._scheduler.shutdown(wait=True)
        self.close_browser()


def to_local_stamp(now: datetime, tz: str) -> str:
    from pingme.clock import to_local

    return to_local(now, tz).strftime("%Y%m%d-%H%M%S")
