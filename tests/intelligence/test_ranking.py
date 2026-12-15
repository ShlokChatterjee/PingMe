from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from pingme.clock import iso
from pingme.intelligence.ranking import (
    MergedItem,
    attach_weights,
    confirmed_weights,
    find_crunches,
    merge_sources,
    rank,
)
from pingme.storage.database import Database
from pingme.storage.models import StoredItem

NOW = datetime(2026, 12, 14, 16, 0, tzinfo=UTC)


def due_in(hours: float) -> str:
    return iso(NOW + timedelta(hours=hours))


def task(title, hours, weight=None, status="pending", **kw):
    return MergedItem(
        title=title,
        course=kw.get("course", "CS 2910"),
        due_date=due_in(hours),
        item_type="assignment",
        status=status,
        item_ids=[kw.get("id", hash(title) % 10_000)],
        weight=weight,
    )


def stored(id, source, title, hours, link_key=None, status=None, course="CS 2910"):
    return StoredItem(
        id=id,
        source=source,
        item_type="assignment",
        item_id=f"{source}-{id}",
        title=title,
        course=course,
        due_date=due_in(hours),
        status=status,
        link_key=link_key,
    )


def test_weighted_item_outranks_unweighted_same_due():
    ranked = rank([task("Unweighted", 72), task("Heavy", 72, weight=0.20)], NOW)
    assert [i.title for i in ranked] == ["Heavy", "Unweighted"]


def test_without_weights_order_follows_due_date():
    ranked = rank([task("C", 100), task("A", 10), task("B", 50)], NOW)
    assert [i.title for i in ranked] == ["A", "B", "C"]


def test_ranking_deterministic():
    items = [task("X", 24), task("Y", 24)]
    assert [i.title for i in rank(items, NOW)] == [i.title for i in rank(items[::-1], NOW)]


def test_submitted_assignment_excluded():
    ranked = rank(
        [
            task("Done", 10, status="submitted"),
            task("Graded", 5, status="graded"),
            task("Open", 20),
        ],
        NOW,
    )
    assert [i.title for i in ranked] == ["Open"]


def test_three_items_within_40_hours_one_crunch():
    items = [task("A", 24), task("B", 40), task("C", 64)]
    crunches = find_crunches(items, NOW)
    assert len(crunches) == 1
    assert [i.title for i in crunches[0].items] == ["A", "B", "C"]
    assert "3 items due" in crunches[0].describe("America/Halifax")


def test_two_items_totalling_18_percent_is_a_crunch():
    crunches = find_crunches([task("A", 24, 0.10), task("B", 50, 0.08)], NOW)
    assert len(crunches) == 1
    assert crunches[0].total_weight == pytest.approx(0.18)
    assert "18% of your grade" in crunches[0].describe("America/Halifax")


def test_two_light_items_no_crunch():
    assert find_crunches([task("A", 24, 0.02), task("B", 50)], NOW) == []


def test_single_heavy_item_is_not_a_cluster():
    assert find_crunches([task("Final", 24, 0.40)], NOW) == []


def test_overlapping_windows_merge():
    items = [task(n, h) for n, h in [("A", 24), ("B", 40), ("C", 60), ("D", 80), ("E", 100)]]
    crunches = find_crunches(items, NOW)
    assert len(crunches) == 1
    assert len(crunches[0].items) == 5


def test_separate_clusters_stay_separate():
    items = [
        task(n, h) for n, h in [("A", 10), ("B", 20), ("C", 30), ("D", 200), ("E", 210), ("F", 220)]
    ]
    assert len(find_crunches(items, NOW)) == 2


def test_items_beyond_horizon_ignored():
    items = [task(n, h) for n, h in [("A", 250), ("B", 251), ("C", 252)]]
    assert find_crunches(items, NOW) == []


def test_linked_ics_and_moodle_pair_appears_once():
    items = [
        stored(1, "moodle", "A3: Linked Lists", 72, link_key="48211", status="pending"),
        stored(2, "moodle_ics", "A3: Linked Lists", 72, link_key="48211"),
        stored(3, "moodle_ics", "Reading week", 150),
    ]
    merged = merge_sources(items)
    assert len(merged) == 2
    a3 = next(m for m in merged if m.title.startswith("A3"))
    assert sorted(a3.item_ids) == [1, 2] and a3.status == "pending"


def test_unlinked_pair_matches_by_course_and_title():
    items = [
        stored(1, "moodle", "A2: Stacks", 10, status="submitted"),
        stored(2, "moodle_ics", "A2: Stacks", 10, link_key="999"),
    ]
    merged = merge_sources(items)
    assert len(merged) == 1
    assert rank(merged, NOW) == []  # submitted on Moodle, so the .ics copy is hidden too


def test_stale_moodle_prefers_ics_due_date():
    items = [
        stored(1, "moodle", "A3", 72, link_key="1"),
        stored(2, "moodle_ics", "A3", 24, link_key="1"),
    ]
    assert merge_sources(items)[0].due_date == due_in(72)
    assert merge_sources(items, moodle_stale=True)[0].due_date == due_in(24)


def test_ae7_unconfirmed_weights_contribute_nothing(tmp_path):
    db = Database(tmp_path / "t.db")
    db.initialise()
    now = iso(NOW)
    with db.connect() as conn:
        for item_id in (1, 2):
            conn.execute(
                "INSERT INTO scraped_items (id, source, item_type, item_id, title, first_seen_at, "
                "last_seen_at) VALUES (?, 'moodle', 'assignment', ?, ?, ?, ?)",
                (item_id, f"assign:{item_id}", f"A{item_id}", now, now),
            )
        conn.execute(
            "INSERT INTO grade_weights (id, course, component, weight, semester, confirmed_at) "
            "VALUES (1, 'CS', 'Assignments', 0.2, '2026-fall', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO grade_weights (id, course, component, weight, semester) "
            "VALUES (2, 'MATH', 'Assignments', 0.2, '2026-fall')"
        )
        conn.execute("INSERT INTO assignment_weights VALUES (1, 1, 0.1, ?)", (now,))
        conn.execute("INSERT INTO assignment_weights VALUES (2, 2, 0.1, NULL)")
    weights = confirmed_weights(db)
    assert weights == {1: 0.1}
    items = attach_weights([task("A1", 72, id=1), task("A2", 72, id=2)], weights)
    assert items[1].weight is None
    # Unweighted A2 falls back to urgency: same due, so it ranks below weighted A1.
    assert [i.title for i in rank(items, NOW)] == ["A1", "A2"]
