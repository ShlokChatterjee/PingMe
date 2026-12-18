"""Today, This week, Chat, and the item view (desktop plan, "Main window").

Today and This week show the daily and weekly brief exactly as brief_builder
assembles it, rebuilt on every view and every two minutes while open. The summary
paragraph is fetched separately (it is the only part that calls Claude) and is left
out when no Claude key is set. Chat runs the existing chat agent; its [#id]
citations open the cited item beside the conversation.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from pingme.intelligence.llm import LLMError
from pingme.service import PingMeService
from pingme.ui.answers import render_answer

log = logging.getLogger(__name__)

KINDS = {"today": "daily", "week": "weekly"}
KIND_LABELS = {
    "assignment": "Assignment",
    "announcement": "Announcement",
    "email": "Email",
    "calendar_event": "Calendar event",
}
SOURCE_NAMES = {"moodle": "Moodle", "moodle_ics": "Moodle calendar feed", "gmail": "PingMe Gmail"}
STATUS_LABELS = {"pending": "Not submitted yet", "submitted": "Submitted", "graded": "Graded"}
MAX_QUESTION = 2000

Page = Callable[..., HTMLResponse]


def add_screens(app: FastAPI, service: PingMeService, page: Page) -> None:
    chat: dict[str, Any] = {"agent": None, "turns": []}
    chat_lock = threading.Lock()

    # -- Today and This week ------------------------------------------------------------

    def brief_context(screen: str, summarize: bool = False) -> dict[str, Any]:
        view = service.brief_view(KINDS[screen], summarize=summarize)
        return {"screen": screen, "brief": view.brief, "summary_state": view.summary_state}

    def brief_routes(screen: str) -> None:
        @app.get(f"/{screen}", response_class=HTMLResponse, name=f"{screen}_page")
        def brief_page(request: Request) -> HTMLResponse:
            return page(request, f"{screen}.html", active=screen, **brief_context(screen))

        @app.get(f"/{screen}/panel", response_class=HTMLResponse, name=f"{screen}_panel")
        def brief_panel(request: Request) -> HTMLResponse:
            return page(request, "_brief.html", active=screen, **brief_context(screen))

        @app.get(f"/{screen}/summary", response_class=HTMLResponse, name=f"{screen}_summary")
        def brief_summary(request: Request) -> HTMLResponse:
            context = brief_context(screen, summarize=True)
            return page(request, "_summary.html", **context)

    for screen in KINDS:
        brief_routes(screen)

    @app.get("/")
    def home() -> RedirectResponse:
        return RedirectResponse("/today", status_code=303)

    # -- items ---------------------------------------------------------------------

    def item_context(item_id: int) -> dict[str, Any] | None:
        item = service.item(item_id)
        if item is None:
            return None
        return {
            "item": item,
            "kind_label": KIND_LABELS.get(item.item_type, item.item_type),
            "source_label": SOURCE_NAMES.get(item.source, item.source),
            "link": service.item_link(item),
            "status_labels": STATUS_LABELS,
        }

    @app.get("/items/{item_id}", response_class=HTMLResponse)
    def item_page(request: Request, item_id: int) -> HTMLResponse:
        context = item_context(item_id)
        if context is None:
            return page(request, "item.html", active="", item=None, item_id=item_id)
        return page(request, "item.html", active="", **context)

    @app.get("/items/{item_id}/panel", response_class=HTMLResponse)
    def item_panel(request: Request, item_id: int) -> HTMLResponse:
        context = item_context(item_id) or {"item": None, "item_id": item_id}
        return page(request, "_item.html", panel=True, **context)

    @app.get("/panel/close", response_class=HTMLResponse)
    def panel_close() -> HTMLResponse:
        return HTMLResponse("")

    @app.post("/items/{item_id}/open", response_class=HTMLResponse)
    def item_open(request: Request, item_id: int) -> HTMLResponse:
        if service.open_item_link(item_id):
            return page(request, "_notice.html", kind="ok", text="Opened in your browser.")
        return page(request, "_notice.html", kind="error", text="This item has no Moodle page.")

    # -- chat -----------------------------------------------------------------------

    def chat_context(**extra: Any) -> dict[str, Any]:
        return {"has_llm": service.llm is not None, "turns": chat["turns"], **extra}

    @app.get("/chat", response_class=HTMLResponse)
    def chat_page(request: Request) -> HTMLResponse:
        return page(request, "chat.html", **chat_context())

    @app.post("/chat", response_class=HTMLResponse)
    async def chat_ask(request: Request) -> HTMLResponse:
        question = str((await request.form()).get("question", "")).strip()
        return answer(request, question)

    def answer(request: Request, question: str) -> HTMLResponse:
        if service.llm is None:
            return page(request, "_chat.html", **chat_context())
        if not question:
            return page(request, "_chat.html", **chat_context(error="Type a question first."))
        if len(question) > MAX_QUESTION:
            return page(
                request,
                "_chat.html",
                **chat_context(error=f"Questions can be up to {MAX_QUESTION} characters."),
                draft=question,
            )
        if not chat_lock.acquire(blocking=False):
            return page(
                request,
                "_chat.html",
                **chat_context(error="Still answering the last question."),
                draft=question,
            )
        try:
            agent = chat["agent"]
            if agent is None or agent.llm is not service.llm:  # first question, or new key
                agent = chat["agent"] = service.new_chat()
                chat["turns"] = []
            try:
                reply = service.chat_turn(agent, question)
            except LLMError as exc:
                log.warning("chat failed: %s", exc)
                return page(
                    request,
                    "_chat.html",
                    **chat_context(error="Claude did not answer. Try again in a moment."),
                    draft=question,
                )
            chat["turns"].append(
                {
                    "question": question,
                    "answer": render_answer(reply.text, reply.cited_ids),
                    "complete": reply.complete,
                }
            )
        finally:
            chat_lock.release()
        return page(request, "_chat.html", **chat_context())

    @app.post("/chat/new", response_class=HTMLResponse)
    def chat_new(request: Request) -> HTMLResponse:
        chat["agent"], chat["turns"] = None, []
        return page(request, "_chat.html", **chat_context())
