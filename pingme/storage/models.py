"""Data passed between layers (see Docs/Architecture.md, API Contracts)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

SOURCES = ("moodle", "moodle_ics", "gmail")
TRACKED_FIELDS = ("due_date", "title", "status")


@dataclass
class ScrapedItem:
    """One item as a source reported it."""

    source: str  # 'moodle', 'moodle_ics', 'gmail'
    item_type: str  # 'assignment', 'announcement', 'email', 'calendar_event'
    item_id: str  # source-specific unique id
    title: str
    course: str | None = None
    body: str | None = None
    sender: str | None = None  # emails only
    due_date: str | None = None  # ISO 8601 with timezone
    status: str | None = None  # 'pending', 'submitted', 'graded'
    metadata: dict[str, Any] = field(default_factory=dict)  # not compared for changes
    link_key: str | None = None  # Moodle event id, shared by moodle and moodle_ics rows


@dataclass
class StoredItem(ScrapedItem):
    """An item as stored, with its database id and lifecycle timestamps."""

    id: int = 0
    first_seen_at: str = ""
    last_seen_at: str = ""
    removed_at: str | None = None


@dataclass
class ItemChange:
    item_id: int  # scraped_items.id
    change_type: str  # 'new', 'modified', 'removed'
    field: str | None  # 'due_date', 'title', 'status'; None for new/removed
    old_value: str | None
    new_value: str | None
    detected_at: str


@dataclass
class ChangeRecord(ItemChange):
    """A change joined with the item it belongs to, for briefs and chat."""

    id: int = 0
    source: str = ""
    item_type: str = ""
    source_item_id: str = ""
    link_key: str | None = None
    title: str = ""
    course: str | None = None
    due_date: str | None = None


@dataclass
class ChangeReport:
    source: str
    total_scraped: int
    changes: list[ItemChange] = field(default_factory=list)

    def count(self, change_type: str) -> int:
        """Items with at least one change of this type."""
        return len({c.item_id for c in self.changes if c.change_type == change_type})


@dataclass
class Teacher:
    course: str
    name: str
    email: str | None = None
    in_rule_list: bool = False
    role: str | None = None  # "instructor", "teaching_assistant", ... (outlines)
    source: str = "moodle"  # "moodle" or "outline"


@dataclass
class GradeWeight:
    course: str
    component: str
    weight: float  # 0.20 for 20%
    semester: str
    type: str | None = None
    confirmed_at: str | None = None
    id: int | None = None


@dataclass
class SourceStatus:
    source: str
    state: str = "valid"  # 'valid', 'expired', 'failing'
    last_success_at: str | None = None
    last_attempt_at: str | None = None
    expired_at: str | None = None
    notified_at: str | None = None
    consecutive_failures: int = 0
    last_error: str | None = None
    cursor: str | None = None
    known: bool = True  # False when the source has never been recorded


@dataclass
class BriefingItem:
    title: str
    course: str | None = None
    due_date: str | None = None  # UTC ISO 8601
    due_display: str | None = None  # local, human-readable
    detail: str | None = None  # e.g. "moved from Fri to Wed"
    weight: float | None = None
    sender: str | None = None
    kind: str | None = None  # item_type or change type
    item_ids: list[int] = field(default_factory=list)


@dataclass
class Briefing:
    type: str  # 'daily', 'weekly'
    generated_at: str
    changes_since: str
    urgent: list[BriefingItem] = field(default_factory=list)  # due within 24 h
    upcoming: list[BriefingItem] = field(default_factory=list)  # due in the window, ranked
    changes: list[BriefingItem] = field(default_factory=list)
    crunch_warnings: list[str] = field(default_factory=list)
    events: list[BriefingItem] = field(default_factory=list)  # calendar events (weekly)
    announcements: list[BriefingItem] = field(default_factory=list)
    email_highlights: list[BriefingItem] = field(default_factory=list)
    stale_sources: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)  # e.g. new teacher addresses
    summary: str = ""
    summary_available: bool = True
    window_label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
