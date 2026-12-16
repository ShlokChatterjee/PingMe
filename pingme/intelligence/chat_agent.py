"""CLI chat: a tool-calling agent over the structured query tools (R23, R24, F6)."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from pingme.clock import Clock, to_local
from pingme.config import Settings
from pingme.intelligence.llm import LLMClient, LLMError, load_prompt
from pingme.intelligence.tools import TOOL_DEFINITIONS, ToolContext, ToolError, ids_in, run_tool
from pingme.storage.database import Database

log = logging.getLogger(__name__)

MAX_ROUNDS = 5
ROUND_LIMIT_MESSAGE = (
    "I could not finish answering within 5 lookups. Try a more specific question, "
    "for example naming the course or the week."
)
_CITATION = re.compile(r"\[#(\d+)\]")


@dataclass
class ChatAnswer:
    text: str
    cited_ids: list[int] = field(default_factory=list)
    tools_used: list[str] = field(default_factory=list)
    complete: bool = True


class ChatAgent:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        clock: Clock,
        llm: LLMClient,
        redact: bool = False,
        max_rounds: int = MAX_ROUNDS,
    ):
        self.ctx = ToolContext(db, settings, clock, redact=redact)
        self.settings = settings
        self.clock = clock
        self.llm = llm
        self.max_rounds = max_rounds
        self.messages: list[dict[str, Any]] = []

    def system_prompt(self) -> str:
        local = to_local(self.clock.now(), self.settings.timezone)
        return (
            load_prompt("chat_system.md")
            + f"\nToday is {local:%A, %B %d, %Y}; the time is {local:%H:%M} "
            + f"({self.settings.timezone}). Weeks run Monday to Sunday."
        )

    def ask(self, question: str) -> ChatAnswer:
        """Answer one question. On LLMError the history is left as it was before."""
        checkpoint = len(self.messages)
        try:
            return self._ask(question)
        except LLMError:
            del self.messages[checkpoint:]
            raise

    def _ask(self, question: str) -> ChatAnswer:
        self.messages.append({"role": "user", "content": question})
        system = self.system_prompt()
        seen_ids: set[int] = set()
        tools_used: list[str] = []
        for _ in range(self.max_rounds):
            turn = self.llm.chat(
                model=self.settings.chat_model,
                system=system,
                messages=self.messages,
                tools=TOOL_DEFINITIONS,
                effort="low",
            )
            self.messages.append({"role": "assistant", "content": turn.assistant_content})
            if not turn.tool_calls:
                cited = [int(i) for i in _CITATION.findall(turn.text) if int(i) in seen_ids]
                return ChatAnswer(turn.text, list(dict.fromkeys(cited)), tools_used)
            results = []
            for call in turn.tool_calls:
                tools_used.append(call.name)
                try:
                    output = run_tool(self.ctx, call.name, call.input)
                    seen_ids |= ids_in(output)
                    results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": call.id,
                            "content": json.dumps(output, ensure_ascii=False),
                        }
                    )
                except (ToolError, ValueError, TypeError, KeyError) as exc:
                    results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": call.id,
                            "content": f"Error: {exc}",
                            "is_error": True,
                        }
                    )
            # Every result for this turn goes back in one user message.
            self.messages.append({"role": "user", "content": results})
        return ChatAnswer(ROUND_LIMIT_MESSAGE, [], tools_used, complete=False)


def chat_loop(agent: ChatAgent, read=input, write=print) -> None:
    import time

    write("Ask about your courses (type 'quit' to leave).")
    while True:
        try:
            question = read("> ").strip()
        except (EOFError, KeyboardInterrupt):
            write("")
            return
        if question.lower() in {"quit", "exit", "q"}:
            return
        if not question:
            continue
        started = time.monotonic()
        try:
            answer = agent.ask(question)
        except LLMError as exc:
            write(f"Sorry, the model is unavailable right now ({exc}).")
            continue
        write(answer.text)
        log.debug("answered in %.1fs using %s", time.monotonic() - started, answer.tools_used)
