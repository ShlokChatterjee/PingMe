"""SQLite schema, versioned with `PRAGMA user_version`.

Append new migrations to MIGRATIONS; never edit one that has shipped.
"""

from __future__ import annotations

import sqlite3

_V1 = """
CREATE TABLE scraped_items (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source        TEXT NOT NULL,              -- 'moodle', 'moodle_ics', 'gmail'
    item_type     TEXT NOT NULL,              -- assignment, announcement, email, calendar_event
    item_id       TEXT NOT NULL,              -- source-specific unique id
    link_key      TEXT,                       -- Moodle event id, shared with moodle_ics rows
    course        TEXT,
    title         TEXT NOT NULL,
    body          TEXT,
    sender        TEXT,
    due_date      TEXT,                       -- UTC ISO 8601
    status        TEXT,                       -- 'pending', 'submitted', 'graded'
    metadata      TEXT NOT NULL DEFAULT '{}', -- JSON, never compared for changes
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    removed_at    TEXT,
    UNIQUE (source, item_id)
);
CREATE INDEX idx_items_due ON scraped_items (due_date);
CREATE INDEX idx_items_link ON scraped_items (link_key);
CREATE INDEX idx_items_type ON scraped_items (item_type, first_seen_at);

CREATE TABLE item_changes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id     INTEGER NOT NULL REFERENCES scraped_items (id),
    change_type TEXT NOT NULL,                -- 'new', 'modified', 'removed'
    field       TEXT,                         -- 'due_date', 'title', 'status'
    old_value   TEXT,
    new_value   TEXT,
    detected_at TEXT NOT NULL
);
CREATE INDEX idx_changes_detected ON item_changes (detected_at);

CREATE TABLE course_teachers (
    course       TEXT NOT NULL,
    name         TEXT NOT NULL,
    email        TEXT,
    in_rule_list INTEGER NOT NULL DEFAULT 0,  -- 1 if in the last printed sender list
    first_seen_at TEXT NOT NULL,
    warned_at    TEXT,                        -- new-teacher notification sent
    UNIQUE (course, name)
);

CREATE TABLE sender_allowlist (
    pattern TEXT PRIMARY KEY,                 -- address or domain, lower case
    label   TEXT
);

CREATE TABLE grade_weights (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    course       TEXT NOT NULL,
    component    TEXT NOT NULL,
    weight       REAL NOT NULL,               -- 0.20 for 20%
    type         TEXT,
    semester     TEXT NOT NULL,
    confirmed_at TEXT
);

CREATE TABLE assignment_weights (
    item_id         INTEGER NOT NULL REFERENCES scraped_items (id),
    grade_weight_id INTEGER NOT NULL REFERENCES grade_weights (id) ON DELETE CASCADE,
    weight          REAL NOT NULL,
    confirmed_at    TEXT,
    UNIQUE (item_id, grade_weight_id)
);

CREATE TABLE briefings (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    type          TEXT NOT NULL,              -- 'daily', 'weekly'
    content_json  TEXT NOT NULL,
    content_html  TEXT NOT NULL,
    changes_since TEXT NOT NULL,
    generated_at  TEXT NOT NULL,
    delivered_at  TEXT
);
CREATE INDEX idx_briefings_type ON briefings (type, delivered_at);

CREATE TABLE source_status (
    source               TEXT PRIMARY KEY,    -- 'moodle', 'moodle_ics', 'gmail'
    state                TEXT NOT NULL,       -- 'valid', 'expired', 'failing'
    last_success_at      TEXT,
    last_attempt_at      TEXT,
    expired_at           TEXT,
    notified_at          TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_error           TEXT,
    cursor               TEXT                 -- Gmail UID position
);

CREATE TABLE scrape_log (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at     TEXT NOT NULL,
    finished_at    TEXT,
    source         TEXT NOT NULL,
    items_found    INTEGER,
    items_new      INTEGER,
    items_modified INTEGER,
    items_removed  INTEGER,
    error          TEXT
);

CREATE VIRTUAL TABLE scraped_items_fts USING fts5 (
    title, body, course,
    content='scraped_items',
    content_rowid='id'
);

CREATE TRIGGER scraped_items_ai AFTER INSERT ON scraped_items BEGIN
    INSERT INTO scraped_items_fts (rowid, title, body, course)
    VALUES (new.id, new.title, new.body, new.course);
END;

CREATE TRIGGER scraped_items_ad AFTER DELETE ON scraped_items BEGIN
    INSERT INTO scraped_items_fts (scraped_items_fts, rowid, title, body, course)
    VALUES ('delete', old.id, old.title, old.body, old.course);
END;

CREATE TRIGGER scraped_items_au AFTER UPDATE ON scraped_items BEGIN
    INSERT INTO scraped_items_fts (scraped_items_fts, rowid, title, body, course)
    VALUES ('delete', old.id, old.title, old.body, old.course);
    INSERT INTO scraped_items_fts (rowid, title, body, course)
    VALUES (new.id, new.title, new.body, new.course);
END;
"""

# V2: teachers can also come from course outlines, which list emails Moodle hides
# from students. `source` keeps a Moodle scrape from deleting outline contacts.
_V2 = """
ALTER TABLE course_teachers ADD COLUMN source TEXT NOT NULL DEFAULT 'moodle';
ALTER TABLE course_teachers ADD COLUMN role TEXT;
"""

MIGRATIONS: list[str] = [_V1, _V2]

SCHEMA_VERSION = len(MIGRATIONS)


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations; return the resulting schema version. Idempotent."""
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    for version in range(current, len(MIGRATIONS)):
        conn.executescript(
            "BEGIN;\n" + MIGRATIONS[version] + f"\nPRAGMA user_version = {version + 1};\nCOMMIT;"
        )
    return conn.execute("PRAGMA user_version").fetchone()[0]
