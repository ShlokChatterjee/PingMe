from __future__ import annotations

from dataclasses import replace

import pytest

from pingme.clock import FixedClock, iso
from pingme.intelligence.brief_builder import build_brief, describe_move, render_text
from pingme.intelligence.llm import LLMError
from pingme.sender_list import mark_printed, store_teachers
from pingme.storage.change_detector import apply_batch
from pingme.storage.database import Database
from pingme.storage.models import ScrapedItem, SourceStatus, Teacher
from tests.fakes import FailingLLM, FakeLLM

TZ = "America/Halifax"
FRIDAY = "2026-12-19T03:59:00+00:00"  # Fri Dec 18 23:59 local
WEDNESDAY = "2026-12-17T03:59:00+00:00"  # Wed Dec 16 23:59 local


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "t.db")
    database.initialise()
    return database


@pytest.fixture
def cfg(settings):
    return settings


def ingest(db, clock, source, items, complete=True):
    log_id = db.start_scrape(source, iso(clock.now()))
    apply_batch(db, source, items, complete, clock)
    db.finish_scrape(log_id, iso(clock.now()))


def a3(due=FRIDAY, source="moodle", item_id="assign:5001", link="48211"):
    return ScrapedItem(
        source=source,
        item_type="assignment",
        item_id=item_id,
        title="A3: Linked Lists",
        course="CS 2910",
        due_date=due,
        status="pending" if source == "moodle" else None,
        link_key=link,
    )


def deliver(db, brief):
    bid = db.save_briefing(brief.type, brief.to_dict(), "", brief.changes_since, brief.generated_at)
    db.mark_briefing_delivered(bid, brief.generated_at)


def test_ae1_move_appears_in_next_daily_and_weekly_independently(db, cfg):
    clock = FixedClock("2026-12-13T12:00:00Z")  # Sun
    ingest(db, clock, "moodle", [a3()])
    clock.set("2026-12-14T11:00:00Z")  # Mon 07:00 local
    deliver(db, build_brief(db, cfg, clock, "daily"))

    clock.set("2026-12-15T18:00:00Z")  # Tue: professor moves A3
    ingest(db, clock, "moodle", [a3(due=WEDNESDAY)])

    clock.set("2026-12-16T11:00:00Z")  # Wed 07:00 local
    daily = build_brief(db, cfg, clock, "daily")
    text = render_text(daily)
    assert "A3: Linked Lists [CS 2910]: moved from Fri to Wed" in text
    deliver(db, daily)

    clock.set("2026-12-16T15:00:00Z")
    assert build_brief(db, cfg, clock, "daily").changes == []  # already reported in daily

    clock.set("2026-12-20T23:00:00Z")  # Sun 19:00 local
    weekly = build_brief(db, cfg, clock, "weekly")
    assert [c.detail for c in weekly.changes] == ["moved from Fri to Wed"]


def test_ae2_expired_moodle_noted_with_local_time(db, cfg):
    clock = FixedClock("2026-12-15T11:00:00Z")  # 07:00 local
    db.save_source_status(
        SourceStatus(
            source="moodle",
            state="expired",
            expired_at="2026-12-15T06:00:00+00:00",  # 02:00 local
            last_success_at="2026-12-15T03:00:00+00:00",
        )
    )
    brief = build_brief(db, cfg, clock, "daily", FailingLLM())
    assert brief.stale_sources[0].startswith("Moodle stale since 2:00 AM")
    assert "relogin" in brief.stale_sources[0]


def test_ae3_ics_only_change_surfaces(db, cfg):
    clock = FixedClock("2026-12-13T12:00:00Z")
    ingest(db, clock, "moodle_ics", [a3(source="moodle_ics", item_id="48211@m")])
    clock.set("2026-12-14T12:00:00Z")
    ingest(db, clock, "moodle_ics", [a3(due=WEDNESDAY, source="moodle_ics", item_id="48211@m")])
    clock.set("2026-12-14T13:00:00Z")
    db.save_source_status(
        SourceStatus(source="moodle", state="expired", expired_at="2026-12-14T06:00:00+00:00")
    )
    brief = build_brief(db, cfg, clock, "daily")
    assert [c.detail for c in brief.changes] == ["moved from Fri to Wed"]


def test_change_seen_by_moodle_and_ics_appears_once(db, cfg):
    clock = FixedClock("2026-12-10T12:00:00Z")
    ingest(db, clock, "moodle", [a3()])
    ingest(db, clock, "moodle_ics", [a3(source="moodle_ics", item_id="48211@m")])
    clock.set("2026-12-14T12:00:00Z")
    ingest(db, clock, "moodle_ics", [a3(due=WEDNESDAY, source="moodle_ics", item_id="48211@m")])
    ingest(db, clock, "moodle", [a3(due=WEDNESDAY)])
    clock.set("2026-12-14T13:00:00Z")
    brief = build_brief(db, cfg, clock, "daily")
    assert len(brief.changes) == 1
    assert len(build_brief(db, cfg, clock, "weekly").upcoming) == 1  # merged, not duplicated


def test_ae5_teacher_email_listed_under_course(db, cfg):
    clock = FixedClock("2026-12-15T11:00:00Z")
    store_teachers(db, {"MATH 2920": [Teacher("MATH 2920", "Jane Smith", "jsmith@upei.ca")]}, clock)
    mark_printed(db)
    clock.set("2026-12-15T01:00:00Z")
    email = ScrapedItem(
        source="gmail",
        item_type="email",
        item_id="<1@upei.ca>",
        title="PS7 moved",
        sender="jsmith@upei.ca",
        body="Problem Set 7 is now due Wednesday.",
        metadata={"sender_name": "Dr. Jane Smith"},
    )
    ingest(db, clock, "gmail", [email])
    clock.set("2026-12-15T11:00:00Z")
    llm = FakeLLM(
        [
            {
                "summary": "PS7 moved to Wednesday.",
                "email_summaries": [{"index": 0, "summary": "PS7 now due Wednesday."}],
            }
        ]
    )
    brief = build_brief(db, cfg, clock, "daily", llm)
    assert brief.email_highlights[0].course == "MATH 2920"
    assert brief.email_highlights[0].detail == "PS7 now due Wednesday."
    assert brief.summary == "PS7 moved to Wednesday."
    assert "<body>" in llm.json_calls[0]["prompt"]
    assert llm.json_calls[0]["model"] == cfg.brief_model
    assert brief.warnings == []  # teacher already in the rule list


def test_dst_day_window_includes_late_items(db, cfg):
    # Nov 1 2026: Halifax falls back at 02:00. 07:00 AST = 11:00 UTC.
    clock = FixedClock("2026-10-25T12:00:00Z")
    items = [
        replace(a3(due="2026-11-02T03:30:00Z", item_id="assign:1", link="1"), title="Today 23:30"),
        replace(a3(due="2026-11-03T03:30:00Z", item_id="assign:2", link="2"), title="Tmrw 23:30"),
        replace(a3(due="2026-11-03T04:30:00Z", item_id="assign:3", link="3"), title="Day after"),
    ]
    ingest(db, clock, "moodle", items)
    clock.set("2026-11-01T11:00:00Z")
    brief = build_brief(db, cfg, clock, "daily")
    assert [i.title for i in brief.upcoming] == ["Today 23:30", "Tmrw 23:30"]


def test_llm_timeout_still_builds_complete_brief(db, cfg):
    clock = FixedClock("2026-12-13T12:00:00Z")
    ingest(db, clock, "moodle", [a3(due="2026-12-15T03:59:00Z")])
    clock.set("2026-12-14T11:00:00Z")
    brief = build_brief(db, cfg, clock, "daily", FakeLLM([LLMError("timeout")]))
    assert brief.summary == "AI summary unavailable."
    assert brief.summary_available is False
    assert [i.title for i in brief.upcoming] == ["A3: Linked Lists"]
    assert [i.title for i in brief.urgent] == ["A3: Linked Lists"]
    assert "AI summary unavailable" in render_text(brief)


def test_empty_store_says_nothing_due(db, cfg, clock):
    text = render_text(build_brief(db, cfg, clock, "daily"))
    assert "Nothing is due today or tomorrow." in text
    assert "No changes." in text


def test_initial_load_not_reported_as_new_but_later_items_are(db, cfg):
    clock = FixedClock("2026-12-14T10:00:00Z")
    ingest(db, clock, "moodle", [a3()])
    clock.set("2026-12-14T11:00:00Z")
    brief = build_brief(db, cfg, clock, "daily")
    assert brief.changes == []
    assert any("started tracking Moodle" in w for w in brief.warnings)
    deliver(db, brief)

    clock.set("2026-12-14T15:00:00Z")
    a4 = replace(a3(item_id="assign:5002", link="48300"), title="A4: Trees")
    ingest(db, clock, "moodle", [a3(), a4])
    clock.set("2026-12-15T11:00:00Z")
    brief = build_brief(db, cfg, clock, "daily")
    assert [(c.title, c.kind) for c in brief.changes] == [("A4: Trees", "new")]


def test_removed_assignment_listed(db, cfg):
    clock = FixedClock("2026-12-10T12:00:00Z")
    ingest(db, clock, "moodle", [a3()])
    clock.set("2026-12-14T12:00:00Z")
    ingest(db, clock, "moodle", [])
    clock.advance(minutes=5)
    brief = build_brief(db, cfg, clock, "daily")
    assert [c.detail for c in brief.changes] == ["removed from Moodle"]


def test_weekly_lists_events_and_crunch(db, cfg):
    clock = FixedClock("2026-12-10T12:00:00Z")
    tasks = [
        replace(a3(due=d, item_id=f"assign:{n}", link=str(n)), title=f"T{n}")
        for n, d in enumerate(
            ["2026-12-15T03:59:00Z", "2026-12-16T03:59:00Z", "2026-12-16T20:00:00Z"]
        )
    ]
    event = ScrapedItem(
        source="moodle_ics",
        item_type="calendar_event",
        item_id="e@m",
        title="Review session",
        course="CS 2910",
        due_date="2026-12-17T18:00:00Z",
    )
    ingest(db, clock, "moodle", tasks)
    ingest(db, clock, "moodle_ics", [event])
    clock.set("2026-12-13T23:00:00Z")
    brief = build_brief(db, cfg, clock, "weekly")
    assert [e.title for e in brief.events] == ["Review session"]
    assert len(brief.crunch_warnings) == 1 and "3 items due" in brief.crunch_warnings[0]


def test_describe_move_formats():
    assert describe_move(FRIDAY, WEDNESDAY, TZ) == "moved from Fri to Wed"
    assert (
        describe_move(FRIDAY, "2026-12-30T03:59:00Z", TZ) == "moved from Fri Dec 18 to Tue Dec 29"
    )
    assert describe_move(FRIDAY, "2026-12-18T21:00:00Z", TZ) == (
        "due time moved from 11:59 PM to 5:00 PM on Fri"
    )


def test_without_a_claude_key_the_brief_has_no_summary_paragraph(db, cfg):
    from pingme.delivery.email_sender import render_brief

    clock = FixedClock("2026-12-13T12:00:00Z")
    ingest(db, clock, "moodle", [a3(due="2026-12-15T03:59:00Z")])
    clock.set("2026-12-14T11:00:00Z")
    brief = build_brief(db, cfg, clock, "daily", llm=None)
    assert brief.summary == "" and brief.summary_available is False
    _, html, text = render_brief(brief, cfg.timezone)
    assert "summary unavailable" not in text.lower()
    assert "summary unavailable" not in html.lower()
    assert text.startswith("PingMe Daily brief: ")
    assert text.splitlines()[2].startswith("Due today and tomorrow")
    assert "A3: Linked Lists" in text and "A3: Linked Lists" in html


def test_summary_from_claude_marks_the_brief_summarised(db, cfg):
    from pingme.intelligence.brief_builder import assemble_brief, summary_facts

    clock = FixedClock("2026-12-13T12:00:00Z")
    ingest(db, clock, "moodle", [a3(due="2026-12-15T03:59:00Z")])
    clock.set("2026-12-14T11:00:00Z")
    llm = FakeLLM([{"summary": "Finish A3 tonight.", "email_summaries": []}])
    brief = build_brief(db, cfg, clock, "daily", llm)
    assert (brief.summary, brief.summary_available) == ("Finish A3 tonight.", True)
    assert "Finish A3 tonight." in render_text(brief)

    unsummarised, emails = assemble_brief(db, cfg, clock, "daily")
    assert unsummarised.upcoming == brief.upcoming
    assert llm.json_calls[0]["prompt"] == summary_facts(unsummarised, emails)
