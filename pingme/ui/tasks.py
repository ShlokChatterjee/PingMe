"""Slow wizard steps (Moodle sign-in, calendar, first check) run off the request thread.

The page starts a task, then polls it with htmx until it is done. One task runs at a
time: they share the Moodle browser and the ingestor.
"""

from __future__ import annotations

import logging
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pingme.config import ConfigError
from pingme.keychain import KeychainError
from pingme.sources.errors import SourceError

log = logging.getLogger(__name__)


class StepFailed(Exception):
    """A task failed for a reason the student can act on."""


@dataclass
class Task:
    id: str
    kind: str
    message: str  # shown while running
    state: str = "running"  # running, done, failed
    error: str = ""
    result: Any = None
    steps: list[dict[str, str]] = field(default_factory=list)  # progress rows

    @property
    def running(self) -> bool:
        return self.state == "running"


def readable_error(exc: BaseException) -> str:
    if isinstance(exc, SourceError):
        return exc.reason[:1].upper() + exc.reason[1:] + "."
    if isinstance(exc, StepFailed | ConfigError | KeychainError):
        return str(exc)
    return f"Something went wrong ({type(exc).__name__}). Details are in the log."


class TaskRunner:
    def __init__(self, inline: bool = False):
        """`inline` runs tasks in the calling thread (tests)."""
        self.inline = inline
        self._tasks: dict[str, Task] = {}
        self._lock = threading.Lock()

    def active(self) -> Task | None:
        return next((t for t in self._tasks.values() if t.running), None)

    def get(self, task_id: str) -> Task | None:
        return self._tasks.get(task_id)

    def start(self, kind: str, message: str, work: Callable[[Task], Any]) -> Task:
        """Start `work(task)`; its return value becomes task.result.

        If another task is running, that one is returned instead (check `kind`).
        """
        with self._lock:
            busy = self.active()
            if busy is not None:
                return busy
            task = Task(secrets.token_hex(8), kind, message)
            self._tasks[task.id] = task
        if self.inline:
            self._run(task, work)
        else:
            threading.Thread(target=self._run, args=(task, work), daemon=True).start()
        return task

    def _run(self, task: Task, work: Callable[[Task], Any]) -> None:
        try:
            task.result = work(task)
            task.state = "done"
        except Exception as exc:
            if not isinstance(exc, SourceError | StepFailed | ConfigError | KeychainError):
                log.exception("setup step %s failed", task.kind)
            task.error = readable_error(exc)
            task.state = "failed"
