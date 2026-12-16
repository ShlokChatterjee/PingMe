from __future__ import annotations

import pytest

from pingme.clock import FixedClock
from pingme.intelligence.chat_agent import ROUND_LIMIT_MESSAGE, ChatAgent, chat_loop
from pingme.intelligence.llm import ChatTurn, LLMError, ToolCall
from pingme.storage.change_detector import apply_batch
from pingme.storage.database import Database
from pingme.storage.models import ScrapedItem
from tests.fakes import FakeLLM


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "t.db")
    database.initialise()
    apply_batch(
        database,
        "moodle",
        [
            ScrapedItem(
                "moodle",
                "assignment",
                "assign:1",
                "A3: Linked Lists",
                course="CS 2910",
                due_date="2026-12-17T03:59:00Z",
                status="pending",
                link_key="1",
            )
        ],
        True,
        FixedClock("2026-12-01T12:00:00Z"),
    )
    return database


@pytest.fixture
def clock():
    return FixedClock("2026-12-16T16:00:00Z")


def tool_turn(name, args, call_id="t1"):
    return ChatTurn(
        "",
        [ToolCall(call_id, name, args)],
        "tool_use",
        [{"type": "tool_use", "id": call_id, "name": name, "input": args}],
    )


def text_turn(text):
    return ChatTurn(text, [], "end_turn", [{"type": "text", "text": text}])


def test_loop_calls_assignments_and_cites_returned_items(db, settings, clock):
    item_id = db.get_item("moodle", "assign:1").id
    llm = FakeLLM(
        chat_replies=[
            tool_turn("assignments", {"range": "this_week"}),
            text_turn(f"A3: Linked Lists is due Wed Dec 16, 11:59 PM [#{item_id}]. Also [#999]."),
        ]
    )
    agent = ChatAgent(db, settings, clock, llm)
    answer = agent.ask("What's due this week?")
    assert answer.cited_ids == [item_id]  # [#999] was never returned by a tool
    assert answer.tools_used == ["assignments"]

    second_call = llm.chat_calls[1]
    tool_result = second_call["messages"][-1]["content"][0]
    assert tool_result["type"] == "tool_result" and tool_result["tool_use_id"] == "t1"
    assert "A3: Linked Lists" in tool_result["content"]
    assert "Wednesday, December 16, 2026" in second_call["system"]
    assert second_call["model"] == settings.chat_model


def test_stops_after_five_rounds(db, settings, clock):
    llm = FakeLLM(chat_replies=[tool_turn("search", {"query": "x"}, f"t{i}") for i in range(6)])
    answer = ChatAgent(db, settings, clock, llm).ask("loop forever")
    assert answer.text == ROUND_LIMIT_MESSAGE
    assert answer.complete is False
    assert len(llm.chat_calls) == 5


def test_tool_error_is_reported_to_model(db, settings, clock):
    llm = FakeLLM(
        chat_replies=[
            tool_turn("assignments", {"range": "custom", "start": "bad"}),
            text_turn("Sorry, I need a valid date."),
        ]
    )
    ChatAgent(db, settings, clock, llm).ask("due on bad date?")
    result = llm.chat_calls[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True and "YYYY-MM-DD" in result["content"]


def test_conversation_keeps_history(db, settings, clock):
    llm = FakeLLM(chat_replies=[text_turn("Hi."), text_turn("Still here.")])
    agent = ChatAgent(db, settings, clock, llm)
    agent.ask("hello")
    agent.ask("again")
    roles = [m["role"] for m in llm.chat_calls[1]["messages"]]
    assert roles == ["user", "assistant", "user"]


def test_chat_loop_handles_llm_failure_and_quit(db, settings, clock):
    llm = FakeLLM(chat_replies=[LLMError("the Claude API timed out")])
    inputs = iter(["what's due?", "quit"])
    out = []
    chat_loop(ChatAgent(db, settings, clock, llm), read=lambda p: next(inputs), write=out.append)
    assert any("unavailable" in line for line in out)


def test_failed_call_leaves_history_unchanged(db, settings, clock):
    llm = FakeLLM(chat_replies=[LLMError("timed out"), text_turn("Fine now.")])
    agent = ChatAgent(db, settings, clock, llm)
    with pytest.raises(LLMError):
        agent.ask("first")
    assert agent.messages == []
    agent.ask("second")
    assert [m["role"] for m in agent.messages] == ["user", "assistant"]
