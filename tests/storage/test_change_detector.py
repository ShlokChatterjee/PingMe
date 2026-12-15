from __future__ import annotations

import pytest

from pingme.storage.change_detector import apply_batch
from pingme.storage.database import Database
from pingme.storage.models import ScrapedItem

FRIDAY = "2026-12-19T03:59:00+00:00"  # Fri Dec 18, 23:59 Halifax
WEDNESDAY = "2026-12-17T03:59:00+00:00"  # Wed Dec 16, 23:59 Halifax


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "t.db")
    database.initialise()
    return database


def assignment(item_id="101", title="A3: Linked Lists", due=FRIDAY, **kw):
    return ScrapedItem(
        source=kw.pop("source", "moodle"),
        item_type="assignment",
        item_id=item_id,
        title=title,
        course="CS 2910",
        due_date=due,
        status=kw.pop("status", "pending"),
        **kw,
    )


def history(db):
    with db.connect() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT change_type, field, old_value, new_value FROM item_changes ORDER BY id"
            )
        ]


def test_new_items_recorded(db, clock):
    report = apply_batch(db, "moodle", [assignment()], complete=True, clock=clock)
    assert report.count("new") == 1
    assert history(db) == [
        {"change_type": "new", "field": None, "old_value": None, "new_value": None}
    ]


def test_ae1_due_date_move_records_one_change_with_both_values(db, clock):
    apply_batch(db, "moodle", [assignment()], complete=True, clock=clock)
    clock.advance(hours=3)
    report = apply_batch(db, "moodle", [assignment(due=WEDNESDAY)], complete=True, clock=clock)
    modified = [c for c in report.changes if c.change_type == "modified"]
    assert len(modified) == 1
    assert (modified[0].field, modified[0].old_value, modified[0].new_value) == (
        "due_date",
        FRIDAY,
        WEDNESDAY,
    )
    assert db.get_item("moodle", "101").due_date == WEDNESDAY


def test_ae4_complete_scrape_missing_item_marks_removed(db, clock):
    apply_batch(db, "moodle", [assignment(), assignment("102", "A4")], complete=True, clock=clock)
    report = apply_batch(db, "moodle", [assignment()], complete=True, clock=clock)
    assert report.count("removed") == 1
    assert db.get_item("moodle", "102").removed_at is not None
    assert history(db)[-1] == {
        "change_type": "removed",
        "field": None,
        "old_value": "A4",
        "new_value": None,
    }


def test_incomplete_scrape_never_removes(db, clock):
    apply_batch(db, "moodle", [assignment(), assignment("102", "A4")], complete=True, clock=clock)
    report = apply_batch(db, "moodle", [assignment()], complete=False, clock=clock)
    assert report.changes == []
    assert db.get_item("moodle", "102").removed_at is None


def test_ics_batch_never_removes(db, clock):
    ics = [assignment("e1", source="moodle_ics"), assignment("e2", source="moodle_ics")]
    apply_batch(db, "moodle_ics", ics, complete=True, clock=clock)
    report = apply_batch(db, "moodle_ics", ics[:1], complete=True, clock=clock)
    assert report.changes == []
    assert db.get_item("moodle_ics", "e2").removed_at is None


def test_whitespace_only_title_difference_is_not_a_change(db, clock):
    apply_batch(db, "moodle", [assignment()], complete=True, clock=clock)
    report = apply_batch(
        db, "moodle", [assignment(title="  A3:   Linked\nLists ")], complete=True, clock=clock
    )
    assert report.changes == []


def test_equivalent_timestamps_are_not_a_change(db, clock):
    apply_batch(db, "moodle", [assignment(due="2026-12-18T23:59:00-04:00")], True, clock)
    report = apply_batch(db, "moodle", [assignment(due="2026-12-19T03:59:00Z")], True, clock)
    assert report.changes == []


def test_body_only_edit_updates_without_change_row(db, clock):
    apply_batch(db, "moodle", [assignment(body="Posted 2 hours ago")], True, clock)
    report = apply_batch(
        db, "moodle", [assignment(body="Posted 5 hours ago", metadata={"x": 1})], True, clock
    )
    assert report.changes == []
    stored = db.get_item("moodle", "101")
    assert stored.body == "Posted 5 hours ago"
    assert stored.metadata == {"x": 1}


def test_removed_item_reappearing_is_new_again(db, clock):
    apply_batch(db, "moodle", [assignment()], True, clock)
    apply_batch(db, "moodle", [], True, clock)
    assert db.get_item("moodle", "101").removed_at is not None
    report = apply_batch(db, "moodle", [assignment()], True, clock)
    assert [c.change_type for c in report.changes] == ["new"]
    assert db.get_item("moodle", "101").removed_at is None


def test_status_and_title_changes_each_get_a_row(db, clock):
    apply_batch(db, "moodle", [assignment()], True, clock)
    report = apply_batch(
        db, "moodle", [assignment(title="A3: Linked Lists v2", status="Submitted")], True, clock
    )
    fields = sorted(c.field for c in report.changes)
    assert fields == ["status", "title"]
    assert db.get_item("moodle", "101").status == "submitted"


def test_batch_is_atomic(db, clock):
    bad = assignment()
    bad.metadata = {"unserialisable": object()}
    with pytest.raises(TypeError):
        apply_batch(db, "moodle", [assignment("100"), bad], True, clock)
    assert db.items() == []


def test_source_mismatch_rejected(db, clock):
    with pytest.raises(ValueError):
        apply_batch(db, "gmail", [assignment()], True, clock)


def test_removable_predicate_limits_removal(db, clock):
    apply_batch(db, "moodle", [assignment("assign:1"), assignment("quiz:2")], True, clock)
    report = apply_batch(
        db, "moodle", [], True, clock, removable=lambda item_id: item_id.startswith("assign:")
    )
    assert report.count("removed") == 1
    assert db.get_item("moodle", "quiz:2").removed_at is None
