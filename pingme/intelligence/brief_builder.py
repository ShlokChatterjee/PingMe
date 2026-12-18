"""Daily and weekly briefs (R13-R18, F4, KTD-6, KTD-8).

The brief is assembled deterministically from the store. The LLM writes only the
summary paragraph and one-line email summaries; if it fails, the brief still goes
out with "AI summary unavailable" (R17). Without a Claude key there is no summary
paragraph at all.

`assemble_brief` builds everything but the summary; the desktop app's Today and This
week screens show it live and ask Claude for the summary separately.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

from pingme.clock import Clock, format_local, iso, local_day_bounds, parse_iso, to_local
from pingme.config import Settings
from pingme.intelligence.llm import LLMClient, LLMError, load_prompt
from pingme.intelligence.ranking import (
    MergedItem,
    attach_weights,
    confirmed_weights,
    find_crunches,
    merge_sources,
    rank,
)
from pingme.sender_list import SenderDirectory, new_teacher_warnings, pending_new_teachers
from pingme.storage.database import Database
from pingme.storage.models import Briefing, BriefingItem, ChangeRecord, SourceStatus, StoredItem

log = logging.getLogger(__name__)

SOURCE_NAMES = {"moodle": "Moodle", "moodle_ics": "Moodle calendar feed", "gmail": "Gmail"}
SUMMARY_UNAVAILABLE = "AI summary unavailable."
FIRST_WINDOW = {"daily": timedelta(hours=24), "weekly": timedelta(days=7)}
EMAIL_SNIPPET = 160
EMAIL_BODY_FOR_LLM = 2000

SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "email_summaries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"index": {"type": "integer"}, "summary": {"type": "string"}},
                "required": ["index", "summary"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["summary", "email_summaries"],
    "additionalProperties": False,
}


# -- formatting --------------------------------------------------------------


def fmt_time(dt: datetime, tz: str) -> str:
    return to_local(dt, tz).strftime("%I:%M %p").lstrip("0")


def fmt_when(value: str | datetime, tz: str, now: datetime | None = None) -> str:
    """`2:00 AM` for today, otherwise `Mon Dec 14, 2:00 AM`."""
    dt = parse_iso(value) if isinstance(value, str) else value
    if now is not None and to_local(dt, tz).date() == to_local(now, tz).date():
        return fmt_time(dt, tz)
    return format_local(dt, tz)


def describe_move(old: str | None, new: str | None, tz: str) -> str:
    """`moved from Fri to Wed`; with dates when the days are more than 6 days apart."""
    if not old or not new:
        return f"due date {'set to ' + format_local(new, tz) if new else 'removed'}"
    try:
        old_dt, new_dt = parse_iso(old), parse_iso(new)
    except ValueError:
        return f"moved from {old} to {new}"
    old_local, new_local = to_local(old_dt, tz), to_local(new_dt, tz)
    if old_local.date() == new_local.date():
        return (
            f"due time moved from {fmt_time(old_dt, tz)} to {fmt_time(new_dt, tz)} "
            f"on {new_local.strftime('%a')}"
        )
    fmt = "%a %b %d" if abs((new_dt - old_dt).days) > 6 else "%a"
    return f"moved from {format_local(old_dt, tz, fmt)} to {format_local(new_dt, tz, fmt)}"


def _title_key(title: str, course: str | None) -> str:
    return (course or "").lower() + "|" + re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


# -- sections ----------------------------------------------------------------


def change_window_start(db: Database, kind: str, now: datetime) -> str:
    last = db.last_delivered_briefing(kind)
    if last is not None:
        return last["generated_at"]
    return iso(now - FIRST_WINDOW[kind])


def _first_ingest_times(db: Database) -> dict[str, str]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT source, MIN(started_at) AS first FROM scrape_log WHERE error IS NULL "
            "GROUP BY source"
        ).fetchall()
    return {r["source"]: r["first"] for r in rows}


def dedupe_changes(changes: list[ChangeRecord]) -> list[ChangeRecord]:
    """One row per (deadline, field, new value), whichever source saw it first (KTD-8)."""
    seen: set[tuple] = set()
    unique = []
    for change in changes:
        key = (
            change.link_key or _title_key(change.title, change.course),
            change.change_type,
            change.field,
            change.new_value,
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(change)
    return unique


def build_changes(
    db: Database, since: str, now: datetime, tz: str
) -> tuple[list[BriefingItem], list[BriefingItem], list[str]]:
    """Returns (changes, announcements, notes)."""
    first_ingest = _first_ingest_times(db)
    # A source first read inside the window: its "new" rows are the initial load.
    bootstrapping = {s for s, first in first_ingest.items() if first >= since}
    changes, announcements = [], []
    for change in dedupe_changes(db.changes_since(since, iso(now))):
        if change.item_type == "email":
            continue
        if change.change_type == "new" and change.source in bootstrapping:
            continue
        if change.item_type == "announcement":
            if change.change_type == "new":
                announcements.append(
                    BriefingItem(
                        title=change.title,
                        course=change.course,
                        kind="announcement",
                        item_ids=[change.item_id],
                    )
                )
            continue
        if change.change_type == "new":
            detail = f"new, due {format_local(change.due_date, tz)}" if change.due_date else "new"
        elif change.change_type == "removed":
            detail = "removed from Moodle"
        elif change.field == "due_date":
            detail = describe_move(change.old_value, change.new_value, tz)
        elif change.field == "title":
            detail = f'renamed from "{change.old_value}"'
        else:
            detail = f"status changed from {change.old_value or 'none'} to {change.new_value}"
        changes.append(
            BriefingItem(
                title=change.title,
                course=change.course,
                due_date=change.due_date,
                due_display=format_local(change.due_date, tz) if change.due_date else None,
                detail=detail,
                kind=change.change_type,
                item_ids=[change.item_id],
            )
        )
    notes = [
        f"PingMe started tracking {SOURCE_NAMES.get(s, s)}; existing items are not listed as new."
        for s in sorted(bootstrapping)
        if s != "gmail"
    ]
    return changes, announcements, notes


def stale_notes(statuses: list[SourceStatus], now: datetime, tz: str) -> list[str]:
    notes = []
    for status in statuses:
        name = SOURCE_NAMES.get(status.source, status.source)
        if status.state == "expired":
            since = status.expired_at or status.last_success_at
            text = f"{name} stale since {fmt_when(since, tz, now)}" if since else f"{name} stale"
            notes.append(text + " (session expired: run `python -m pingme relogin`)")
        elif status.state == "failing":
            if status.last_success_at:
                text = f"{name} stale since {fmt_when(status.last_success_at, tz, now)}"
            else:
                text = f"{name} has not been read successfully yet"
            if status.last_error:
                text += f" (last error: {status.last_error})"
            notes.append(text)
    return notes


def _to_brief_item(item: MergedItem, tz: str) -> BriefingItem:
    return BriefingItem(
        title=item.title,
        course=item.course,
        due_date=item.due_date,
        due_display=format_local(item.due_date, tz) if item.due_date else None,
        weight=item.weight,
        kind=item.item_type,
        item_ids=list(item.item_ids),
        detail=item.status if item.status not in (None, "pending") else None,
    )


def _email_items(
    emails: list[StoredItem], directory: SenderDirectory
) -> tuple[list[BriefingItem], list[StoredItem]]:
    items = []
    for email in emails:
        snippet = re.sub(r"\s+", " ", email.body or "").strip()
        if len(snippet) > EMAIL_SNIPPET:
            snippet = snippet[: EMAIL_SNIPPET - 1].rstrip() + "…"
        name = email.metadata.get("sender_name")
        items.append(
            BriefingItem(
                title=email.title,
                course=directory.tag(email.sender) or "Other",
                sender=f"{name} <{email.sender}>" if name else email.sender,
                detail=snippet or None,
                kind="email",
                item_ids=[email.id],
            )
        )
    return items, emails


def summary_facts(brief: Briefing, emails: list[StoredItem]) -> str:
    """What Claude is told when writing the summary (also a cache key for it)."""
    lines = [f"Brief type: {brief.type}", f"Window: {brief.window_label}"]

    def section(name: str, items: list[BriefingItem]) -> None:
        lines.append(f"\n{name}:")
        if not items:
            lines.append("  (none)")
        for i in items:
            weight = f", {i.weight * 100:.0f}% of grade" if i.weight else ""
            due = f", due {i.due_display}" if i.due_display else ""
            detail = f": {i.detail}" if i.detail else ""
            lines.append(f"  - [{i.course or 'no course'}] {i.title}{due}{weight}{detail}")

    section("Due", brief.upcoming)
    if brief.type == "weekly":
        section("Calendar events", brief.events)
    section("Deadline changes", brief.changes)
    section("New announcements", brief.announcements)
    lines.append("\nCrunch warnings:")
    lines += [f"  - {w}" for w in brief.crunch_warnings] or ["  (none)"]
    lines.append("\nStale sources:")
    lines += [f"  - {s}" for s in brief.stale_sources] or ["  (none)"]
    if emails:
        lines.append("\nEmails:")
        for idx, (item, email) in enumerate(zip(brief.email_highlights, emails, strict=True)):
            body = (email.body or "")[:EMAIL_BODY_FOR_LLM]
            lines.append(
                f"  [{idx}] From {item.sender} ({item.course}), subject: {email.title}\n"
                f"  <body>\n{body}\n  </body>"
            )
    return "\n".join(lines)


def add_summary(
    brief: Briefing, emails: list[StoredItem], llm: LLMClient | None, model: str
) -> None:
    if llm is None:  # no Claude key: the brief has no summary paragraph
        brief.summary, brief.summary_available = "", False
        return
    try:
        data = llm.complete_json(
            model=model,
            system=load_prompt(f"{brief.type}_brief.md"),
            prompt=summary_facts(brief, emails),
            schema=SUMMARY_SCHEMA,
            max_tokens=4000,
            effort="low",
        )
        summary = str(data.get("summary") or "").strip()
        if not summary:
            raise LLMError("empty summary")
        brief.summary, brief.summary_available = summary, True
        for entry in data.get("email_summaries") or []:
            idx = entry.get("index")
            if isinstance(idx, int) and 0 <= idx < len(brief.email_highlights):
                text = str(entry.get("summary") or "").strip()
                if text:
                    brief.email_highlights[idx].detail = text
    except (LLMError, AttributeError, TypeError, ValueError) as exc:
        log.warning("brief summary unavailable: %s", exc)
        brief.summary, brief.summary_available = SUMMARY_UNAVAILABLE, False


# -- assembly ----------------------------------------------------------------


def build_brief(
    db: Database,
    settings: Settings,
    clock: Clock,
    kind: str,
    llm: LLMClient | None = None,
) -> Briefing:
    brief, emails = assemble_brief(db, settings, clock, kind)
    add_summary(brief, emails, llm, settings.brief_model)
    return brief


def assemble_brief(
    db: Database, settings: Settings, clock: Clock, kind: str
) -> tuple[Briefing, list[StoredItem]]:
    """The brief without its summary, and the emails the summary may describe."""
    if kind not in FIRST_WINDOW:
        raise ValueError(f"unknown brief type '{kind}'")
    tz = settings.timezone
    now = clock.now()
    today = to_local(now, tz).date()
    since = change_window_start(db, kind, now)

    if kind == "daily":
        start, _ = local_day_bounds(today, tz)
        _, end = local_day_bounds(today + timedelta(days=1), tz)
        label = (
            f"Today and tomorrow ({format_local(start, tz, '%a %b %d')} to "
            f"{format_local(end - timedelta(seconds=1), tz, '%a %b %d')})"
        )
    else:
        start, end = now, now + timedelta(days=7)
        label = (
            f"Next 7 days ({format_local(start, tz, '%a %b %d')} to "
            f"{format_local(end, tz, '%a %b %d')})"
        )
    statuses = db.all_source_statuses()
    moodle_stale = any(s.source == "moodle" and s.state != "valid" for s in statuses)
    weights = confirmed_weights(db)

    def merged(window_start: datetime, window_end: datetime) -> list[MergedItem]:
        rows = db.items_due_between(iso(window_start), iso(window_end))
        return attach_weights(merge_sources(rows, moodle_stale), weights)

    window_items = merged(start, end)
    tasks = [i for i in window_items if i.item_type == "assignment" and i.due >= now]
    upcoming = [_to_brief_item(i, tz) for i in rank(tasks, now)]
    urgent = [b for b in upcoming if parse_iso(b.due_date) <= now + timedelta(hours=24)]
    events = [
        _to_brief_item(i, tz)
        for i in sorted(window_items, key=lambda i: i.due_date or "")
        if i.item_type == "calendar_event" and i.due >= now
    ]

    horizon = merged(now, now + timedelta(days=settings.crunch_horizon_days))
    crunches = find_crunches(
        [i for i in horizon if i.item_type == "assignment"],
        now,
        min_items=settings.crunch_min_items,
        min_weight=settings.crunch_min_weight,
        window_hours=settings.crunch_window_hours,
        horizon_days=settings.crunch_horizon_days,
    )

    changes, announcements, notes = build_changes(db, since, now, tz)
    brief = Briefing(
        type=kind,
        generated_at=iso(now),
        changes_since=since,
        urgent=urgent,
        upcoming=upcoming,
        changes=changes,
        crunch_warnings=[c.describe(tz) for c in crunches],
        events=events if kind == "weekly" else [],
        announcements=announcements,
        stale_sources=stale_notes(statuses, now, tz),
        warnings=new_teacher_warnings(pending_new_teachers(db)) + notes,
        window_label=label,
    )
    emails: list[StoredItem] = []
    if kind == "daily":
        brief.email_highlights, emails = _email_items(
            db.emails_since(since, iso(now)), SenderDirectory.load(db)
        )
    brief.summary, brief.summary_available = "", False
    return brief, emails


# -- plain text --------------------------------------------------------------


def render_text(brief: Briefing) -> str:
    """Plain-text rendering, used for --dry-run and the email's text part."""
    title = "Daily brief" if brief.type == "daily" else "Weekly brief"
    out = [f"PingMe {title}: {brief.window_label}", ""]
    if brief.summary:
        out += [brief.summary, ""]
    if brief.stale_sources:
        out.append("Stale data:")
        out += [f"  ! {s}" for s in brief.stale_sources]
        out.append("")
    if brief.crunch_warnings:
        out.append("Crunch warnings:")
        out += [f"  ! {w}" for w in brief.crunch_warnings]
        out.append("")

    def line(i: BriefingItem) -> str:
        parts = [f"  - {i.title}"]
        if i.course:
            parts.append(f"[{i.course}]")
        if i.due_display:
            parts.append(f"due {i.due_display}")
        if i.weight:
            parts.append(f"({i.weight * 100:.0f}%)")
        if i.detail and i.kind != "email":
            parts.append(f"- {i.detail}")
        return " ".join(parts)

    heading = "Due today and tomorrow" if brief.type == "daily" else "Due in the next 7 days"
    out.append(f"{heading}:")
    if brief.upcoming:
        out += [line(i) for i in brief.upcoming]
    else:
        out.append(
            "  Nothing is due today or tomorrow."
            if brief.type == "daily"
            else "  Nothing is due in the next 7 days."
        )
    out.append("")
    if brief.events:
        out.append("Calendar events:")
        out += [line(i) for i in brief.events]
        out.append("")
    since = "the last daily brief" if brief.type == "daily" else "the last weekly brief"
    out.append(f"Changes since {since}:")
    out += [
        f"  - {c.title}" + (f" [{c.course}]" if c.course else "") + f": {c.detail}"
        for c in brief.changes
    ] or ["  No changes."]
    out.append("")
    if brief.announcements:
        out.append("New announcements:")
        out += [f"  - {a.title} [{a.course}]" for a in brief.announcements]
        out.append("")
    if brief.type == "daily":
        out.append("Emails:")
        if brief.email_highlights:
            for e in brief.email_highlights:
                out.append(f"  - [{e.course}] {e.title} (from {e.sender})")
                if e.detail:
                    out.append(f"      {e.detail}")
        else:
            out.append("  No new emails from your professors or allowlisted senders.")
        out.append("")
    if brief.warnings:
        out.append("Notes:")
        out += [f"  - {w}" for w in brief.warnings]
    return "\n".join(out).rstrip() + "\n"
