"""Ranking by urgency and confirmed grade weight, plus crunch detection (R19, R20, KTD-8, KTD-9).

Pure functions over item lists; the only database access is `confirmed_weights`.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from pingme.clock import format_local, parse_iso
from pingme.storage.database import Database
from pingme.storage.models import StoredItem

DONE_STATUSES = {"submitted", "graded"}
TASK_SOURCES = ("moodle", "moodle_ics")
# How strongly weight lifts an item: a 20% item ranks like one due 3x sooner.
WEIGHT_FACTOR = 10.0


@dataclass
class MergedItem:
    """One deadline, possibly seen by both Moodle and the .ics feed."""

    title: str
    course: str | None
    due_date: str | None
    item_type: str
    status: str | None
    item_ids: list[int] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    link_key: str | None = None
    weight: float | None = None

    @property
    def due(self) -> datetime | None:
        return parse_iso(self.due_date) if self.due_date else None


@dataclass
class CrunchWarning:
    start: datetime
    end: datetime
    items: list[MergedItem]
    total_weight: float

    def describe(self, tz: str) -> str:
        span = format_local(self.start, tz, "%a %b %d")
        end = format_local(self.end, tz, "%a %b %d")
        if end != span:
            span = f"{span} to {end}"
        titles = ", ".join(i.title for i in self.items)
        text = f"Crunch {span}: {len(self.items)} items due ({titles})"
        if self.total_weight > 0:
            text += f", {self.total_weight * 100:.0f}% of your grade"
        return text


def _title_key(item: StoredItem | MergedItem) -> tuple[str, str]:
    title = re.sub(r"[^a-z0-9]+", " ", item.title.lower()).strip()
    return ((item.course or "").lower().strip(), title)


def merge_sources(items: Iterable[StoredItem], moodle_stale: bool = False) -> list[MergedItem]:
    """Merge Moodle and .ics rows for the same deadline (KTD-8).

    Rows pair by Moodle event id, or by course and title when either lacks the id.
    Moodle fields win unless Moodle is stale; the .ics feed never knows status.
    """
    moodle = [i for i in items if i.source == "moodle"]
    ics = [i for i in items if i.source == "moodle_ics"]
    others = [i for i in items if i.source not in TASK_SOURCES]

    by_link = {i.link_key: i for i in moodle if i.link_key}
    by_title = {_title_key(i): i for i in moodle}
    pairs: dict[int, list[StoredItem]] = {i.id: [i] for i in moodle}
    unpaired: list[StoredItem] = []
    for item in ics:
        partner = by_link.get(item.link_key) if item.link_key else None
        partner = partner or by_title.get(_title_key(item))
        if partner is not None:
            pairs[partner.id].append(item)
        else:
            unpaired.append(item)

    merged: list[MergedItem] = []
    for group in pairs.values():
        primary, rest = group[0], group[1:]
        due = primary.due_date
        if rest and (moodle_stale or not due):
            due = rest[0].due_date or due
        merged.append(
            MergedItem(
                title=primary.title,
                course=primary.course or (rest[0].course if rest else None),
                due_date=due,
                item_type=primary.item_type,
                status=primary.status,
                item_ids=[i.id for i in group],
                sources=[i.source for i in group],
                link_key=primary.link_key or (rest[0].link_key if rest else None),
            )
        )
    for item in unpaired + others:
        merged.append(
            MergedItem(
                title=item.title,
                course=item.course,
                due_date=item.due_date,
                item_type=item.item_type,
                status=item.status,
                item_ids=[item.id],
                sources=[item.source],
                link_key=item.link_key,
            )
        )
    return merged


def confirmed_weights(db: Database) -> dict[int, float]:
    """scraped_items.id -> weight, for confirmed mappings in confirmed components only."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT a.item_id, a.weight FROM assignment_weights a "
            "JOIN grade_weights g ON g.id = a.grade_weight_id "
            "WHERE a.confirmed_at IS NOT NULL AND g.confirmed_at IS NOT NULL"
        ).fetchall()
    return {r["item_id"]: r["weight"] for r in rows}


def attach_weights(items: list[MergedItem], weights: dict[int, float]) -> list[MergedItem]:
    for item in items:
        found = [weights[i] for i in item.item_ids if i in weights]
        item.weight = max(found) if found else None
    return items


def is_open_task(item: MergedItem) -> bool:
    return item.due_date is not None and item.status not in DONE_STATUSES


def score(item: MergedItem, now: datetime) -> float:
    """Higher is more pressing: urgency, lifted by confirmed weight."""
    hours = max((item.due - now).total_seconds() / 3600, 0.0) if item.due else 1e6
    urgency = 1.0 / (hours / 24.0 + 1.0)
    return urgency * (1.0 + WEIGHT_FACTOR * (item.weight or 0.0))


def rank(items: list[MergedItem], now: datetime) -> list[MergedItem]:
    """Open items with a due date, most pressing first; ties break by due date."""
    open_items = [i for i in items if is_open_task(i)]
    return sorted(open_items, key=lambda i: (-score(i, now), i.due_date, i.title))


def find_crunches(
    items: list[MergedItem],
    now: datetime,
    min_items: int = 3,
    min_weight: float = 0.15,
    window_hours: int = 48,
    horizon_days: int = 10,
) -> list[CrunchWarning]:
    """Slide a window across the horizon; merge overlapping qualifying windows."""
    horizon = now + timedelta(days=horizon_days)
    window = timedelta(hours=window_hours)
    upcoming = sorted(
        (i for i in items if is_open_task(i) and now <= i.due < horizon), key=lambda i: i.due
    )

    # Each window starts at an item's due time. A window qualifies with enough items,
    # or with at least two items whose confirmed weights reach the threshold.
    spans: list[list[datetime]] = []  # [window start, window end, last member due]
    for idx, first in enumerate(upcoming):
        end = first.due + window
        members = [i for i in upcoming[idx:] if i.due < end]
        weight = sum(i.weight or 0.0 for i in members)
        heavy = len(members) >= 2 and weight >= min_weight - 1e-9
        if len(members) < min_items and not heavy:
            continue
        if spans and first.due <= spans[-1][1]:  # overlaps the previous window
            spans[-1][1] = max(spans[-1][1], end)
            spans[-1][2] = max(spans[-1][2], members[-1].due)
        else:
            spans.append([first.due, end, members[-1].due])
    merged_spans = [(s[0], s[2]) for s in spans]

    warnings = []
    for start, last in merged_spans:
        members = [i for i in upcoming if start <= i.due <= last]
        warnings.append(CrunchWarning(start, last, members, sum(i.weight or 0.0 for i in members)))
    return warnings
