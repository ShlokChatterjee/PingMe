from __future__ import annotations

import pytest

from pingme.clock import iso
from pingme.intelligence.grade_weights import (
    GradeImportError,
    choose_file,
    confirm_proposal,
    current_semester,
    format_proposal,
    propose_weights,
    save_weights,
    stored_weights,
)
from pingme.intelligence.llm import LLMError
from pingme.intelligence.ranking import confirmed_weights
from pingme.sources.outline_fetcher import extract_text, find_outline_candidates
from pingme.storage.database import Database
from pingme.storage.models import StoredItem
from tests.fakes import FakeLLM

MODEL = "claude-sonnet-5-5"


@pytest.fixture
def db(tmp_path, clock):
    database = Database(tmp_path / "t.db")
    database.initialise()
    now = iso(clock.now())
    with database.connect() as conn:
        for i in range(1, 6):
            conn.execute(
                "INSERT INTO scraped_items (id, source, item_type, item_id, title, course, "
                "first_seen_at, last_seen_at) VALUES (?, 'moodle', 'assignment', ?, ?, 'CS 2910', "
                "?, ?)",
                (i, f"assign:{i}", f"A{i}" if i < 5 else "Midterm", now, now),
            )
    return database


def assignments():
    return [
        StoredItem(
            id=i,
            source="moodle",
            item_type="assignment",
            item_id=f"assign:{i}",
            title=f"A{i}",
            course="CS 2910",
        )
        for i in range(1, 5)
    ]


GOOD = {
    "components": [
        {"name": "Assignments", "weight_percent": 20, "type": "assignment", "count": 4},
        {"name": "Midterm", "weight_percent": 30, "type": "exam", "count": 0},
        {"name": "Final exam", "weight_percent": 50, "type": "exam", "count": 0},
    ],
    "mapping": [{"assignment_id": i, "component": "Assignments"} for i in range(1, 5)],
}


def test_four_assignments_in_20_percent_get_5_percent_each():
    proposal = propose_weights(FakeLLM([GOOD]), MODEL, "CS 2910", "outline", assignments())
    assert proposal.problem is None
    assert [share for _, share in proposal.assignments.values()] == [pytest.approx(0.05)] * 4


def test_count_larger_than_posted_assignments_still_divides_by_count():
    data = {**GOOD, "mapping": GOOD["mapping"][:2]}
    proposal = propose_weights(FakeLLM([data]), MODEL, "CS 2910", "outline", assignments())
    assert proposal.assignments[1][1] == pytest.approx(0.05)


def test_breakdown_summing_to_70_is_flagged_and_not_saved(db, clock):
    data = {
        **GOOD,
        "components": GOOD["components"][:2]
        + [{"name": "Final exam", "weight_percent": 20, "type": "exam", "count": 0}],
    }
    proposal = propose_weights(FakeLLM([data]), MODEL, "CS 2910", "outline", assignments())
    assert "70%" in proposal.problem
    with pytest.raises(GradeImportError):
        save_weights(db, proposal, "2026-fall", clock)
    assert stored_weights(db) == []


def test_malformed_output_retries_once_then_fails_without_rows(db):
    bad = {
        "components": [{"name": "X", "weight_percent": "lots", "type": "exam", "count": 0}],
        "mapping": [],
    }
    llm = FakeLLM([bad, LLMError("not JSON")])
    with pytest.raises(GradeImportError):
        propose_weights(llm, MODEL, "CS 2910", "outline", assignments())
    assert len(llm.json_calls) == 2
    assert stored_weights(db) == []


def test_retry_succeeds_on_second_attempt():
    llm = FakeLLM([LLMError("timeout"), GOOD])
    assert propose_weights(llm, MODEL, "CS 2910", "o", assignments()).problem is None


def test_mapping_to_unknown_component_is_malformed():
    data = {**GOOD, "mapping": [{"assignment_id": 1, "component": "Labs"}]}
    with pytest.raises(GradeImportError):
        propose_weights(FakeLLM([data, data]), MODEL, "CS 2910", "o", assignments())


def test_confirmed_weights_reach_ranking_and_reimport_replaces(db, clock):
    proposal = propose_weights(FakeLLM([GOOD]), MODEL, "CS 2910", "o", assignments())
    save_weights(db, proposal, "2026-fall", clock)
    assert confirmed_weights(db) == {i: pytest.approx(0.05) for i in range(1, 5)}

    second = {
        **GOOD,
        "components": [
            {"name": "Assignments", "weight_percent": 40, "type": "assignment", "count": 4},
            {"name": "Final exam", "weight_percent": 60, "type": "exam", "count": 0},
        ],
    }
    proposal = propose_weights(FakeLLM([second]), MODEL, "CS 2910", "o", assignments())
    save_weights(db, proposal, "2026-fall", clock)
    assert len(stored_weights(db)) == 2
    assert confirmed_weights(db)[1] == pytest.approx(0.10)


def test_ae7_unconfirmed_save_contributes_nothing(db, clock):
    proposal = propose_weights(FakeLLM([GOOD]), MODEL, "CS 2910", "o", assignments())
    save_weights(db, proposal, "2026-fall", clock, confirmed=False)
    assert confirmed_weights(db) == {}


def test_two_candidate_files_prompt_user():
    asked, said = [], []
    answers = iter(["9", "2"])

    def ask(q):
        asked.append(q)
        return next(answers)

    assert choose_file(["Outline.pdf", "Syllabus v2.pdf"], ask, said.append) == 1
    assert len(asked) == 2
    assert choose_file(["Only.pdf"], ask, said.append) == 0
    assert choose_file(["a", "b"], lambda q: "s", said.append) is None


def test_confirm_flow_requires_edit_when_invalid():
    data = {**GOOD, "components": GOOD["components"][:2]}  # 50%
    proposal = propose_weights(FakeLLM([data]), MODEL, "CS 2910", "o", assignments())
    answers = iter(["c", "e", "40", "60", "c"])
    said = []
    assert confirm_proposal(proposal, lambda q: next(answers), said.append) is True
    assert any("Cannot save" in s for s in said)
    assert proposal.problem is None
    assert proposal.assignments[1][1] == pytest.approx(0.10)


def test_current_semester(clock):
    assert current_semester(clock.now()) == "2026-fall"


def test_outline_candidates_and_text(tmp_path):
    html = """
      <a href="/mod/resource/view.php?id=1"><span>Course Outline <span>File</span></span></a>
      <a href="/mod/resource/view.php?id=2">Lecture 1 slides</a>
      <a href="/mod/resource/view.php?id=3">Syllabus (updated)</a>
    """
    found = find_outline_candidates(html, "https://moodle.example.edu")
    assert [c.name for c in found] == ["Course Outline", "Syllabus (updated)"]
    assert found[0].url == "https://moodle.example.edu/mod/resource/view.php?id=1"

    outline = tmp_path / "outline.txt"
    outline.write_text("Assignments (4) - 20%\nFinal exam - 50%", encoding="utf-8")
    assert "Final exam" in extract_text(outline)


OUTLINE = (
    "CS 2910 Data Structures. Instructor: Dr. Ada Lovelace (ALovelace@upei.ca), office "
    "Cass 101. TA: Sam Helper, shelper@upei.ca. Assignments (4) 20%, Midterm 30%, Final 50%."
)


def test_contacts_keep_only_emails_written_in_the_outline():
    reply = dict(
        GOOD,
        contacts=[
            {"name": "Dr. Ada Lovelace", "email": "alovelace@upei.ca", "role": "instructor"},
            {"name": "Sam Helper", "email": "shelper@upei.ca", "role": "teaching_assistant"},
            {"name": "Guessed Person", "email": "gperson@upei.ca", "role": "other"},
            {"name": "No Address", "email": None, "role": "lab_instructor"},
        ],
    )
    proposal = propose_weights(
        FakeLLM(json_replies=[reply]), MODEL, "CS 2910", OUTLINE, assignments()
    )
    by_name = {c.name: c for c in proposal.contacts}
    assert by_name["Dr. Ada Lovelace"].email == "alovelace@upei.ca"  # case-insensitive match
    assert by_name["Sam Helper"].role == "teaching_assistant"
    assert by_name["Guessed Person"].email is None  # not in the outline: dropped
    assert by_name["No Address"].email is None
    assert proposal.dropped_emails == ["gperson@upei.ca"]
    assert all(c.source == "outline" and c.course == "CS 2910" for c in proposal.contacts)
    text = format_proposal(proposal)
    assert "Sam Helper <shelper@upei.ca> (teaching assistant)" in text
    assert "Ignored (not written in the outline): gperson@upei.ca" in text


def test_reply_without_contacts_still_parses():
    proposal = propose_weights(
        FakeLLM(json_replies=[GOOD]), MODEL, "CS 2910", OUTLINE, assignments()
    )
    assert proposal.contacts == [] and proposal.problem is None


def test_outline_names_with_typos_are_found():
    from pingme.sources.outline_fetcher import course_files

    html = (
        '<a href="/mod/resource/view.php?id=1">Math2910-2 F26Ouline File</a>'
        '<a href="/mod/resource/view.php?id=2">Exam 1 Formulas File</a>'
        '<a href="/mod/resource/view.php?id=3">Online quiz rules File</a>'
    )
    base = "https://moodle31.upei.ca"
    assert [c.name for c in find_outline_candidates(html, base)] == ["Math2910-2 F26Ouline"]
    assert len(course_files(html, base)) == 3
