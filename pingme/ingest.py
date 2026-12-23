"""One ingestion cycle: .ics feed, Gmail, then Moodle (F1, R7, R9).

Each source is isolated: a failure is logged to `scrape_log`, updates
`source_status`, and never stops the other sources.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from pingme.clock import Clock, iso, parse_iso
from pingme.config import Settings
from pingme.sender_list import check_new_teachers, store_teachers
from pingme.sources.errors import SessionExpiredError, SourceError
from pingme.sources.gmail_reader import ImapMailSource, MailSource
from pingme.sources.moodle_parser import MoodleScrape, is_removable
from pingme.sources.session import MoodleSessionManager, SourceTracker
from pingme.storage.change_detector import apply_batch
from pingme.storage.database import Database
from pingme.storage.models import ChangeReport, ScrapedItem, SourceStatus, Teacher

log = logging.getLogger(__name__)


class Notifier(Protocol):
    def session_expired(self, status: SourceStatus) -> None: ...

    def new_teachers(self, teachers: list[Teacher]) -> None: ...


@dataclass
class SourceResult:
    source: str
    found: int = 0
    new: int = 0
    modified: int = 0
    removed: int = 0
    error: str | None = None
    skipped: str | None = None
    complete: bool = True

    def describe(self) -> str:
        if self.skipped:
            return f"{self.source}: skipped ({self.skipped})"
        if self.error:
            return f"{self.source}: failed ({self.error})"
        text = (
            f"{self.source}: {self.found} items, {self.new} new, {self.modified} modified, "
            f"{self.removed} removed"
        )
        return text if self.complete else text + " (incomplete scrape: nothing marked removed)"


@dataclass
class IngestResult:
    results: list[SourceResult] = field(default_factory=list)

    def by_source(self, source: str) -> SourceResult | None:
        return next((r for r in self.results if r.source == source), None)


IcsFetcher = Callable[[], list[ScrapedItem]]
MoodleScraper = Callable[[datetime], MoodleScrape]


def default_ics_fetcher(settings: Settings) -> IcsFetcher:
    from pingme.sources.ics_reader import read_ics

    return lambda: read_ics(settings.moodle_ics_url, settings.timezone)


def default_moodle_scraper(settings: Settings) -> MoodleScraper:
    def scrape(now: datetime) -> MoodleScrape:
        from pingme.sources.browser import MoodleBrowser
        from pingme.sources.moodle_parser import PlaywrightMoodlePage, scrape_moodle

        with MoodleBrowser(
            settings.moodle_base_url, settings.browser_state_path, browser=settings.browser
        ) as browser:
            return scrape_moodle(PlaywrightMoodlePage(browser), now, settings.timezone)

    return scrape


class Ingestor:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        clock: Clock,
        ics_fetcher: IcsFetcher | None = None,
        mail_source: MailSource | None = None,
        moodle_scraper: MoodleScraper | None = None,
        notifier: Notifier | None = None,
    ):
        self.db = db
        self.settings = settings
        self.clock = clock
        self.ics_fetcher = ics_fetcher or default_ics_fetcher(settings)
        self.mail_source = mail_source or ImapMailSource(
            settings.gmail_address, settings.gmail_app_password
        )
        self.moodle_scraper = moodle_scraper or default_moodle_scraper(settings)
        self.notifier = notifier
        self.moodle = MoodleSessionManager(
            db, clock, notify=notifier.session_expired if notifier else None
        )
        # The interval job and a brief's pre-brief ingestion run on scheduler threads;
        # two cycles at once would race on the Gmail cursor and on inserts.
        self._lock = threading.Lock()

    def run(
        self,
        deadline: float | None = None,
        progress: Callable[[str, SourceResult | None], None] | None = None,
    ) -> IngestResult:
        """Run every source once. `deadline` is a time.monotonic() budget limit.

        Only one cycle runs at a time; a caller with a deadline waits at most until
        the deadline for a running cycle to finish, then skips. `progress` is called
        with (source, None) as each source starts and (source, result) as it ends.
        """
        timeout = -1 if deadline is None else max(0.0, deadline - time.monotonic())
        if not self._lock.acquire(timeout=timeout):
            busy = "another ingestion was still running"
            return IngestResult(
                [SourceResult(s, skipped=busy) for s in ("moodle_ics", "gmail", "moodle")]
            )
        try:
            return self._run_all(deadline, progress)
        finally:
            self._lock.release()

    def _run_all(
        self,
        deadline: float | None,
        progress: Callable[[str, SourceResult | None], None] | None = None,
    ) -> IngestResult:
        def report(source: str, outcome: SourceResult | None) -> None:
            if progress is not None:
                try:
                    progress(source, outcome)
                except Exception:  # a display problem must not stop ingestion
                    log.debug("progress callback failed", exc_info=True)

        result = IngestResult()
        for source, step in (
            ("moodle_ics", self._ingest_ics),
            ("gmail", self._ingest_gmail),
            ("moodle", self._ingest_moodle),
        ):
            if deadline is not None and time.monotonic() > deadline:
                outcome = SourceResult(source, skipped="time budget used up")
            else:
                report(source, None)
                outcome = self._run_source(source, step)
            result.results.append(outcome)
            report(source, outcome)
        return result

    def _run_source(self, source: str, step: Callable[[SourceResult], None]) -> SourceResult:
        outcome = SourceResult(source)
        log_id = self.db.start_scrape(source, iso(self.clock.now()))
        try:
            step(outcome)
        except SessionExpiredError as exc:
            outcome.error = exc.reason
            self.moodle.record_expired(exc.reason)
        except SourceError as exc:
            outcome.error = exc.reason
            SourceTracker(self.db, self.clock, source).record_failure(exc.reason)
        except Exception as exc:  # a bug in one source must not stop the others
            log.exception("unexpected error ingesting %s", source)
            outcome.error = f"unexpected error ({type(exc).__name__})"
            SourceTracker(self.db, self.clock, source).record_failure(outcome.error)
        if outcome.skipped:
            # Not an attempt: leave no scrape_log row that would look like a fresh run.
            with self.db.connect() as conn:
                conn.execute("DELETE FROM scrape_log WHERE id = ?", (log_id,))
        else:
            self.db.finish_scrape(
                log_id,
                iso(self.clock.now()),
                found=outcome.found,
                new=outcome.new,
                modified=outcome.modified,
                removed=outcome.removed,
                error=outcome.error,
            )
        level = logging.WARNING if outcome.error else logging.INFO
        log.log(level, outcome.describe())
        return outcome

    @staticmethod
    def _count(outcome: SourceResult, report: ChangeReport) -> None:
        outcome.found = report.total_scraped
        outcome.new = report.count("new")
        outcome.modified = report.count("modified")
        outcome.removed = report.count("removed")

    def _ingest_ics(self, outcome: SourceResult) -> None:
        items = self.ics_fetcher()
        self._count(outcome, apply_batch(self.db, "moodle_ics", items, True, self.clock))
        SourceTracker(self.db, self.clock, "moodle_ics").record_success()

    def _ingest_gmail(self, outcome: SourceResult) -> None:
        tracker = SourceTracker(self.db, self.clock, "gmail")
        batch = self.mail_source.fetch_since(tracker.status().cursor)
        self._count(outcome, apply_batch(self.db, "gmail", batch.items, False, self.clock))
        # The cursor advances only once the batch is stored.
        tracker.record_success(cursor=batch.cursor)

    def _session_refreshed(self, status: SourceStatus) -> bool:
        """A session file copied in after expiry (headless hosts, KTD-5) is worth a try."""
        path = self.settings.browser_state_path
        if not status.expired_at or not path.is_file():
            return False
        modified = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
        return modified > parse_iso(status.expired_at)

    def _ingest_moodle(self, outcome: SourceResult) -> None:
        status = self.moodle.status()
        if status.state == "expired" and not self._session_refreshed(status):
            if status.notified_at is None:
                # The expiry email has not gone out yet (sending failed): try again.
                self.moodle.record_expired(status.last_error or "session expired")
            outcome.skipped = "session expired; run `python -m pingme relogin`"
            return
        scrape = self.moodle_scraper(self.clock.now())
        outcome.complete = scrape.complete
        report = apply_batch(
            self.db, "moodle", scrape.items, scrape.complete, self.clock, removable=is_removable
        )
        self._count(outcome, report)
        store_teachers(self.db, scrape.teachers, self.clock)
        check_new_teachers(
            self.db, self.clock, self.notifier.new_teachers if self.notifier else None
        )
        if scrape.errors:
            log.warning("Moodle scrape incomplete: %s", "; ".join(scrape.errors))
        self.moodle.record_success()


class NotifierGroup:
    """Tells the student through every channel (email, desktop notification).

    It counts as notified when any channel worked, so a broken email setup does not
    repeat the desktop notification every cycle; it raises only if all failed.
    """

    def __init__(self, channels: list[Notifier]):
        self.channels = channels

    def session_expired(self, status: SourceStatus) -> None:
        self._each("session_expired", status)

    def new_teachers(self, teachers: list[Teacher]) -> None:
        self._each("new_teachers", teachers)

    def _each(self, method: str, *args: object) -> None:
        errors: list[Exception] = []
        for channel in self.channels:
            try:
                getattr(channel, method)(*args)
            except Exception as exc:
                log.warning(
                    "%s notice through %s failed (%s)",
                    method,
                    type(channel).__name__,
                    type(exc).__name__,
                )
                errors.append(exc)
        if errors and len(errors) == len(self.channels):
            raise errors[0]


class EmailNotifier:
    """Sends notifications through the PingMe Gmail."""

    def __init__(self, sender, settings: Settings):
        self.sender = sender
        self.settings = settings

    def session_expired(self, status: SourceStatus) -> None:
        from pingme.delivery.email_sender import session_expired_email

        # One attempt: a failure raises, and the next cycle tries again.
        self.sender.send(*session_expired_email(status, self.settings))

    def new_teachers(self, teachers: list[Teacher]) -> None:
        from pingme.delivery.email_sender import new_teacher_email

        self.sender.send(*new_teacher_email(teachers))
