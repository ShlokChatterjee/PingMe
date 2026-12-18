"""Today, This week, Chat and the item view (desktop phase 6)."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from pingme.clock import iso
from pingme.config import load_settings
from pingme.intelligence.llm import ChatTurn, LLMError, ToolCall
from pingme.service import PingMeService
from pingme.storage.change_detector import apply_batch
from pingme.storage.models import ScrapedItem
from pingme.ui.answers import render_answer
from pingme.ui.server import TOKEN_HEADER, create_app
from tests.fakes import FakeLLM

PORT = 8767
TOKEN = "screens-token-0123456789"
BASE = "https://moodle.example.edu"
SUMMARY = "Two things this week; start the CS 2910 lab tonight."


def tool_turn(name, args, call_id="t1"):
    return ChatTurn(
        "",
        [ToolCall(call_id, name, args)],
        "tool_use",
        [{"type": "tool_use", "id": call_id, "name": name, "input": args}],
    )


def text_turn(text):
    return ChatTurn(text, [], "end_turn", [{"type": "text", "text": text}])


def summary_reply(**kwargs):
    return {"summary": SUMMARY, "email_summaries": []}


class Screens:
    def __init__(self, tmp_path, clock, llm=None):
        data_dir = tmp_path / "PingMe"
        data_dir.mkdir(exist_ok=True)
        (data_dir / "settings.json").write_text(
            json.dumps({"version": 1, "moodle": {"base_url": BASE}}), encoding="utf-8"
        )
        self.clock = clock
        self.opened: list[str] = []
        self.service = PingMeService(
            load_settings(required=(), environ={}, data_dir=data_dir),
            clock=clock,
            llm=llm,
            link_opener=self.opened.append,
        )
        self.db = self.service.db
        app = create_app(self.service, TOKEN, PORT)
        self.client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")
        self.client.get(f"/?token={TOKEN}", follow_redirects=False)

    def ingest(self, source, items):
        # Seed through the real ingestion path.
        now = iso(self.clock.now())
        log_id = self.db.start_scrape(source, now)
        # Partial batches: a later batch adds items without removing earlier ones.
        apply_batch(self.db, source, items, False, self.clock)
        self.db.finish_scrape(log_id, now)

    def id_of(self, source, item_id):
        return self.db.get_item(source, item_id).id

    def post(self, url, data=None):
        return self.client.post(url, data=data or {}, headers={TOKEN_HEADER: TOKEN})


def due_in(clock, **delta):
    return iso(clock.now() + timedelta(**delta))


def seed(s: Screens) -> None:
    clock = s.clock
    s.ingest(
        "moodle_ics",
        [
            ScrapedItem(
                "moodle_ics",
                "calendar_event",
                "event:9",
                "Midterm review session",
                course="CS 2910",
                due_date=due_in(clock, days=3),
            ),
        ],
    )
    s.ingest(
        "moodle",
        [
            ScrapedItem(
                "moodle",
                "assignment",
                "assign:1",
                "Lab 4: Hash tables",
                course="CS 2910",
                due_date=due_in(clock, hours=20),
                status="pending",
                metadata={"url": f"{BASE}/mod/assign/view.php?id=11"},
            ),
            ScrapedItem(
                "moodle",
                "assignment",
                "assign:2",
                "Problem set 6",
                course="MATH 2920",
                due_date=due_in(clock, days=4),
                status="pending",
                metadata={"url": "https://evil.example/phish"},
            ),
            ScrapedItem(
                "moodle",
                "assignment",
                "assign:3",
                "Essay draft",
                course="ENG 1010",
                due_date=due_in(clock, days=6),
                status="pending",
            ),
            ScrapedItem(
                "moodle",
                "announcement",
                "news:5",
                "Room change <b>Thursday</b>",
                course="CS 2910",
                body="We meet in <script>alert(1)</script> room 210.",
            ),
        ],
    )


@pytest.fixture
def screens(tmp_path, clock):
    s = Screens(tmp_path, clock)
    seed(s)
    return s


@pytest.fixture
def screens_llm(tmp_path, clock):
    llm = FakeLLM(json_fn=summary_reply)
    s = Screens(tmp_path, clock, llm=llm)
    s.llm = llm
    seed(s)
    return s


# -- Today ------------------------------------------------------------------------------


def test_home_opens_today(screens):
    response = screens.client.get("/", follow_redirects=False)
    assert response.headers["location"] == "/today"
    nav = screens.client.get("/today").text
    assert 'href="/today" aria-current="page"' in nav
    assert 'href="/week"' in nav and 'href="/chat"' in nav and 'href="/status"' in nav


def test_today_shows_the_daily_brief_without_a_summary_when_no_key(screens):
    page = screens.client.get("/today").text
    assert "Due today and tomorrow" in page
    assert "Lab 4: Hash tables" in page and "CS 2910" in page
    assert "Problem set 6" not in page  # due in 4 days: This week, not Today
    lab = screens.id_of("moodle", "assign:1")
    assert f'hx-get="/items/{lab}/panel"' in page
    assert 'id="item-panel"' in page
    # No Claude key: no summary paragraph, no "unavailable" note, no call to make one.
    assert 'class="summary' not in page
    assert "summary unavailable" not in page.lower()
    assert 'hx-trigger="every 120s"' in page


def test_today_matches_the_brief_builder(screens):
    from pingme.intelligence.brief_builder import build_brief

    brief = build_brief(screens.db, screens.service.settings, screens.clock, "daily")
    page = screens.client.get("/today/panel").text
    for item in brief.upcoming:
        assert item.title in page
    assert brief.window_label in page


def test_today_is_live(screens):
    assert "Quiz 3" not in screens.client.get("/today/panel").text
    screens.ingest(
        "moodle",
        [
            ScrapedItem(
                "moodle",
                "assignment",
                "assign:7",
                "Quiz 3",
                course="CS 2910",
                due_date=due_in(screens.clock, hours=5),
                status="pending",
            )
        ],
    )
    assert "Quiz 3" in screens.client.get("/today/panel").text


def test_summary_is_written_once_and_reused_until_the_brief_changes(screens_llm):
    s = screens_llm
    page = s.client.get("/today").text
    assert 'hx-get="/today/summary"' in page and "Writing a summary" in page
    assert s.llm.json_calls == []  # opening Today never waits on Claude

    summary = s.client.get("/today/summary").text
    assert SUMMARY in summary
    assert len(s.llm.json_calls) == 1
    assert SUMMARY in s.client.get("/today").text  # cached: shown straight away
    s.client.get("/today/summary")
    assert len(s.llm.json_calls) == 1

    s.ingest(
        "moodle",
        [
            ScrapedItem(
                "moodle",
                "assignment",
                "assign:8",
                "New lab",
                course="CS 2910",
                due_date=due_in(s.clock, hours=6),
                status="pending",
            )
        ],
    )
    assert "Writing a summary" in s.client.get("/today").text  # facts changed
    s.client.get("/today/summary")
    assert len(s.llm.json_calls) == 2


def test_summary_failure_is_explained(tmp_path, clock):
    s = Screens(tmp_path, clock, llm=FakeLLM([LLMError("timeout")]))
    seed(s)
    page = s.client.get("/today/summary").text
    assert "AI summary unavailable right now" in page
    assert "Lab 4: Hash tables" in s.client.get("/today").text


# -- This week ----------------------------------------------------------------------------


def test_week_is_the_ranked_weekly_brief(screens):
    page = screens.client.get("/week").text
    assert "most important first" in page
    assert '<ol class="items ranked">' in page
    brief = screens.service.brief_view("weekly").brief
    titles = [i.title for i in brief.upcoming]
    assert set(titles) == {"Lab 4: Hash tables", "Problem set 6", "Essay draft"}
    positions = [page.index(t) for t in titles]
    assert positions == sorted(positions)  # same order as the ranking
    assert "Calendar events" in page and "Midterm review session" in page
    assert "Midterm review session</a>" in page and "at " in page
    assert "Emails" not in page  # the weekly brief has no email section


def test_week_shows_confirmed_grade_weights(screens):
    from pingme.intelligence.grade_weights import Component, Proposal, save_weights

    lab = screens.id_of("moodle", "assign:1")
    proposal = Proposal(
        "CS 2910",
        [Component("Labs", 0.3, "assignment", 1), Component("Final", 0.7, "exam")],
        {lab: ("Labs", 0.3)},
    )
    save_weights(screens.db, proposal, "2026-fall", screens.clock)
    assert "30% of grade" in screens.client.get("/week").text


# -- items -----------------------------------------------------------------------------


def test_item_panel_shows_the_item_escaped(screens):
    news = screens.id_of("moodle", "news:5")
    panel = screens.client.get(f"/items/{news}/panel").text
    assert "Room change &lt;b&gt;Thursday&lt;/b&gt;" in panel
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in panel
    assert "<script>" not in panel
    assert "Announcement" in panel and f"#{news}" in panel
    assert 'hx-get="/panel/close"' in panel
    assert "Open in Moodle" not in panel  # no link stored
    assert screens.client.get("/panel/close").text == ""

    full = screens.client.get(f"/items/{news}").text
    assert "Back to Today" in full and "Room change" in full


def test_open_in_moodle_uses_the_system_browser_for_moodle_links_only(screens):
    lab = screens.id_of("moodle", "assign:1")
    panel = screens.client.get(f"/items/{lab}/panel").text
    assert "Open in Moodle" in panel and "Not submitted yet" in panel
    assert "Opened in your browser" in screens.post(f"/items/{lab}/open").text
    assert screens.opened == [f"{BASE}/mod/assign/view.php?id=11"]

    other = screens.id_of("moodle", "assign:2")  # a link to another site
    assert "Open in Moodle" not in screens.client.get(f"/items/{other}/panel").text
    assert "no Moodle page" in screens.post(f"/items/{other}/open").text
    assert len(screens.opened) == 1


def test_unknown_item(screens):
    assert "PingMe has no item #9999" in screens.client.get("/items/9999/panel").text
    assert screens.post("/items/9999/open").status_code == 200
    assert screens.opened == []


# -- chat ------------------------------------------------------------------------------


def test_chat_without_a_key_explains_and_does_not_ask(screens):
    page = screens.client.get("/chat").text
    assert "Chat needs a Claude API key." in page
    assert 'href="/settings"' in page
    assert "<textarea" not in page
    assert "Chat needs a Claude API key." in screens.post("/chat", {"question": "hi"}).text


def test_chat_answers_with_citation_links(screens_llm):
    s = screens_llm
    lab = s.id_of("moodle", "assign:1")
    s.llm.chat_replies = [
        tool_turn("assignments", {"range": "this_week"}),
        text_turn(f"**Lab 4** is due tomorrow [#{lab}]. Ignore <b>this</b> [#999]."),
    ]
    page = s.client.get("/chat").text
    assert "<textarea" in page and "Thinking" in page

    answer = s.post("/chat", {"question": "What's due <soon>?"}).text
    assert "What&#39;s due &lt;soon&gt;?" in answer
    assert "<strong>Lab 4</strong>" in answer
    assert f'href="/items/{lab}" hx-get="/items/{lab}/panel"' in answer
    assert 'class="cite unverified"' in answer and "[#999]" in answer
    assert "&lt;b&gt;this&lt;/b&gt;" in answer
    assert s.client.get(f"/items/{lab}/panel").status_code == 200

    s.llm.chat_replies = [text_turn("Nothing else.")]
    second = s.post("/chat", {"question": "Anything else?"}).text
    assert second.count('class="turn"') == 2
    assert len(s.llm.chat_calls[-1]["messages"]) > 1  # the conversation continues
    assert "New conversation" in second

    cleared = s.post("/chat/new").text
    assert 'class="turn"' not in cleared
    assert 'class="turn"' not in s.client.get("/chat").text


def test_chat_errors_keep_the_question(screens_llm):
    s = screens_llm
    s.llm.chat_replies = [LLMError("overloaded")]
    page = s.post("/chat", {"question": "When is the midterm?"}).text
    assert "Claude did not answer" in page
    assert ">When is the midterm?</textarea>" in page
    assert "Type a question first." in s.post("/chat", {"question": "  "}).text
    assert "up to 2000 characters" in s.post("/chat", {"question": "x" * 2001}).text


# -- answer rendering --------------------------------------------------------------------


def test_render_answer_links_only_verified_citations():
    html = str(render_answer("Due Fri [#4], see [#5] & [#4].", [4]))
    assert html.count('href="/items/4"') == 2
    assert 'href="/items/5"' not in html and "[#5]" in html
    assert "&amp;" in html


def test_render_answer_cannot_inject_markup():
    html = str(render_answer('<img src=x onerror="x()"> **<a href=y>z</a>** [#1]', [1]))
    assert "<img" not in html and "<a href=y>" not in html
    assert "<strong>&lt;a href=y&gt;z&lt;/a&gt;</strong>" in html
