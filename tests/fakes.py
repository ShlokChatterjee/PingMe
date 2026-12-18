"""Test doubles that stand in for live services (KTD-14)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from keyring.backend import KeyringBackend
from keyring.errors import KeyringLocked, PasswordDeleteError

from pingme.intelligence.llm import ChatTurn, LLMError


class FakeKeyring(KeyringBackend):
    """An in-memory OS keychain. With `locked=True` every call fails like a locked one."""

    priority = 1

    def __init__(self, locked: bool = False) -> None:
        super().__init__()
        self.store: dict[tuple[str, str], str] = {}
        self.locked = locked

    def _guard(self) -> None:
        if self.locked:
            raise KeyringLocked("keychain is locked")

    def get_password(self, service: str, username: str) -> str | None:
        self._guard()
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._guard()
        self.store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self._guard()
        if self.store.pop((service, username), None) is None:
            raise PasswordDeleteError(username)


class FakeLLM:
    """Returns scripted replies. A reply that is an Exception is raised instead."""

    def __init__(
        self,
        json_replies: list[Any] | None = None,
        chat_replies: list[ChatTurn | Exception] | None = None,
        json_fn: Callable[..., dict[str, Any]] | None = None,
    ):
        self.json_replies = list(json_replies or [])
        self.chat_replies = list(chat_replies or [])
        self.json_fn = json_fn
        self.json_calls: list[dict[str, Any]] = []
        self.chat_calls: list[dict[str, Any]] = []

    def complete_json(self, **kwargs: Any) -> dict[str, Any]:
        self.json_calls.append(kwargs)
        if self.json_fn is not None:
            return self.json_fn(**kwargs)
        if not self.json_replies:
            raise LLMError("no scripted reply")
        reply = self.json_replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def chat(self, **kwargs: Any) -> ChatTurn:
        # Copy messages: the caller keeps appending to the same list.
        self.chat_calls.append({**kwargs, "messages": list(kwargs["messages"])})
        if not self.chat_replies:
            raise LLMError("no scripted reply")
        reply = self.chat_replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class FailingLLM(FakeLLM):
    def complete_json(self, **kwargs: Any) -> dict[str, Any]:
        self.json_calls.append(kwargs)
        raise LLMError("the Claude API timed out")


class FakeMoodleBrowser:
    """Stands in for a signed-in MoodleBrowser: serves pages by path, and plays the
    calendar export form (radio buttons and "Get calendar URL").

    `pages` maps a path ("/my/", "/calendar/export.php") to HTML. `after_submit` is
    the page shown after "Get calendar URL" is clicked.
    """

    def __init__(
        self,
        pages: dict[str, str],
        after_submit: str = "",
        base_url: str = "https://moodle.example.edu",
    ):
        from urllib.parse import urlparse

        self.base_url = base_url
        self.pages = pages
        self.after_submit = after_submit
        self.visited: list[str] = []
        self.checked: list[str] = []
        self.clicked: list[str] = []
        self.closed = False
        self._current = ""
        browser = self

        class Locator:
            def __init__(self, selector: str):
                self.selector = selector

            def count(self) -> int:
                from bs4 import BeautifulSoup

                soup = BeautifulSoup(browser.page.content(), "html.parser")
                return len(soup.select(self.selector))

            @property
            def first(self) -> Locator:
                return self

            def check(self) -> None:
                browser.checked.append(self.selector)

            def click(self) -> None:
                browser.clicked.append(self.selector)
                browser._current = "__submitted__"

        class Page:
            def content(self) -> str:
                if browser._current == "__submitted__":
                    return browser.after_submit
                return browser.pages.get(browser._current, "<html></html>")

            def locator(self, selector: str) -> Locator:
                return Locator(selector)

            def expect_navigation(self):
                import contextlib

                return contextlib.nullcontext()

        self._urlparse = urlparse
        self.page = Page()

    def goto(self, url: str) -> str:
        self.visited.append(url)
        self._current = self._urlparse(url).path
        return url

    def close(self) -> None:
        self.closed = True
