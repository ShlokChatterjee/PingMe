from __future__ import annotations

import pytest

from pingme.sources.capture import Scrubber, capture, page_kind, write_capture
from pingme.sources.errors import SessionExpiredError
from tests.sources.test_moodle_parser import NOW, FakePage


@pytest.fixture
def moodle(fixtures_dir):
    def read(name):
        return (fixtures_dir / "moodle" / name).read_text(encoding="utf-8")

    return read


def test_capture_records_every_page_and_ajax_reply(moodle):
    result = capture(FakePage(moodle), NOW, "America/Halifax")
    names = {r.name for r in result.records}
    assert {
        "dashboard.html",
        "assign_index_101.html",
        "assign_index_202.html",
        "participants_101.html",
        "ajax_core_course_get_enrolled_courses_by_timeline_classification.json",
    } <= names
    assert result.error is None and result.scrape.complete


def test_written_capture_is_scrubbed(moodle, tmp_path):
    result = capture(FakePage(moodle), NOW, "America/Halifax")
    lines = write_capture(result, tmp_path)
    text = "".join(p.read_text(encoding="utf-8") for p in tmp_path.iterdir())
    for secret in ("Alan Turing", "Grace Hopper", "aturing@upei.ca", "Ab12Cd34Ef", 'id=11"'):
        assert secret not in text
    assert "@example.edu" in text and "SESSKEY" in text
    assert (tmp_path / "capture_report.txt").exists()
    assert any("CS 2910" in line and "teacher" in line for line in lines)


def test_scrubbed_capture_still_parses(moodle, tmp_path):
    """Scrubbing keeps the structure: the parser reads the scrubbed files the same way."""
    write_capture(capture(FakePage(moodle), NOW, "America/Halifax"), tmp_path)
    from pingme.sources.moodle_parser import parse_assignment_index, parse_participants

    items = parse_assignment_index(
        (tmp_path / "assign_index_101.html").read_text(encoding="utf-8"),
        "CS 2910",
        "America/Halifax",
    )
    teachers = parse_participants(
        (tmp_path / "participants_101.html").read_text(encoding="utf-8"), "CS 2910"
    )
    assert len(items) == len(
        parse_assignment_index(moodle("assign_index_cs2910.html"), "CS 2910", "America/Halifax")
    )
    assert teachers and all(t.name.startswith("Person ") for t in teachers)


def test_session_expiry_still_raises(moodle):
    class Expired(FakePage):
        def html(self):
            raise SessionExpiredError("redirected to a login page")

    with pytest.raises(SessionExpiredError):
        capture(Expired(moodle), NOW, "America/Halifax")


def test_scrubber_ignores_link_labels_and_is_consistent():
    s = Scrubber()
    s._add_name("View profile")
    s._add_name("Ada Lovelace")
    s._add_name("CS 2910")
    assert list(s.names) == ["Ada Lovelace"]
    once = s.scrub("ada lovelace <ada@upei.ca> ada@upei.ca")
    assert once == "Person 1 <person1@example.edu> person1@example.edu"


def test_page_kinds():
    assert page_kind("https://m.example/my/") == "dashboard"
    assert page_kind("https://m.example/mod/forum/view.php?id=3") == "forum"


def test_scrubber_catches_names_beside_initials_badges(moodle):
    from pingme.sources.capture import Recorded

    html = moodle("participants_upei.html")
    s = Scrubber()
    s.learn([Recorded("participants", "participants_101.html", html)])
    out = s.scrub(html)
    for name in ("Ada Lovelace", "Charles Babbage", "Sam Student"):
        assert name not in out
    assert ">AL<" not in out and ">PP<" in out


def test_scrubber_trusts_profile_links_with_unusual_names():
    from pingme.sources.capture import Recorded

    html = "".join(
        f'<a href="https://m/user/view.php?id={i}">{name}</a> wrote: hello {name}<br>'
        for i, name in enumerate(
            ["Robin (Rob) Quill", "Morgan Vale -", ". Tamsin", "Lee Park 2", "Noor Ash ..."]
        )
    )
    s = Scrubber()
    s.learn([Recorded("forum", "forum_1.html", html)])
    out = s.scrub(html)
    for leak in ("Robin", "Morgan Vale", "Tamsin", "Lee Park", "Noor Ash"):
        assert leak not in out, leak
    assert "View profile" not in s.names
