from __future__ import annotations

import sqlite3

import pytest

from pingme.storage.database import Database, fts_query
from pingme.storage.models import SourceStatus
from pingme.storage.schema import SCHEMA_VERSION

NOW = "2026-12-14T16:00:00+00:00"


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "test.db")
    database.initialise()
    return database


def insert_item(db, source="moodle", item_id="a1", title="A3: Linked Lists", body=None, **extra):
    cols = {
        "source": source,
        "item_type": extra.pop("item_type", "assignment"),
        "item_id": item_id,
        "title": title,
        "body": body,
        "first_seen_at": NOW,
        "last_seen_at": NOW,
        **extra,
    }
    with db.connect() as conn:
        conn.execute(
            f"INSERT INTO scraped_items ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            list(cols.values()),
        )


def test_initialise_is_idempotent(db):
    assert db.initialise() == SCHEMA_VERSION
    with db.connect() as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        count = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name = 'scraped_items'"
        ).fetchone()[0]
    assert version == SCHEMA_VERSION
    assert count == 1


def test_fresh_database_has_every_table_and_trigger(db):
    expected = {
        "scraped_items",
        "item_changes",
        "course_teachers",
        "sender_allowlist",
        "grade_weights",
        "assignment_weights",
        "briefings",
        "source_status",
        "scrape_log",
        "scraped_items_fts",
        "scraped_items_ai",
        "scraped_items_ad",
        "scraped_items_au",
    }
    assert expected <= db.table_names()


def test_duplicate_source_item_id_rejected(db):
    insert_item(db)
    with pytest.raises(sqlite3.IntegrityError):
        insert_item(db)
    insert_item(db, source="moodle_ics")  # same item_id, other source is fine


def test_fts_search_handles_quotes_and_punctuation(db):
    insert_item(db, title="A3: Linked Lists", body="Implement a doubly linked list")
    insert_item(db, item_id="a2", title="Midterm review", body="Chapters 1-4")
    results = db.search('what\'s due "A3"?')
    assert results == [] or all(r.item_id for r in results)  # no syntax error
    found = db.search('linked "lists"')
    assert [r.item_id for r in found] == ["a1"]
    assert db.search("?!") == []


def test_fts_follows_updates(db):
    insert_item(db, title="Old name")
    with db.connect() as conn:
        conn.execute("UPDATE scraped_items SET title = 'Renamed quiz' WHERE item_id = 'a1'")
    assert db.search("renamed")[0].item_id == "a1"
    assert db.search("old") == []


def test_fts_query_escaping():
    assert fts_query('what\'s "A3"?') == '"a3"'
    assert fts_query("linked lists linked") == '"linked" OR "lists"'
    assert fts_query("what is") == '"what" OR "is"'
    assert fts_query("  ") is None


def test_last_delivered_briefing_per_type(db):
    d1 = db.save_briefing(
        "daily", {}, "<p>", "2026-12-12T11:00:00+00:00", "2026-12-13T11:00:00+00:00"
    )
    db.mark_briefing_delivered(d1, "2026-12-13T11:00:05+00:00")
    db.save_briefing("daily", {}, "<p>", "2026-12-13T11:00:00+00:00", "2026-12-14T11:00:00+00:00")
    w1 = db.save_briefing(
        "weekly", {}, "<p>", "2026-12-06T23:00:00+00:00", "2026-12-14T12:00:00+00:00"
    )
    db.mark_briefing_delivered(w1, "2026-12-14T12:00:05+00:00")

    last_daily = db.last_delivered_briefing("daily")
    assert last_daily["id"] == d1
    assert db.last_delivered_briefing("weekly")["id"] == w1


def test_source_status_round_trip(db):
    assert db.get_source_status("gmail").known is False
    status = SourceStatus(
        source="gmail",
        state="failing",
        last_success_at="2026-12-14T10:00:00+00:00",
        last_attempt_at=NOW,
        consecutive_failures=3,
        last_error="timeout",
        cursor="1234",
    )
    db.save_source_status(status)
    loaded = db.get_source_status("gmail")
    assert loaded == status
    status.state = "valid"
    status.cursor = "1300"
    db.save_source_status(status)
    assert db.get_source_status("gmail").cursor == "1300"


def test_items_due_between_and_scrape_log(db):
    insert_item(db, item_id="a1", due_date="2026-12-15T03:59:00+00:00")
    insert_item(db, item_id="a2", due_date="2026-12-20T03:59:00+00:00")
    insert_item(db, item_id="a3", due_date="2026-12-15T05:00:00+00:00", removed_at=NOW)
    due = db.items_due_between("2026-12-14T00:00:00+00:00", "2026-12-16T00:00:00+00:00")
    assert [i.item_id for i in due] == ["a1"]

    log_id = db.start_scrape("gmail", NOW)
    assert db.last_ingestion_at() is None
    db.finish_scrape(log_id, "2026-12-14T16:01:00+00:00", found=2, new=2)
    assert db.last_ingestion_at() == "2026-12-14T16:01:00+00:00"


def test_v1_database_upgrades_with_teacher_source(tmp_path):
    import sqlite3

    from pingme.storage.schema import MIGRATIONS, migrate

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("BEGIN;\n" + MIGRATIONS[0] + "\nPRAGMA user_version = 1;\nCOMMIT;")
    conn.execute(
        "INSERT INTO course_teachers (course, name, email, first_seen_at) "
        "VALUES ('CS 2910', 'Ada Lovelace', NULL, '2026-09-01T00:00:00+00:00')"
    )
    conn.commit()
    assert migrate(conn) == SCHEMA_VERSION
    row = conn.execute("SELECT source, role FROM course_teachers").fetchone()
    assert row == ("moodle", None)
    conn.close()
