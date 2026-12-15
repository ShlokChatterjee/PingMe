"""
PingMe — SQLite database layer.

Handles connection management, table creation, and CRUD operations
for the four core tables: scraped_items, grade_weights, briefings,
and scrape_log.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Generator

from storage.models import (
    Briefing,
    BriefingItem,
    ChangeReport,
    GradeWeight,
    ScrapedItem,
)

# Default database path — overridden via config in production
DEFAULT_DB_PATH = Path("data/pingme.db")


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_SCHEMA = """
-- Items scraped from Moodle and Outlook
CREATE TABLE IF NOT EXISTS scraped_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source          TEXT    NOT NULL,          -- 'moodle' or 'outlook'
    item_type       TEXT    NOT NULL,          -- 'assignment', 'announcement', 'email', 'calendar_event'
    item_id         TEXT    NOT NULL,          -- source-specific unique identifier
    course          TEXT,                      -- course name (NULL for emails)
    title           TEXT    NOT NULL,
    body            TEXT,
    due_date        TEXT,                      -- ISO 8601 datetime
    status          TEXT,                      -- 'pending', 'submitted', 'graded', 'read', 'unread'
    metadata        TEXT,                      -- JSON blob for source-specific extras
    first_seen_at   TEXT    NOT NULL,          -- ISO 8601 datetime
    last_updated_at TEXT    NOT NULL,          -- ISO 8601 datetime
    change_flag     TEXT,                      -- 'new', 'modified', or NULL
    UNIQUE(source, item_id)
);

-- Grade weights extracted from course outlines
CREATE TABLE IF NOT EXISTS grade_weights (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    course          TEXT    NOT NULL,
    component       TEXT    NOT NULL,          -- e.g. 'Midterm Exam', 'Assignment 3'
    weight          REAL    NOT NULL,          -- percentage as decimal (0.25 = 25%)
    type            TEXT,                      -- 'exam', 'assignment', 'quiz', 'project', 'participation'
    semester        TEXT    NOT NULL           -- e.g. '2026-fall'
);

-- Generated briefings
CREATE TABLE IF NOT EXISTS briefings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    type            TEXT    NOT NULL,          -- 'daily' or 'weekly'
    content_json    TEXT    NOT NULL,          -- full Briefing serialised as JSON
    content_html    TEXT    NOT NULL,          -- rendered HTML for email delivery
    generated_at    TEXT    NOT NULL,          -- ISO 8601 datetime
    delivered_at    TEXT                       -- ISO 8601 datetime (NULL until sent)
);

-- Scrape run log for debugging and monitoring
CREATE TABLE IF NOT EXISTS scrape_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at      TEXT    NOT NULL,          -- ISO 8601 datetime
    finished_at     TEXT,                      -- ISO 8601 datetime
    source          TEXT    NOT NULL,          -- 'moodle' or 'outlook'
    items_found     INTEGER,
    items_new       INTEGER,
    items_modified  INTEGER,
    error           TEXT                       -- error message if the run failed
);

-- Full-text search index for RAG queries (v1 uses FTS5)
CREATE VIRTUAL TABLE IF NOT EXISTS scraped_items_fts USING fts5(
    title,
    body,
    course,
    content = 'scraped_items',
    content_rowid = 'id'
);

-- Keep the FTS index in sync automatically
CREATE TRIGGER IF NOT EXISTS scraped_items_ai AFTER INSERT ON scraped_items BEGIN
    INSERT INTO scraped_items_fts(rowid, title, body, course)
    VALUES (new.id, new.title, new.body, new.course);
END;

CREATE TRIGGER IF NOT EXISTS scraped_items_ad AFTER DELETE ON scraped_items BEGIN
    INSERT INTO scraped_items_fts(scraped_items_fts, rowid, title, body, course)
    VALUES ('delete', old.id, old.title, old.body, old.course);
END;

CREATE TRIGGER IF NOT EXISTS scraped_items_au AFTER UPDATE ON scraped_items BEGIN
    INSERT INTO scraped_items_fts(scraped_items_fts, rowid, title, body, course)
    VALUES ('delete', old.id, old.title, old.body, old.course);
    INSERT INTO scraped_items_fts(rowid, title, body, course)
    VALUES (new.id, new.title, new.body, new.course);
END;
"""


# ---------------------------------------------------------------------------
# Database class
# ---------------------------------------------------------------------------

class Database:
    """Thin wrapper around SQLite with connection pooling and helpers."""

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    # -- connection management ------------------------------------------------

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection, None, None]:
        """Yield a connection with WAL mode and foreign keys enabled."""
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialise(self) -> None:
        """Create all tables if they don't exist."""
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    # -- helpers --------------------------------------------------------------

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    # -- scraped_items --------------------------------------------------------

    def upsert_item(self, item: ScrapedItem) -> str:
        """
        Insert or update a scraped item.

        Returns 'new', 'modified', or 'unchanged'.
        """
        now = self._now()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id, title, body, due_date, status, metadata "
                "FROM scraped_items WHERE source = ? AND item_id = ?",
                (item.source, item.item_id),
            ).fetchone()

            meta_json = json.dumps(item.metadata) if item.metadata else None

            if existing is None:
                conn.execute(
                    """INSERT INTO scraped_items
                       (source, item_type, item_id, course, title, body,
                        due_date, status, metadata, first_seen_at,
                        last_updated_at, change_flag)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new')""",
                    (
                        item.source, item.item_type, item.item_id,
                        item.course, item.title, item.body,
                        item.due_date, item.status, meta_json,
                        now, now,
                    ),
                )
                return "new"

            # Check whether anything actually changed
            changed = (
                existing["title"] != item.title
                or existing["body"] != item.body
                or existing["due_date"] != item.due_date
                or existing["status"] != item.status
                or existing["metadata"] != meta_json
            )

            if changed:
                conn.execute(
                    """UPDATE scraped_items
                       SET item_type = ?, course = ?, title = ?, body = ?,
                           due_date = ?, status = ?, metadata = ?,
                           last_updated_at = ?, change_flag = 'modified'
                       WHERE id = ?""",
                    (
                        item.item_type, item.course, item.title, item.body,
                        item.due_date, item.status, meta_json,
                        now, existing["id"],
                    ),
                )
                return "modified"

            return "unchanged"

    def upsert_batch(self, items: list[ScrapedItem]) -> ChangeReport:
        """Upsert a list of items and return a ChangeReport."""
        new_items: list[ScrapedItem] = []
        modified_items: list[ScrapedItem] = []

        for item in items:
            result = self.upsert_item(item)
            if result == "new":
                new_items.append(item)
            elif result == "modified":
                modified_items.append(item)

        return ChangeReport(
            new_items=new_items,
            modified_items=modified_items,
            total_scraped=len(items),
            source=items[0].source if items else "",
        )

    def clear_change_flags(self) -> None:
        """Reset all change_flag fields to NULL after briefing generation."""
        with self._connect() as conn:
            conn.execute("UPDATE scraped_items SET change_flag = NULL")

    def get_items_by_source(self, source: str) -> list[dict]:
        """Return all items for a given source as dicts."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM scraped_items WHERE source = ? "
                "ORDER BY due_date ASC",
                (source,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_pending_assignments(self) -> list[dict]:
        """Return assignments that haven't been submitted yet."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM scraped_items "
                "WHERE item_type = 'assignment' "
                "AND (status IS NULL OR status NOT IN ('submitted', 'graded')) "
                "ORDER BY due_date ASC",
            ).fetchall()
            return [dict(r) for r in rows]

    def search_items(self, query: str, limit: int = 20) -> list[dict]:
        """Full-text search across scraped items for RAG queries."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT s.* FROM scraped_items s
                   JOIN scraped_items_fts f ON s.id = f.rowid
                   WHERE scraped_items_fts MATCH ?
                   ORDER BY rank
                   LIMIT ?""",
                (query, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    # -- grade_weights --------------------------------------------------------

    def save_grade_weights(self, weights: list[GradeWeight]) -> int:
        """Insert grade weights for a course. Returns count inserted."""
        with self._connect() as conn:
            for w in weights:
                conn.execute(
                    """INSERT INTO grade_weights
                       (course, component, weight, type, semester)
                       VALUES (?, ?, ?, ?, ?)""",
                    (w.course, w.component, w.weight, w.type, w.semester),
                )
            return len(weights)

    def get_grade_weights(self, course: str, semester: str) -> list[dict]:
        """Return grade weights for a specific course and semester."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM grade_weights WHERE course = ? AND semester = ?",
                (course, semester),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_all_grade_weights(self, semester: str) -> list[dict]:
        """Return all grade weights for a semester."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM grade_weights WHERE semester = ? "
                "ORDER BY course, weight DESC",
                (semester,),
            ).fetchall()
            return [dict(r) for r in rows]

    # -- briefings ------------------------------------------------------------

    def save_briefing(
        self,
        briefing: Briefing,
        html: str,
    ) -> int:
        """Save a generated briefing. Returns the row id."""
        content_json = json.dumps({
            "type": briefing.type,
            "generated_at": briefing.generated_at,
            "urgent": [vars(i) for i in briefing.urgent],
            "upcoming": [vars(i) for i in briefing.upcoming],
            "announcements": [vars(i) for i in briefing.announcements],
            "email_highlights": [vars(i) for i in briefing.email_highlights],
            "summary": briefing.summary,
        })

        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO briefings
                   (type, content_json, content_html, generated_at)
                   VALUES (?, ?, ?, ?)""",
                (briefing.type, content_json, html, briefing.generated_at),
            )
            return cursor.lastrowid  # type: ignore[return-value]

    def mark_briefing_delivered(self, briefing_id: int) -> None:
        """Set the delivered_at timestamp on a briefing."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE briefings SET delivered_at = ? WHERE id = ?",
                (self._now(), briefing_id),
            )

    def get_latest_briefing(self, briefing_type: str) -> dict | None:
        """Return the most recent briefing of the given type."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM briefings WHERE type = ? "
                "ORDER BY generated_at DESC LIMIT 1",
                (briefing_type,),
            ).fetchone()
            return dict(row) if row else None

    # -- scrape_log -----------------------------------------------------------

    def log_scrape_start(self, source: str) -> int:
        """Log the start of a scrape run. Returns the log id."""
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO scrape_log (started_at, source) VALUES (?, ?)",
                (self._now(), source),
            )
            return cursor.lastrowid  # type: ignore[return-value]

    def log_scrape_end(
        self,
        log_id: int,
        items_found: int,
        items_new: int,
        items_modified: int,
        error: str | None = None,
    ) -> None:
        """Update a scrape log entry with results."""
        with self._connect() as conn:
            conn.execute(
                """UPDATE scrape_log
                   SET finished_at = ?, items_found = ?,
                       items_new = ?, items_modified = ?, error = ?
                   WHERE id = ?""",
                (self._now(), items_found, items_new, items_modified, error, log_id),
            )

    def get_recent_scrape_logs(self, limit: int = 10) -> list[dict]:
        """Return the most recent scrape log entries."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM scrape_log ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
