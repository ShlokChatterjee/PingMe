from __future__ import annotations

import pytest

from pingme.clock import FixedClock, iso
from pingme.intelligence.tools import ToolContext, ToolError, ids_in, resolve_range, run_tool
from pingme.storage.change_detector import apply_batch
from pingme.storage.database import Database
from pingme.storage.models import ScrapedItem


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "t.db")
    database.initialise()
    return database


@pytest.fixture
def ctx(db, settings):
    # Wed Dec 16 2026, 12:00 local
    return ToolContext(db, settings, FixedClock("2026-12-16T16:00:00Z"))


def task(n, due, course="CS 2910", status="pending", title=None):
    return ScrapedItem(
        "moodle",
        "assignment",
        f"assign:{n}",
        title or f"Task {n}",
        course=course,
        due_date=due,
        status=status,
        link_key=str(n),
    )


def load(db, items, source="moodle"):
    apply_batch(db, source, items, True, FixedClock("2026-12-01T12:00:00Z"))


def add_weight(db, item_id, weight):
    now = iso(FixedClock("2026-12-01T12:00:00Z").now())
    with db.connect() as conn:
        gid = conn.execute(
            "INSERT INTO grade_weights (course, component, weight, semester, confirmed_at) "
            "VALUES ('CS 2910', 'X', 1, '2026-fall', ?)",
            (now,),
        ).lastrowid
        conn.execute(
            "INSERT INTO assignment_weights VALUES (?, ?, ?, ?)", (item_id, gid, weight, now)
        )


def test_this_week_uses_local_monday_to_sunday(db, ctx):
    load(
        db,
        [
            task(1, "2026-12-14T05:00:00Z"),  # Mon 01:00 local: this week
            task(2, "2026-12-21T03:30:00Z"),  # Sun Dec 20 23:30 local: this week
            task(3, "2026-12-21T04:30:00Z"),  # Mon Dec 21 00:30 local: next week
            task(4, "2026-12-14T03:00:00Z"),  # Sun Dec 13 23:00 local: last week
        ],
    )
    result = run_tool(ctx, "assignments", {"range": "this_week"})
    assert [i["title"] for i in result["items"]] == ["Task 1", "Task 2"]
    assert result["range"] == "Mon Dec 14 to Sun Dec 20"
    assert result["items"][0]["due"] == "Mon Dec 14, 1:00 AM"


def test_assignments_filters_done_and_course(db, ctx):
    load(
        db,
        [
            task(1, "2026-12-17T03:59:00Z", status="submitted"),
            task(2, "2026-12-17T03:59:00Z", course="MATH 2920"),
        ],
    )
    assert run_tool(ctx, "assignments", {"range": "this_week"})["count"] == 1
    assert run_tool(ctx, "assignments", {"range": "this_week", "include_done": True})["count"] == 2
    assert run_tool(ctx, "assignments", {"range": "this_week", "course": "math2920"})["count"] == 1


def test_workload_finds_heaviest_week(db, ctx):
    load(
        db,
        [
            task(1, "2026-12-17T03:59:00Z"),
            task(2, "2026-12-18T03:59:00Z"),  # week of Dec 14
            task(3, "2026-12-29T03:59:00Z"),  # week of Dec 28: one heavy item
            task(4, "2026-12-23T03:59:00Z"),  # week of Dec 21
        ],
    )
    add_weight(db, db.get_item("moodle", "assign:3").id, 0.30)
    result = run_tool(ctx, "workload", {"range": "this_month"})
    assert result["heaviest"] == "week of Mon Dec 28"
    by_period = {p["period"]: p for p in result["periods"]}
    assert by_period["week of Mon Dec 14"]["count"] == 2
    assert by_period["week of Mon Dec 28"]["weight_percent"] == 30.0


def test_search_with_quotes_and_punctuation(db, ctx):
    load(db, [task(1, "2026-12-17T03:59:00Z", title="A3: Linked Lists")])
    result = run_tool(ctx, "search", {"query": 'what\'s due for "A3"?? (linked)'})
    assert [r["title"] for r in result["results"]] == ["A3: Linked Lists"]
    assert run_tool(ctx, "search", {"query": '"""'})["count"] == 0


def test_redact_removes_email_bodies(db, settings, ctx):
    email = ScrapedItem(
        "gmail",
        "email",
        "<1@upei.ca>",
        "Midterm room",
        sender="p@upei.ca",
        body="SECRET BODY TEXT",
        metadata={"received_at": "2026-12-16T13:00:00+00:00"},
    )
    apply_batch(db, "gmail", [email], False, FixedClock("2026-12-16T13:00:00Z"))
    assert run_tool(ctx, "emails", {})["emails"][0]["body"] == "SECRET BODY TEXT"
    redacted = ToolContext(db, settings, ctx.clock, redact=True)
    for name, args in (("emails", {}), ("search", {"query": "midterm"})):
        result = run_tool(redacted, name, args)
        assert "SECRET BODY TEXT" not in str(result)
        assert result["count"] == 1


def test_changes_tool_formats_moves(db, ctx):
    load(db, [task(1, "2026-12-19T03:59:00Z", title="A3")])
    apply_batch(
        db,
        "moodle",
        [task(1, "2026-12-17T03:59:00Z", title="A3")],
        True,
        FixedClock("2026-12-15T12:00:00Z"),
    )
    result = run_tool(ctx, "changes", {"days_back": 3})
    assert result["changes"][0]["change"] == "moved from Fri to Wed"


def test_custom_range_validation(ctx):
    start, end, label = resolve_range(ctx, "custom", "2026-12-20", "2026-12-21")
    assert (end - start).days == 2
    with pytest.raises(ToolError):
        resolve_range(ctx, "custom", "2026-12-21", "2026-12-20")
    with pytest.raises(ToolError):
        run_tool(ctx, "nope", {})


def test_ids_in_collects_nested_ids():
    assert ids_in({"items": [{"id": 1, "items": [{"id": 2}]}], "id": "x"}) == {1, 2}
