"""Structured query tools for the chat agent (R23, KTD-13).

Each tool returns compact rows with item ids, local-time dates, and course. With
`redact`, email bodies never leave the machine.
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from pingme.clock import Clock, format_local, iso, local_midnight, parse_iso, to_local
from pingme.config import Settings
from pingme.intelligence.ranking import (
    MergedItem,
    attach_weights,
    confirmed_weights,
    merge_sources,
)
from pingme.sender_list import SenderDirectory
from pingme.storage.database import Database

EMAIL_BODY_CHARS = 1500
MAX_ROWS = 40
RANGES = ["today", "tomorrow", "this_week", "next_week", "this_month", "next_month", "custom"]

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "assignments",
        "description": (
            "List deadlines (assignments, quizzes) and optionally calendar events in a date "
            "range, with course, local due time, status, and confirmed grade weight. Weeks run "
            "Monday to Sunday in the student's timezone. Use 'custom' with start/end dates "
            "(YYYY-MM-DD, end inclusive) for any other range."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "range": {"type": "string", "enum": RANGES},
                "start": {"type": "string", "description": "YYYY-MM-DD, for range=custom"},
                "end": {"type": "string", "description": "YYYY-MM-DD inclusive, for custom"},
                "course": {"type": "string", "description": "course code filter, e.g. MATH 2920"},
                "include_done": {"type": "boolean", "description": "include submitted/graded"},
                "include_events": {"type": "boolean", "description": "include calendar events"},
            },
            "required": ["range"],
            "additionalProperties": False,
        },
    },
    {
        "name": "emails",
        "description": (
            "List emails received from professors and allowlisted senders, newest first, "
            "tagged with the course or allowlist label."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "days_back": {"type": "integer", "description": "how far back, default 7"},
                "sender": {"type": "string", "description": "name or address fragment"},
                "course": {"type": "string", "description": "course code or label"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "changes",
        "description": (
            "Deadline changes (moved, renamed, new, removed) detected in the last N days."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "days_back": {"type": "integer", "description": "default 7"},
                "course": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "workload",
        "description": (
            "Group open deadlines by week (Monday to Sunday) or day over a range and total "
            "their count and confirmed grade weight. Answers 'heaviest week' questions."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "range": {"type": "string", "enum": RANGES},
                "start": {"type": "string"},
                "end": {"type": "string"},
                "group_by": {"type": "string", "enum": ["week", "day"]},
            },
            "required": ["range"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search",
        "description": (
            "Full-text search over titles, bodies, and courses of every stored item "
            "(assignments, announcements, emails, events)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "description": "default 10"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
]


class ToolError(Exception):
    pass


@dataclass
class ToolContext:
    db: Database
    settings: Settings
    clock: Clock
    redact: bool = False

    @property
    def tz(self) -> str:
        return self.settings.timezone

    def today(self) -> date:
        return to_local(self.clock.now(), self.tz).date()


def _parse_day(value: str | None, name: str) -> date:
    if not value:
        raise ToolError(f"'{name}' is required for a custom range")
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise ToolError(f"'{name}' must be YYYY-MM-DD") from None


def resolve_range(
    ctx: ToolContext, name: str, start: str | None = None, end: str | None = None
) -> tuple[datetime, datetime, str]:
    """A named range to [start, end) in UTC plus a readable label."""
    today = ctx.today()
    monday = today - timedelta(days=today.weekday())
    if name == "today":
        first, last = today, today
    elif name == "tomorrow":
        first = last = today + timedelta(days=1)
    elif name == "this_week":
        first, last = monday, monday + timedelta(days=6)
    elif name == "next_week":
        first, last = monday + timedelta(days=7), monday + timedelta(days=13)
    elif name == "this_month":
        first = today.replace(day=1)
        last = today.replace(day=calendar.monthrange(today.year, today.month)[1])
    elif name == "next_month":
        year, month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        first = date(year, month, 1)
        last = date(year, month, calendar.monthrange(year, month)[1])
    elif name == "custom":
        first, last = _parse_day(start, "start"), _parse_day(end, "end")
        if last < first:
            raise ToolError("'end' is before 'start'")
    else:
        raise ToolError(f"unknown range '{name}'")
    label = f"{first:%a %b %d} to {last:%a %b %d}"
    return local_midnight(first, ctx.tz), local_midnight(last + timedelta(days=1), ctx.tz), label


def _matches_course(value: str | None, wanted: str | None) -> bool:
    if not wanted:
        return True
    norm = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower())  # noqa: E731
    return norm(wanted) in norm(value)


def _merged_in(ctx: ToolContext, start: datetime, end: datetime) -> list[MergedItem]:
    rows = ctx.db.items_due_between(iso(start), iso(end))
    moodle = ctx.db.get_source_status("moodle")
    items = merge_sources(rows, moodle_stale=moodle.known and moodle.state != "valid")
    return attach_weights(items, confirmed_weights(ctx.db))


def _item_row(item: MergedItem, tz: str) -> dict[str, Any]:
    return {
        "id": item.item_ids[0],
        "title": item.title,
        "course": item.course,
        "type": item.item_type,
        "due": format_local(item.due_date, tz) if item.due_date else None,
        "status": item.status,
        "weight_percent": round(item.weight * 100, 1) if item.weight else None,
    }


def tool_assignments(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    start, end, label = resolve_range(ctx, args["range"], args.get("start"), args.get("end"))
    kinds = {"assignment", "calendar_event"} if args.get("include_events") else {"assignment"}
    items = [
        i
        for i in _merged_in(ctx, start, end)
        if i.item_type in kinds
        and _matches_course(i.course, args.get("course"))
        and (args.get("include_done") or i.status not in ("submitted", "graded"))
    ]
    items.sort(key=lambda i: i.due_date or "")
    return {
        "range": label,
        "count": len(items),
        "items": [_item_row(i, ctx.tz) for i in items][:MAX_ROWS],
    }


def tool_emails(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    days = int(args.get("days_back") or 7)
    since = iso(ctx.clock.now() - timedelta(days=max(days, 1)))
    directory = SenderDirectory.load(ctx.db)
    wanted_sender = (args.get("sender") or "").lower()
    rows = []
    for email in reversed(ctx.db.emails_since(since)):
        name = email.metadata.get("sender_name") or ""
        tag = directory.tag(email.sender) or "Other"
        if wanted_sender and wanted_sender not in f"{name} {email.sender}".lower():
            continue
        if not _matches_course(tag, args.get("course")):
            continue
        received = email.metadata.get("received_at") or email.first_seen_at
        row = {
            "id": email.id,
            "from": f"{name} <{email.sender}>" if name else email.sender,
            "subject": email.title,
            "course": tag,
            "received": format_local(received, ctx.tz),
        }
        if not ctx.redact:
            row["body"] = (email.body or "")[:EMAIL_BODY_CHARS]
        rows.append(row)
    return {"count": len(rows), "emails": rows[:MAX_ROWS]}


def tool_changes(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    from pingme.intelligence.brief_builder import dedupe_changes, describe_move

    days = int(args.get("days_back") or 7)
    since = iso(ctx.clock.now() - timedelta(days=max(days, 1)))
    rows = []
    for change in dedupe_changes(ctx.db.changes_since(since)):
        if change.item_type == "email" or not _matches_course(change.course, args.get("course")):
            continue
        if change.field == "due_date":
            what = describe_move(change.old_value, change.new_value, ctx.tz)
        elif change.change_type == "modified":
            what = f"{change.field} changed from {change.old_value} to {change.new_value}"
        else:
            what = change.change_type
        rows.append(
            {
                "id": change.item_id,
                "title": change.title,
                "course": change.course,
                "change": what,
                "detected": format_local(change.detected_at, ctx.tz),
            }
        )
    return {"count": len(rows), "changes": rows[-MAX_ROWS:]}


def tool_workload(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    start, end, label = resolve_range(ctx, args["range"], args.get("start"), args.get("end"))
    by_day = args.get("group_by") == "day"
    buckets: dict[date, dict[str, Any]] = {}
    for item in _merged_in(ctx, start, end):
        if item.item_type != "assignment" or item.status in ("submitted", "graded"):
            continue
        day = to_local(parse_iso(item.due_date), ctx.tz).date()
        key = day if by_day else day - timedelta(days=day.weekday())
        bucket = buckets.setdefault(key, {"count": 0, "weight": 0.0, "items": []})
        bucket["count"] += 1
        bucket["weight"] += item.weight or 0.0
        bucket["items"].append({"id": item.item_ids[0], "title": item.title, "course": item.course})
    rows = [
        {
            "period": f"{key:%a %b %d}" if by_day else f"week of {key:%a %b %d}",
            "count": b["count"],
            "weight_percent": round(b["weight"] * 100, 1),
            "items": b["items"],
        }
        for key, b in sorted(buckets.items())
    ]
    heaviest = max(rows, key=lambda r: (r["weight_percent"], r["count"]), default=None)
    return {"range": label, "periods": rows, "heaviest": heaviest["period"] if heaviest else None}


def tool_search(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    limit = min(int(args.get("limit") or 10), MAX_ROWS)
    rows = []
    for item in ctx.db.search(str(args.get("query") or ""), limit=limit):
        row: dict[str, Any] = {
            "id": item.id,
            "type": item.item_type,
            "title": item.title,
            "course": item.course,
            "due": format_local(item.due_date, ctx.tz) if item.due_date else None,
            "removed": item.removed_at is not None,
        }
        if item.item_type == "email":
            row["from"] = item.sender
            if not ctx.redact:
                row["body"] = (item.body or "")[:EMAIL_BODY_CHARS]
        elif item.body and not ctx.redact:
            row["body"] = item.body[:500]
        rows.append(row)
    return {"count": len(rows), "results": rows}


TOOLS: dict[str, Callable[[ToolContext, dict[str, Any]], dict[str, Any]]] = {
    "assignments": tool_assignments,
    "emails": tool_emails,
    "changes": tool_changes,
    "workload": tool_workload,
    "search": tool_search,
}


def run_tool(ctx: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name not in TOOLS:
        raise ToolError(f"unknown tool '{name}'")
    return TOOLS[name](ctx, args or {})


def ids_in(result: Any) -> set[int]:
    """Every item id appearing in a tool result, for citation checks."""
    found: set[int] = set()
    if isinstance(result, dict):
        for key, value in result.items():
            if key == "id" and isinstance(value, int):
                found.add(value)
            else:
                found |= ids_in(value)
    elif isinstance(result, list):
        for value in result:
            found |= ids_in(value)
    return found
