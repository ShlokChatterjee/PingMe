"""APScheduler jobs: ingestion on an interval, daily and weekly briefs (KTD-10, KTD-11).

Jobs are defined in code with no persistent job store. `coalesce`, one instance at a
time, and a 3 h misfire grace mean a brief missed while the machine slept still
sends once when it wakes.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import BaseScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from pingme.clock import Clock, parse_iso
from pingme.config import Settings
from pingme.delivery.email_sender import EmailSender, deliver_brief
from pingme.intelligence.brief_builder import build_brief
from pingme.intelligence.llm import LLMClient
from pingme.storage.database import Database

log = logging.getLogger(__name__)

MISFIRE_GRACE_SECONDS = 3 * 3600
JOB_DEFAULTS = {"coalesce": True, "max_instances": 1, "misfire_grace_time": MISFIRE_GRACE_SECONDS}


def needs_fresh_ingestion(db: Database, settings: Settings, clock: Clock) -> bool:
    last = db.last_ingestion_at()
    if last is None:
        return True
    age = clock.now() - parse_iso(last)
    return age > timedelta(minutes=settings.fresh_before_brief_minutes)


def run_brief_job(
    kind: str,
    db: Database,
    settings: Settings,
    clock: Clock,
    ingest: Callable[[float | None], Any] | None,
    llm: LLMClient | None,
    sender: EmailSender,
) -> tuple[int, bool]:
    """Fresh ingestion if stale (bounded), then build, send, and save. Never skips the send."""
    if ingest is not None and needs_fresh_ingestion(db, settings, clock):
        log.info("last ingestion is stale; running a bounded ingestion before the %s brief", kind)
        try:
            ingest(time.monotonic() + settings.pre_brief_budget_seconds)
        except Exception:
            log.exception("pre-brief ingestion failed; building from stored data")
    brief = build_brief(db, settings, clock, kind, llm)
    briefing_id, delivered = deliver_brief(db, sender, brief, clock, settings.timezone)
    if delivered:
        log.info("%s brief %d delivered", kind, briefing_id)
    else:
        log.error("%s brief %d could not be delivered", kind, briefing_id)
    return briefing_id, delivered


def configure_scheduler(
    scheduler: BaseScheduler,
    settings: Settings,
    ingest_job: Callable[[], Any],
    brief_job: Callable[[str], Any],
) -> BaseScheduler:
    tz = settings.timezone
    daily_hour, daily_minute = Settings.parse_hhmm(settings.daily_time)
    weekly_hour, weekly_minute = Settings.parse_hhmm(settings.weekly_time)
    scheduler.add_job(
        ingest_job,
        IntervalTrigger(hours=settings.ingest_interval_hours, timezone=tz),
        id="ingest",
        name="ingestion",
        next_run_time=_now_in(tz),  # run once at launch
        **JOB_DEFAULTS,
    )
    scheduler.add_job(
        brief_job,
        CronTrigger(hour=daily_hour, minute=daily_minute, timezone=tz),
        args=["daily"],
        id="daily_brief",
        name="daily brief",
        **JOB_DEFAULTS,
    )
    scheduler.add_job(
        brief_job,
        CronTrigger(
            day_of_week=settings.weekly_day, hour=weekly_hour, minute=weekly_minute, timezone=tz
        ),
        args=["weekly"],
        id="weekly_brief",
        name="weekly brief",
        **JOB_DEFAULTS,
    )
    return scheduler


def _now_in(tz: str):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo(tz))


def make_background_scheduler(settings: Settings) -> BackgroundScheduler:
    """Runs jobs on its own threads, so the CLI or the desktop app stays responsive."""
    return BackgroundScheduler(timezone=settings.timezone, job_defaults=JOB_DEFAULTS)
