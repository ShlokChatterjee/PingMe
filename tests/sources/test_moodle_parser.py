from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from pingme.sources.errors import ParseError, SessionExpiredError
from pingme.sources.moodle_parser import (
    AjaxRefused,
    Selectors,
    default_selectors,
    is_removable,
    parse_action_events,
    parse_assignment_index,
    parse_course_links,
    parse_enrolled_courses,
    parse_news_forum,
    parse_news_forum_link,
    parse_participants,
    parse_sesskey,
    scrape_moodle,
    unwrap_ajax,
)

BASE = "https://moodle.example.edu"
NOW = datetime(2026, 12, 14, 16, 0, tzinfo=UTC)


@pytest.fixture
def moodle(fixtures_dir):
    def read(name):
        return (fixtures_dir / "moodle" / name).read_text(encoding="utf-8")

    return read


def test_enrolled_courses(moodle):
    courses = parse_enrolled_courses(moodle("enrolled_courses.json"))
    assert [(c.id, c.shortname) for c in courses] == [(101, "CS 2910"), (202, "MATH 2920")]


def test_action_events(moodle):
    items = parse_action_events(moodle("action_events.json"))
    a3 = next(i for i in items if i.link_key == "48211")
    assert a3.title == "A3: Linked Lists"
    assert a3.item_id == "assign:5001"
    assert a3.course == "CS 2910"
    assert a3.due_date == "2026-12-19T03:59:00+00:00"
    assert a3.item_type == "assignment"
    quiz = next(i for i in items if i.link_key == "48250")
    assert quiz.title == "Quiz 4" and quiz.item_id == "quiz:6010"


def test_refused_and_session_errors():
    with pytest.raises(AjaxRefused):
        unwrap_ajax('[{"error": true, "exception": {"errorcode": "servicenotavailable"}}]')
    with pytest.raises(SessionExpiredError):
        unwrap_ajax('[{"error": true, "exception": {"errorcode": "invalidsesskey"}}]')
    with pytest.raises(AjaxRefused):
        unwrap_ajax("<html>not json</html>")


def test_sesskey_and_course_links(moodle):
    html = moodle("dashboard.html")
    assert parse_sesskey(html) == "Ab12Cd34Ef"
    courses = parse_course_links(html, BASE)
    assert [(c.id, c.shortname) for c in courses] == [(101, "CS 2910"), (202, "MATH 2920")]


def test_assignment_index_statuses(moodle):
    items = {
        i.title: i for i in parse_assignment_index(moodle("assign_index_cs2910.html"), "CS 2910")
    }
    assert items["A3: Linked Lists"].status == "pending"
    assert items["A2: Stacks"].status == "submitted"
    assert items["A1: Arrays"].status == "graded"
    # Friday Dec 18 2026 23:59 in Halifax
    assert items["A3: Linked Lists"].due_date == "2026-12-19T03:59:00+00:00"
    assert items["A3: Linked Lists"].item_id == "assign:5001"


def test_empty_assignment_index(moodle):
    assert parse_assignment_index(moodle("assign_index_empty.html"), "CS 2910") == []


def test_news_forum(moodle):
    assert parse_news_forum_link(moodle("course_page.html"), BASE).endswith("id=7001")
    items = parse_news_forum(moodle("news_forum.html"), "CS 2910")
    assert len(items) == 2
    first = items[0]
    assert first.title == "A3 deadline moved to Wednesday"
    assert first.item_type == "announcement"
    assert first.item_id == "discussion:9001"
    assert first.metadata["author"] == "Dr. Alan Turing"
    assert first.metadata["posted_at"] == "2026-12-15T13:05:00+00:00"
    assert first.body is None  # relative "2 hours ago" text is never stored


def test_participants_teachers_with_and_without_email(moodle):
    teachers = parse_participants(moodle("participants.html"), "CS 2910")
    assert [(t.name, t.email) for t in teachers] == [
        ("Alan Turing", "aturing@upei.ca"),
        ("Grace Hopper", None),
    ]


def test_missing_selector_names_the_key(moodle):
    data = json.loads(json.dumps(default_selectors()._data))
    del data["participants"]["table"]
    with pytest.raises(ParseError, match="participants.table"):
        parse_participants(moodle("participants.html"), "CS 2910", Selectors(data))
    with pytest.raises(ParseError, match="participants.table"):
        parse_participants("<html><body>Changed layout</body></html>", "CS 2910")


def test_removable_prefixes():
    assert is_removable("assign:5001") and is_removable("discussion:9")
    assert not is_removable("quiz:6010")


class FakePage:
    """Serves fixtures by URL, like a logged-in browser would."""

    def __init__(self, moodle, refuse_ajax=False, broken_course=None):
        self.base_url = BASE
        self.moodle = moodle
        self.refuse_ajax = refuse_ajax
        self.broken_course = broken_course
        self.current = ""

    def goto(self, url):
        self.current = url
        return url

    def html(self):
        url = self.current
        if url.endswith("/my/"):
            return self.moodle("dashboard.html")
        if self.broken_course and f"id={self.broken_course}" in url and "assign" in url:
            return "<html><body>Unexpected page</body></html>"
        if "/mod/assign/index.php?id=101" in url:
            return self.moodle("assign_index_cs2910.html")
        if "/mod/assign/index.php?id=202" in url:
            return self.moodle("assign_index_math2920.html")
        if "/course/view.php" in url:
            return self.moodle("course_page.html")
        if "/mod/forum/view.php" in url:
            return self.moodle("news_forum.html")
        if "/user/index.php" in url:
            return self.moodle("participants.html")
        raise AssertionError(url)

    def ajax(self, sesskey, method, args):
        assert sesskey == "Ab12Cd34Ef"
        if self.refuse_ajax:
            return self.moodle("ajax_refused.json")
        if method.startswith("core_course"):
            return self.moodle("enrolled_courses.json")
        return self.moodle("action_events.json")


def test_full_scrape_merges_events_and_pages(moodle):
    result = scrape_moodle(FakePage(moodle), NOW)
    assert result.complete is True
    a3 = next(i for i in result.items if i.item_id == "assign:5001")
    assert a3.link_key == "48211" and a3.status == "pending"
    assert {i.item_id for i in result.items} >= {"assign:5000", "quiz:6010", "discussion:9001"}
    assert set(result.teachers) == {"CS 2910", "MATH 2920"}


def test_refused_ajax_falls_back_to_pages(moodle):
    result = scrape_moodle(FakePage(moodle, refuse_ajax=True), NOW)
    assert result.complete is True
    assert {i.course for i in result.items} == {"CS 2910", "MATH 2920"}
    assert all(i.link_key is None for i in result.items)


def test_one_course_failing_makes_scrape_incomplete(moodle):
    result = scrape_moodle(FakePage(moodle, broken_course=101), NOW)
    assert result.complete is False
    assert any("CS 2910" in e for e in result.errors)
    math = [i for i in result.items if i.course == "MATH 2920"]
    assert any(i.item_id == "assign:6001" for i in math)


def test_moodle5_activity_overview(moodle):
    items = parse_assignment_index(moodle("assign_overview.html"), "CS 2910")
    by_id = {i.item_id: i for i in items}
    assert list(by_id) == ["assign:7001", "assign:7002", "assign:7003", "assign:7004"]
    a1, a2, a3, reflection = by_id.values()
    assert a1.title == "A1: Big-O Warm-up"  # decorative icon dropped
    assert a2.title == "A2: Linked Lists"  # whitespace collapsed
    assert a1.due_date == "2026-09-21T18:50:00+00:00"  # 3:50 PM ADT
    assert (a1.status, a2.status, a3.status, reflection.status) == (
        "graded",
        "submitted",
        "pending",
        "pending",
    )
    assert reflection.due_date is None
    assert a1.metadata["grade"] == "18.00"
    assert a1.metadata["url"].endswith("view.php?id=7001")


def test_overview_without_assignments_section_is_empty(moodle):
    assert parse_assignment_index(moodle("assign_overview_none.html"), "Math Help") == []


def test_unknown_page_still_raises():
    with pytest.raises(ParseError):
        parse_assignment_index("<html><body>Unexpected page</body></html>", "X")


def test_course_names_are_unescaped():
    payload = [
        {
            "error": False,
            "data": {
                "courses": [
                    {
                        "id": 1,
                        "shortname": "Math Help Centre &amp;amp; Tutorial Assistants",
                        "fullname": "x",
                    }
                ]
            },
        }
    ]
    assert parse_enrolled_courses(payload)[0].shortname == "Math Help Centre & Tutorial Assistants"


def test_upei_participants_columns_found_by_header(moodle):
    from pingme.sources.moodle_parser import parse_participant_rows

    html = moodle("participants_upei.html")
    rows = parse_participant_rows(html)
    assert [p.name for p in rows] == ["Ada Lovelace", "Charles Babbage", "Sam Student"]
    # Roles come from the "Roles" header (c2), not Groups (c3, which says "Teacher Prep").
    assert [t.name for t in parse_participants(html, "CS 2910")] == [
        "Ada Lovelace",
        "Charles Babbage",
    ]
    assert all(t.email is None for t in parse_participants(html, "CS 2910"))


class TeacherPages:
    """A participants page per URL; `honour_filter` mimics Moodle applying roleid."""

    def __init__(self, moodle, honour_filter=True):
        self.base_url = BASE
        self.moodle = moodle
        self.honour = honour_filter
        self.urls = []

    def goto(self, url):
        self.urls.append(url)
        self.current = url
        return url

    def html(self):
        page = self.moodle("participants_upei.html")
        if not self.honour or "roleid" not in self.current:
            return page
        keep = "Ada Lovelace" if "roleid=3" in self.current else "Charles Babbage"
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(page, "html.parser")
        for row in soup.select("table#participants tbody tr"):
            if keep not in row.get_text():
                row.decompose()
        return str(soup)


def test_fetch_teachers_uses_role_filter(moodle):
    from pingme.sources.moodle_parser import Course, default_selectors, fetch_teachers

    page = TeacherPages(moodle)
    teachers = fetch_teachers(page, Course(101, "CS 2910", "CS 2910"), default_selectors())
    assert [t.name for t in teachers] == ["Ada Lovelace", "Charles Babbage"]
    assert page.urls == [
        f"{BASE}/user/index.php?id=101&roleid=3&perpage=100",
        f"{BASE}/user/index.php?id=101&roleid=4&perpage=100",
    ]


def test_ignored_filter_reads_teachers_from_the_same_page(moodle):
    """Moodle drops a role filter when nobody holds the role; no second request."""
    from pingme.sources.moodle_parser import Course, default_selectors, fetch_teachers

    page = TeacherPages(moodle, honour_filter=False)
    teachers = fetch_teachers(page, Course(101, "CS 2910", "CS 2910"), default_selectors())
    assert [t.name for t in teachers] == ["Ada Lovelace", "Charles Babbage"]
    assert len(page.urls) == 2
    assert all("roleid=" in url for url in page.urls)


def test_zero_participants_found_is_empty_not_an_error():
    from pingme.sources.moodle_parser import parse_participant_rows

    html = (
        '<div id="region-main"><p data-region="participant-count">0 participants found</p>'
        '<div class="alert alert-info">Nothing to display</div></div>'
    )
    assert parse_participant_rows(html) == []
    with pytest.raises(ParseError, match="participants.table"):
        parse_participant_rows("<html><body>Unexpected page</body></html>")
