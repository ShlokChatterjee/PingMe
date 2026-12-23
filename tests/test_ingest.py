from __future__ import annotations

import os
import time

import pytest

from pingme.ingest import Ingestor
from pingme.sources.errors import AuthError, SessionExpiredError, SourceError
from pingme.sources.gmail_reader import MailBatch
from pingme.sources.moodle_parser import MoodleScrape
from pingme.storage.database import Database
from pingme.storage.models import ScrapedItem, SourceStatus, Teacher


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "t.db")
    database.initialise()
    return database


def ics_items():
    return [
        ScrapedItem(
            "moodle_ics",
            "assignment",
            "1@m",
            "A3",
            course="CS 2910",
            due_date="2026-12-19T03:59:00Z",
            link_key="1",
        )
    ]


def email(n):
    return ScrapedItem("gmail", "email", f"<{n}@upei.ca>", f"Subject {n}", sender="p@upei.ca")


class FakeMail:
    def __init__(self, error=None):
        self.error = error
        self.cursors = []

    def fetch_since(self, cursor):
        self.cursors.append(cursor)
        if self.error:
            raise self.error
        return MailBatch([email(1)], cursor="7:10")


class Notices:
    def __init__(self):
        self.expired, self.teachers = [], []

    def session_expired(self, status):
        self.expired.append(status)

    def new_teachers(self, teachers):
        self.teachers.append(teachers)


def scrape_ok(now):
    return MoodleScrape(
        items=[
            ScrapedItem(
                "moodle",
                "assignment",
                "assign:1",
                "A3",
                course="CS 2910",
                due_date="2026-12-19T03:59:00Z",
                status="pending",
                link_key="1",
            )
        ],
        teachers={"CS 2910": [Teacher("CS 2910", "Alan Turing", "aturing@upei.ca")]},
        complete=True,
    )


def make(db, settings, clock, ics=ics_items, mail=None, moodle=scrape_ok, notices=None):
    return Ingestor(
        db,
        settings,
        clock,
        ics_fetcher=ics,
        mail_source=mail or FakeMail(),
        moodle_scraper=moodle,
        notifier=notices,
    )


def test_full_cycle_ingests_every_source(db, settings, clock):
    notices = Notices()
    result = make(db, settings, clock, notices=notices).run()
    assert [r.source for r in result.results] == ["moodle_ics", "gmail", "moodle"]
    assert all(r.error is None for r in result.results)
    assert result.by_source("moodle").new == 1
    assert db.get_source_status("gmail").cursor == "7:10"
    assert db.get_source_status("moodle").state == "valid"
    assert len(notices.teachers) == 1  # first teacher list: not yet in the Outlook rule
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM scrape_log WHERE finished_at IS NOT NULL"
            ).fetchone()[0]
            == 3
        )


def test_ae2_expired_moodle_still_ingests_ics_and_gmail(db, settings, clock):
    notices = Notices()

    def expired(now):
        raise SessionExpiredError("the saved Moodle session redirected to a login page")

    result = make(db, settings, clock, moodle=expired, notices=notices).run()
    assert result.by_source("moodle_ics").error is None
    assert result.by_source("gmail").new == 1
    assert db.get_source_status("moodle").state == "expired"
    assert len(notices.expired) == 1

    clock.advance(hours=3)
    calls = []
    second = make(db, settings, clock, moodle=lambda now: calls.append(now), notices=notices).run()
    assert second.by_source("moodle").skipped
    assert calls == []  # R7: no scraping while expired
    assert len(notices.expired) == 1


def test_copied_session_file_retries_moodle(db, settings, clock):
    db.save_source_status(SourceStatus("moodle", "expired", expired_at="2026-12-14T15:00:00+00:00"))
    settings.browser_state_path.parent.mkdir(parents=True)
    settings.browser_state_path.write_text("{}")
    stamp = time.time()
    os.utime(settings.browser_state_path, (stamp, stamp))  # newer than expired_at
    result = make(db, settings, clock).run()
    assert result.by_source("moodle").new == 1
    assert db.get_source_status("moodle").state == "valid"


def test_gmail_error_does_not_block_moodle(db, settings, clock):
    mail = FakeMail(AuthError("gmail", "Gmail rejected the app password"))
    result = make(db, settings, clock, mail=mail).run()
    assert result.by_source("gmail").error == "Gmail rejected the app password"
    assert result.by_source("moodle").new == 1
    assert db.get_source_status("gmail").cursor is None


def test_every_source_failing_is_recorded(db, settings, clock):
    def ics_fail():
        raise SourceError("moodle_ics", "the calendar feed timed out")

    def moodle_bug(now):
        raise KeyError("boom")

    mail = FakeMail(SourceError("gmail", "could not reach Gmail (OSError)"))
    result = make(db, settings, clock, ics=ics_fail, mail=mail, moodle=moodle_bug).run()
    assert all(r.error for r in result.results)
    assert result.by_source("moodle").error == "unexpected error (KeyError)"
    with db.connect() as conn:
        errors = conn.execute("SELECT error FROM scrape_log ORDER BY id").fetchall()
    assert all(r[0] for r in errors)


def test_incomplete_moodle_scrape_marks_nothing_removed(db, settings, clock):
    make(db, settings, clock).run()
    result = make(
        db, settings, clock, moodle=lambda now: MoodleScrape(items=[], teachers={}, complete=False)
    ).run()
    assert result.by_source("moodle").removed == 0
    assert "incomplete" in result.by_source("moodle").describe()


def test_budget_skips_remaining_sources(db, settings, clock):
    result = make(db, settings, clock).run(deadline=time.monotonic() - 1)
    assert all(r.skipped for r in result.results)
    assert db.last_ingestion_at() is None


def test_failed_expiry_notice_is_retried_while_skipping(db, settings, clock):
    class FlakyNotices(Notices):
        fail = True

        def session_expired(self, status):
            if self.fail:
                raise OSError("smtp down")
            super().session_expired(status)

    def expired(now):
        raise SessionExpiredError("redirected to a login page")

    notices = FlakyNotices()
    make(db, settings, clock, moodle=expired, notices=notices).run()
    assert db.get_source_status("moodle").notified_at is None

    notices.fail = False
    clock.advance(hours=3)
    second = make(db, settings, clock, moodle=expired, notices=notices).run()
    assert second.by_source("moodle").skipped
    assert len(notices.expired) == 1
    assert db.get_source_status("moodle").notified_at is not None

    clock.advance(hours=3)
    make(db, settings, clock, moodle=expired, notices=notices).run()
    assert len(notices.expired) == 1  # still once per expiry


def test_overlapping_runs_do_not_ingest_twice(db, settings, clock):
    import threading

    started, release = threading.Event(), threading.Event()

    def slow_ics():
        started.set()
        release.wait(5)
        return ics_items()

    ingestor = make(db, settings, clock, ics=slow_ics)
    worker = threading.Thread(target=ingestor.run)
    worker.start()
    assert started.wait(5)
    busy = ingestor.run(deadline=time.monotonic() + 0.05)
    release.set()
    worker.join(5)
    assert all(r.skipped == "another ingestion was still running" for r in busy.results)
    assert db.get_source_status("gmail").cursor == "7:10"


def test_progress_reports_each_source_start_and_end(db, settings, clock):
    mail = FakeMail(AuthError("gmail", "Gmail rejected the app password"))
    events = []
    result = make(db, settings, clock, mail=mail).run(
        progress=lambda source, outcome: events.append((source, outcome))
    )
    assert [(s, o is None) for s, o in events] == [
        ("moodle_ics", True),
        ("moodle_ics", False),
        ("gmail", True),
        ("gmail", False),
        ("moodle", True),
        ("moodle", False),
    ]
    assert events[3][1].error == "Gmail rejected the app password"
    assert [o for _, o in events if o is not None] == result.results


def test_progress_reports_skipped_sources_and_survives_a_broken_callback(db, settings, clock):
    events = []
    make(db, settings, clock).run(
        deadline=time.monotonic() - 1, progress=lambda s, o: events.append(o.skipped)
    )
    assert events == ["time budget used up"] * 3

    def broken(source, outcome):
        raise RuntimeError("display gone")

    assert make(db, settings, clock).run(progress=broken).by_source("moodle").new == 1


def test_notifier_group_counts_any_channel_that_worked():
    from pingme.ingest import NotifierGroup
    from pingme.storage.models import Teacher

    class Channel:
        def __init__(self, fail=False):
            self.fail, self.calls = fail, []

        def session_expired(self, status):
            self.calls.append("expired")
            if self.fail:
                raise OSError("down")

        def new_teachers(self, teachers):
            self.calls.append(len(teachers))
            if self.fail:
                raise OSError("down")

    email, desktop = Channel(fail=True), Channel()
    group = NotifierGroup([email, desktop])
    group.session_expired(SourceStatus("moodle", state="expired"))  # does not raise
    group.new_teachers([Teacher("CS 2910", "Grace Hopper")])
    assert email.calls == desktop.calls == ["expired", 1]

    with pytest.raises(OSError):
        NotifierGroup([Channel(fail=True), Channel(fail=True)]).session_expired(None)
