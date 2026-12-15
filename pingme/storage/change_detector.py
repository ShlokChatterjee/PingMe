"""Turn an ingestion batch into stored items plus a change history (R10-R12, KTD-7).

Only `due_date`, `title` and `status` produce change rows; `body` and `metadata` are
stored but never compared, so relative timestamps and cosmetic page differences are
not reported as changes.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterable

from pingme.clock import Clock, iso, normalize_iso
from pingme.storage.database import Database
from pingme.storage.models import TRACKED_FIELDS, ChangeReport, ItemChange, ScrapedItem

# Only a complete scrape from this source can mark items removed (KTD-7). The .ics
# export covers a time window and Gmail never deletes, so neither can.
REMOVABLE_SOURCES = {"moodle"}


def normalize_title(title: str | None) -> str:
    return re.sub(r"\s+", " ", title or "").strip()


def normalize_due(value: str | None) -> str | None:
    if value is None or not str(value).strip():
        return None
    try:
        return normalize_iso(str(value))
    except ValueError:
        return str(value).strip()


def normalize_status(value: str | None) -> str | None:
    if value is None or not str(value).strip():
        return None
    return str(value).strip().lower()


def normalized(item: ScrapedItem) -> ScrapedItem:
    return ScrapedItem(
        source=item.source,
        item_type=item.item_type,
        item_id=str(item.item_id),
        title=normalize_title(item.title),
        course=normalize_title(item.course) or None,
        body=item.body,
        sender=(item.sender or "").strip().lower() or None,
        due_date=normalize_due(item.due_date),
        status=normalize_status(item.status),
        metadata=dict(item.metadata or {}),
        link_key=str(item.link_key) if item.link_key not in (None, "") else None,
    )


def apply_batch(
    db: Database,
    source: str,
    items: Iterable[ScrapedItem],
    complete: bool,
    clock: Clock,
    removable: Callable[[str], bool] | None = None,
) -> ChangeReport:
    """Store one source's batch in a single transaction and return what changed.

    `complete` means every part of the source was read without error; only then can
    missing items be marked removed, and only for sources in REMOVABLE_SOURCES.
    `removable`, when given, further limits removal to the item ids it accepts.
    """
    now = iso(clock.now())
    batch: dict[str, ScrapedItem] = {}
    for item in items:
        if item.source != source:
            raise ValueError(f"item from '{item.source}' in a '{source}' batch")
        clean = normalized(item)
        batch[clean.item_id] = clean  # a repeated id in one batch: last one wins

    report = ChangeReport(source=source, total_scraped=len(batch))
    with db.connect() as conn:
        existing = {
            row["item_id"]: row
            for row in conn.execute("SELECT * FROM scraped_items WHERE source = ?", (source,))
        }
        for item_id, item in batch.items():
            row = existing.get(item_id)
            if row is None:
                db_id = _insert(conn, item, now)
                report.changes.append(ItemChange(db_id, "new", None, None, None, now))
            elif row["removed_at"] is not None:
                _update(conn, row["id"], item, now, clear_removed=True)
                report.changes.append(ItemChange(row["id"], "new", None, None, None, now))
            else:
                for field in TRACKED_FIELDS:
                    old, new = row[field], getattr(item, field)
                    if field == "due_date":
                        old = normalize_due(old)
                    if old != new:
                        report.changes.append(
                            ItemChange(row["id"], "modified", field, old, new, now)
                        )
                _update(conn, row["id"], item, now, clear_removed=False)

        if complete and source in REMOVABLE_SOURCES:
            for item_id, row in existing.items():
                if item_id in batch or row["removed_at"] is not None:
                    continue
                if removable is None or removable(item_id):
                    conn.execute(
                        "UPDATE scraped_items SET removed_at = ? WHERE id = ?", (now, row["id"])
                    )
                    report.changes.append(
                        ItemChange(row["id"], "removed", None, row["title"], None, now)
                    )

        conn.executemany(
            "INSERT INTO item_changes (item_id, change_type, field, old_value, new_value, "
            "detected_at) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (c.item_id, c.change_type, c.field, c.old_value, c.new_value, c.detected_at)
                for c in report.changes
            ],
        )
    return report


def _insert(conn: sqlite3.Connection, item: ScrapedItem, now: str) -> int:
    cur = conn.execute(
        "INSERT INTO scraped_items (source, item_type, item_id, link_key, course, title, body, "
        "sender, due_date, status, metadata, first_seen_at, last_seen_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            item.source,
            item.item_type,
            item.item_id,
            item.link_key,
            item.course,
            item.title,
            item.body,
            item.sender,
            item.due_date,
            item.status,
            json.dumps(item.metadata),
            now,
            now,
        ),
    )
    return int(cur.lastrowid)


def _update(
    conn: sqlite3.Connection, db_id: int, item: ScrapedItem, now: str, clear_removed: bool
) -> None:
    conn.execute(
        "UPDATE scraped_items SET item_type = ?, link_key = COALESCE(?, link_key), "
        "course = COALESCE(?, course), title = ?, body = ?, sender = ?, due_date = ?, "
        "status = ?, metadata = ?, last_seen_at = ?"
        + (", removed_at = NULL" if clear_removed else "")
        + " WHERE id = ?",
        (
            item.item_type,
            item.link_key,
            item.course,
            item.title,
            item.body,
            item.sender,
            item.due_date,
            item.status,
            json.dumps(item.metadata),
            now,
            db_id,
        ),
    )
