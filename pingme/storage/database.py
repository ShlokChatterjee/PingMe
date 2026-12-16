"""SQLite access: connections, migrations, and the queries other modules share."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from pingme.storage.models import ChangeRecord, SourceStatus, StoredItem
from pingme.storage.schema import migrate

_ITEM_COLUMNS = (
    "id, source, item_type, item_id, link_key, course, title, body, sender, due_date, "
    "status, metadata, first_seen_at, last_seen_at, removed_at"
)


def row_to_item(row: sqlite3.Row) -> StoredItem:
    return StoredItem(
        id=row["id"],
        source=row["source"],
        item_type=row["item_type"],
        item_id=row["item_id"],
        link_key=row["link_key"],
        course=row["course"],
        title=row["title"],
        body=row["body"],
        sender=row["sender"],
        due_date=row["due_date"],
        status=row["status"],
        metadata=json.loads(row["metadata"] or "{}"),
        first_seen_at=row["first_seen_at"],
        last_seen_at=row["last_seen_at"],
        removed_at=row["removed_at"],
    )


STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "by",
        "do",
        "does",
        "for",
        "from",
        "has",
        "have",
        "how",
        "i",
        "in",
        "is",
        "it",
        "its",
        "me",
        "my",
        "of",
        "on",
        "or",
        "s",
        "so",
        "t",
        "that",
        "the",
        "this",
        "to",
        "was",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "you",
        "your",
        "due",
        "about",
        "there",
    ]
)


def fts_query(text: str) -> str | None:
    """Turn free text into a safe FTS5 query.

    Every word is quoted, so quotes, apostrophes and operators in user text never
    reach FTS5 syntax. Filler words are dropped and the rest are OR-ed; bm25 ranks
    items matching more words first.
    """
    words = re.findall(r"\w+", text.lower())
    terms = [w for w in words if w not in STOPWORDS] or words
    if not terms:
        return None
    return " OR ".join(f'"{w}"' for w in dict.fromkeys(terms))


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """A connection that commits on success and rolls back on error."""
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialise(self) -> int:
        """Create or upgrade the schema; return its version. Safe to call repeatedly."""
        with self.connect() as conn:
            return migrate(conn)

    # -- items ---------------------------------------------------------------

    def get_item(self, source: str, item_id: str) -> StoredItem | None:
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT {_ITEM_COLUMNS} FROM scraped_items WHERE source = ? AND item_id = ?",
                (source, item_id),
            ).fetchone()
        return row_to_item(row) if row else None

    def get_items_by_ids(self, ids: list[int]) -> list[StoredItem]:
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT {_ITEM_COLUMNS} FROM scraped_items WHERE id IN ({marks})", ids
            ).fetchall()
        return [row_to_item(r) for r in rows]

    def items(
        self,
        source: str | None = None,
        item_type: str | None = None,
        include_removed: bool = False,
    ) -> list[StoredItem]:
        sql = f"SELECT {_ITEM_COLUMNS} FROM scraped_items WHERE 1 = 1"
        params: list[Any] = []
        if source:
            sql += " AND source = ?"
            params.append(source)
        if item_type:
            sql += " AND item_type = ?"
            params.append(item_type)
        if not include_removed:
            sql += " AND removed_at IS NULL"
        sql += " ORDER BY id"
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [row_to_item(r) for r in rows]

    def items_due_between(self, start: str, end: str) -> list[StoredItem]:
        """Items (not removed) with start <= due_date < end, both UTC ISO strings."""
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT {_ITEM_COLUMNS} FROM scraped_items "
                "WHERE removed_at IS NULL AND due_date IS NOT NULL "
                "AND due_date >= ? AND due_date < ? ORDER BY due_date, id",
                (start, end),
            ).fetchall()
        return [row_to_item(r) for r in rows]

    def emails_since(self, since: str, until: str | None = None) -> list[StoredItem]:
        """Emails first seen in [since, until)."""
        sql = (
            f"SELECT {_ITEM_COLUMNS} FROM scraped_items "
            "WHERE item_type = 'email' AND first_seen_at >= ?"
        )
        params: list[Any] = [since]
        if until:
            sql += " AND first_seen_at < ?"
            params.append(until)
        with self.connect() as conn:
            rows = conn.execute(sql + " ORDER BY first_seen_at, id", params).fetchall()
        return [row_to_item(r) for r in rows]

    def search(self, text: str, limit: int = 20) -> list[StoredItem]:
        query = fts_query(text)
        if query is None:
            return []
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT {', '.join('s.' + c.strip() for c in _ITEM_COLUMNS.split(','))} "
                "FROM scraped_items_fts f JOIN scraped_items s ON s.id = f.rowid "
                "WHERE scraped_items_fts MATCH ? ORDER BY bm25(scraped_items_fts) LIMIT ?",
                (query, limit),
            ).fetchall()
        return [row_to_item(r) for r in rows]

    # -- changes -------------------------------------------------------------

    def changes_since(self, since: str, until: str | None = None) -> list[ChangeRecord]:
        """Changes detected in [since, until), oldest first, joined with their items."""
        sql = (
            "SELECT c.id AS cid, c.item_id AS iid, c.change_type, c.field, c.old_value, "
            "c.new_value, c.detected_at, s.source, s.item_type, s.item_id AS sid, "
            "s.link_key, s.title, s.course, s.due_date "
            "FROM item_changes c JOIN scraped_items s ON s.id = c.item_id "
            "WHERE c.detected_at >= ?"
        )
        params: list[Any] = [since]
        if until:
            sql += " AND c.detected_at < ?"
            params.append(until)
        with self.connect() as conn:
            rows = conn.execute(sql + " ORDER BY c.detected_at, c.id", params).fetchall()
        return [
            ChangeRecord(
                id=r["cid"],
                item_id=r["iid"],
                change_type=r["change_type"],
                field=r["field"],
                old_value=r["old_value"],
                new_value=r["new_value"],
                detected_at=r["detected_at"],
                source=r["source"],
                item_type=r["item_type"],
                source_item_id=r["sid"],
                link_key=r["link_key"],
                title=r["title"],
                course=r["course"],
                due_date=r["due_date"],
            )
            for r in rows
        ]

    # -- briefings -----------------------------------------------------------

    def save_briefing(
        self,
        brief_type: str,
        content: dict[str, Any],
        html: str,
        changes_since: str,
        generated_at: str,
    ) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO briefings (type, content_json, content_html, changes_since, "
                "generated_at) VALUES (?, ?, ?, ?, ?)",
                (brief_type, json.dumps(content), html, changes_since, generated_at),
            )
            return int(cur.lastrowid)

    def mark_briefing_delivered(self, briefing_id: int, delivered_at: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE briefings SET delivered_at = ? WHERE id = ?", (delivered_at, briefing_id)
            )

    def last_delivered_briefing(self, brief_type: str) -> sqlite3.Row | None:
        """The most recently delivered briefing of this type; it bounds the change window."""
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM briefings WHERE type = ? AND delivered_at IS NOT NULL "
                "ORDER BY generated_at DESC, id DESC LIMIT 1",
                (brief_type,),
            ).fetchone()

    def get_briefing(self, briefing_id: int) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute("SELECT * FROM briefings WHERE id = ?", (briefing_id,)).fetchone()

    # -- source status -------------------------------------------------------

    def get_source_status(self, source: str) -> SourceStatus:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM source_status WHERE source = ?", (source,)).fetchone()
        if row is None:
            return SourceStatus(source=source, known=False)
        return SourceStatus(
            source=row["source"],
            state=row["state"],
            last_success_at=row["last_success_at"],
            last_attempt_at=row["last_attempt_at"],
            expired_at=row["expired_at"],
            notified_at=row["notified_at"],
            consecutive_failures=row["consecutive_failures"],
            last_error=row["last_error"],
            cursor=row["cursor"],
        )

    def all_source_statuses(self) -> list[SourceStatus]:
        with self.connect() as conn:
            names = [r[0] for r in conn.execute("SELECT source FROM source_status ORDER BY source")]
        return [self.get_source_status(n) for n in names]

    def save_source_status(self, status: SourceStatus) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO source_status (source, state, last_success_at, last_attempt_at, "
                "expired_at, notified_at, consecutive_failures, last_error, cursor) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (source) DO UPDATE SET state = excluded.state, "
                "last_success_at = excluded.last_success_at, "
                "last_attempt_at = excluded.last_attempt_at, expired_at = excluded.expired_at, "
                "notified_at = excluded.notified_at, "
                "consecutive_failures = excluded.consecutive_failures, "
                "last_error = excluded.last_error, cursor = excluded.cursor",
                (
                    status.source,
                    status.state,
                    status.last_success_at,
                    status.last_attempt_at,
                    status.expired_at,
                    status.notified_at,
                    status.consecutive_failures,
                    status.last_error,
                    status.cursor,
                ),
            )

    # -- scrape log ----------------------------------------------------------

    def start_scrape(self, source: str, started_at: str) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO scrape_log (started_at, source) VALUES (?, ?)", (started_at, source)
            )
            return int(cur.lastrowid)

    def finish_scrape(
        self,
        log_id: int,
        finished_at: str,
        found: int = 0,
        new: int = 0,
        modified: int = 0,
        removed: int = 0,
        error: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE scrape_log SET finished_at = ?, items_found = ?, items_new = ?, "
                "items_modified = ?, items_removed = ?, error = ? WHERE id = ?",
                (finished_at, found, new, modified, removed, error, log_id),
            )

    def last_ingestion_at(self) -> str | None:
        """When the most recent ingestion attempt of any source finished."""
        with self.connect() as conn:
            row = conn.execute("SELECT MAX(finished_at) FROM scrape_log").fetchone()
        return row[0] if row else None

    def table_names(self) -> set[str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger')"
            ).fetchall()
        return {r[0] for r in rows}
