from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from apscheduler.schedulers.background import BackgroundScheduler

from pingme.clock import iso
from pingme.scheduler.jobs import configure_scheduler, needs_fresh_ingestion, run_brief_job
from pingme.storage.database import Database
from tests.fakes import FailingLLM

TZ = ZoneInfo("America/Halifax")


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "t.db")
    database.initialise()
    return database


class FakeSender:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []

    def send_with_retry(self, subject, html, text):
        self.sent.append(subject)
        return self.ok


def test_scheduler_fires_daily_7am_and_sunday_7pm_local(settings):
    scheduler = BackgroundScheduler(timezone="America/Halifax")
    configure_scheduler(scheduler, settings, lambda: None, lambda kind: None)
    jobs = {j.id: j for j in scheduler.get_jobs()}
    assert set(jobs) == {"ingest", "daily_brief", "weekly_brief"}

    monday_noon = datetime(2026, 12, 14, 12, 0, tzinfo=TZ)
    daily = jobs["daily_brief"].trigger.get_next_fire_time(None, monday_noon)
    assert (daily.date().isoformat(), daily.hour, daily.minute) == ("2026-12-15", 7, 0)
    weekly = jobs["weekly_brief"].trigger.get_next_fire_time(None, monday_noon)
    assert (weekly.strftime("%a"), weekly.hour, weekly.minute) == ("Sun", 19, 0)
    assert weekly.date().isoformat() == "2026-12-20"

    # Across the March DST switch the brief still fires at 07:00 local.
    spring = jobs["daily_brief"].trigger.get_next_fire_time(
        None, datetime(2026, 3, 7, 12, tzinfo=TZ)
    )
    assert spring.hour == 7 and spring.utcoffset().total_seconds() == -3 * 3600

    for job in jobs.values():
        assert job.coalesce is True and job.max_instances == 1
        assert job.misfire_grace_time == 3 * 3600
    assert jobs["ingest"].trigger.interval.total_seconds() == 3 * 3600


def test_brief_job_with_stale_ingestion_runs_bounded_ingestion_first(db, settings, clock):
    calls = []
    sender = FakeSender()
    run_brief_job("daily", db, settings, clock, calls.append, None, sender)
    assert len(calls) == 1 and isinstance(calls[0], float)  # a monotonic deadline
    assert len(sender.sent) == 1


def test_brief_job_skips_ingestion_when_recent(db, settings, clock):
    log_id = db.start_scrape("gmail", iso(clock.now()))
    db.finish_scrape(log_id, iso(clock.now()))
    assert needs_fresh_ingestion(db, settings, clock) is False
    calls = []
    run_brief_job("daily", db, settings, clock, calls.append, None, FakeSender())
    assert calls == []


def test_brief_sends_even_when_ingestion_and_llm_fail(db, settings, clock):
    def broken_ingest(deadline):
        raise RuntimeError("everything is down")

    sender = FakeSender()
    briefing_id, delivered = run_brief_job(
        "weekly", db, settings, clock, broken_ingest, FailingLLM(), sender
    )
    assert delivered is True
    assert db.get_briefing(briefing_id)["delivered_at"] is not None
    assert "Weekly brief" in sender.sent[0]


def test_undelivered_brief_not_marked(db, settings, clock):
    briefing_id, delivered = run_brief_job(
        "daily", db, settings, clock, None, None, FakeSender(ok=False)
    )
    assert delivered is False
    assert db.get_briefing(briefing_id)["delivered_at"] is None


def test_brief_without_email_is_saved_not_sent_and_delivered_by_notification(db, settings, clock):
    from dataclasses import replace

    no_email = replace(settings, gmail_app_password="")
    sender, seen = FakeSender(), []
    briefing_id, delivered = run_brief_job(
        "daily", db, no_email, clock, None, None, sender, notify=lambda b, e: seen.append(e) or True
    )
    assert sender.sent == []  # no attempt, so no retries and no wait
    assert seen == ["off"] and delivered is True
    assert db.get_briefing(briefing_id)["delivered_at"] is not None

    # No notification either: saved, but not delivered.
    briefing_id, delivered = run_brief_job("daily", db, no_email, clock, None, None, sender)
    assert delivered is False and db.get_briefing(briefing_id)["delivered_at"] is None


def test_every_emailed_brief_is_also_notified(db, settings, clock):
    seen = []
    _, delivered = run_brief_job(
        "weekly",
        db,
        settings,
        clock,
        None,
        None,
        FakeSender(),
        lambda b, e: seen.append((b.type, e)),
    )
    _, failed = run_brief_job(
        "daily",
        db,
        settings,
        clock,
        None,
        None,
        FakeSender(ok=False),
        lambda b, e: seen.append((b.type, e)),
    )
    assert seen == [("weekly", "sent"), ("daily", "failed")]
    assert delivered is True and failed is False  # a notification does not replace email


def test_a_broken_notification_never_stops_the_brief(db, settings, clock):
    def broken(brief, email):
        raise OSError("toast service down")

    sender = FakeSender()
    _, delivered = run_brief_job("daily", db, settings, clock, None, None, sender, broken)
    assert delivered is True and len(sender.sent) == 1


def test_ingestion_runs_at_launch_but_not_after_a_settings_reload(settings):
    first_runs = {}
    for ingest_now in (True, False):
        scheduler = BackgroundScheduler(timezone="America/Halifax")
        configure_scheduler(
            scheduler, settings, lambda: None, lambda kind: None, ingest_now=ingest_now
        )
        scheduler.start(paused=True)
        first_runs[ingest_now] = scheduler.get_job("ingest").next_run_time
        scheduler.shutdown(wait=False)
    # At launch it runs straight away; after a reload, one interval later.
    gap = first_runs[False] - first_runs[True]
    assert abs(gap.total_seconds() - 3 * 3600) < 60
