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

from pingme.clock import Clock, iso, parse_iso
from pingme.config import Settings
from pingme.delivery.email_sender import EmailSender, deliver_brief, email_configured, save_brief
from pingme.intelligence.brief_builder import build_brief
from pingme.intelligence.llm import LLMClient
from pingme.storage.database import Database
from pingme.storage.models import Briefing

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
    notify: Callable[[Briefing, str], bool] | None = None,
) -> tuple[int, bool]:
    """Fresh ingestion if stale (bounded), then build, send, and save. Never skips the send.

    `notify(brief, email)` shows a desktop notification for every brief; `email` is
    "sent", "failed", or "off" (email not set up), and it returns True if shown.
    Without email, the brief is saved, not sent, and counts as delivered once its
    notification is shown.
    """
    if ingest is not None and needs_fresh_ingestion(db, settings, clock):
        log.info("last ingestion is stale; running a bounded ingestion before the %s brief", kind)
        try:
            ingest(time.monotonic() + settings.pre_brief_budget_seconds)
        except Exception:
            log.exception("pre-brief ingestion failed; building from stored data")
    brief = build_brief(db, settings, clock, kind, llm)
    if email_configured(settings):
        briefing_id, emailed = deliver_brief(db, sender, brief, clock, settings.timezone)
        email = "sent" if emailed else "failed"
    else:
        briefing_id, emailed, email = save_brief(db, brief, settings.timezone), False, "off"
    shown = False
    if notify is not None:
        try:
            shown = bool(notify(brief, email))
        except Exception:
            log.exception("could not show the %s brief notification", kind)
    delivered = emailed
    if email == "off" and shown:
        db.mark_briefing_delivered(briefing_id, iso(clock.now()))
        delivered = True
    if email == "sent":
        log.info("%s brief %d emailed", kind, briefing_id)
    elif email == "failed":
        log.error("%s brief %d could not be emailed", kind, briefing_id)
    elif shown:
        log.info("%s brief %d shown as a notification (email is not set up)", kind, briefing_id)
    else:
        log.warning(
            "%s brief %d saved, but email is not set up and nothing showed it", kind, briefing_id
        )
    return briefing_id, delivered


def configure_scheduler(
    scheduler: BaseScheduler,
    settings: Settings,
    ingest_job: Callable[[], Any],
    brief_job: Callable[[str], Any],
    ingest_now: bool = True,
) -> BaseScheduler:
    """Add the jobs. `ingest_now` runs ingestion once at start (not on a settings reload)."""
    tz = settings.timezone
    daily_hour, daily_minute = Settings.parse_hhmm(settings.daily_time)
    weekly_hour, weekly_minute = Settings.parse_hhmm(settings.weekly_time)
    scheduler.add_job(
        ingest_job,
        IntervalTrigger(hours=settings.ingest_interval_hours, timezone=tz),
        id="ingest",
        name="ingestion",
        **({"next_run_time": _now_in(tz)} if ingest_now else {}),  # once at launch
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
