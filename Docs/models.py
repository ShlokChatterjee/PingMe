"""
PingMe — Data models.

Dataclasses used across the pipeline: scraper output, change detection,
grade weights, and briefings.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


# ---------------------------------------------------------------------------
# Scraper → Storage
# ---------------------------------------------------------------------------

@dataclass
class ScrapedItem:
    """A single item pulled from Moodle or Outlook by the scraping engine."""

    source: str              # 'moodle' or 'outlook'
    item_type: str           # 'assignment', 'announcement', 'email', 'calendar_event'
    item_id: str             # source-specific unique identifier
    title: str               # assignment name, email subject, event title
    course: str | None = None        # course name (None for emails)
    body: str | None = None          # full text or preview
    due_date: str | None = None      # ISO 8601 datetime string
    status: str | None = None        # 'pending', 'submitted', 'graded', 'read', 'unread'
    metadata: dict = field(default_factory=dict)  # source-specific extras


# ---------------------------------------------------------------------------
# Storage → Intelligence
# ---------------------------------------------------------------------------

@dataclass
class ChangeReport:
    """Result of comparing a scrape against the database."""

    new_items: list[ScrapedItem]
    modified_items: list[ScrapedItem]
    total_scraped: int
    source: str              # 'moodle' or 'outlook'


# ---------------------------------------------------------------------------
# Grade weights
# ---------------------------------------------------------------------------

@dataclass
class GradeWeight:
    """A single graded component extracted from a course outline."""

    course: str              # course name
    component: str           # e.g. 'Midterm Exam', 'Assignment 3'
    weight: float            # percentage as decimal (0.25 = 25%)
    type: str | None = None  # 'exam', 'assignment', 'quiz', 'project', 'participation'
    semester: str = ""       # e.g. '2026-fall'


# ---------------------------------------------------------------------------
# Intelligence → Delivery
# ---------------------------------------------------------------------------

@dataclass
class BriefingItem:
    """One item inside a briefing section."""

    title: str
    course: str | None = None
    due_date: str | None = None
    grade_weight: float | None = None
    detail: str | None = None


@dataclass
class Briefing:
    """A generated briefing ready for delivery."""

    type: str                           # 'daily' or 'weekly'
    generated_at: str                   # ISO 8601
    urgent: list[BriefingItem] = field(default_factory=list)         # due within 24 hrs
    upcoming: list[BriefingItem] = field(default_factory=list)       # due this week
    announcements: list[BriefingItem] = field(default_factory=list)
    email_highlights: list[BriefingItem] = field(default_factory=list)
    summary: str = ""                   # one-paragraph natural-language overview
