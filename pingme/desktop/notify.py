"""Desktop notifications: a brief is ready, the Moodle sign-in expired, a new teacher.

Each notice carries an action for when it is clicked ("today", "week", "signin",
"senders"). Native notifications come from desktop-notifier (Windows toasts, macOS
Notification Center), which reports clicks; if it cannot start, the tray icon's
own balloon is used, which cannot. Notices never contain secrets, and say little
about course content, since they can show on a locked screen.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from pingme.storage.models import Briefing, SourceStatus, Teacher

log = logging.getLogger(__name__)

APP_NAME = "PingMe"
SEND_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class Notice:
    title: str
    body: str
    action: str | None = None  # what a click does: "today", "week", "signin", "senders"


class Notifications(Protocol):
    def notify(self, notice: Notice) -> None:
        """Show a notice; raises if it could not be shown."""


# -- what the notices say ------------------------------------------------------------


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def brief_notice(brief: Briefing, email: str) -> Notice:
    """`email` is "sent", "failed", or "off" (email is not set up)."""
    daily = brief.type == "daily"
    title = f"Your {'daily' if daily else 'weekly'} brief is ready"
    due = len(brief.upcoming)
    when = "today or tomorrow" if daily else "this week"
    parts = [f"{_plural(due, 'item')} due {when}" if due else f"Nothing due {when}"]
    if brief.changes:
        parts.append(_plural(len(brief.changes), "change"))
    if daily and brief.email_highlights:
        parts.append(_plural(len(brief.email_highlights), "new email"))
    body = ", ".join(parts) + "."
    if brief.upcoming:
        body += f" First: {brief.upcoming[0].title}."
    body += {
        "sent": " Also sent to your inbox.",
        "failed": " Emailing it failed; click to read it in PingMe.",
        "off": " Click to read it in PingMe.",
    }.get(email, "")
    return Notice(title, body, "today" if daily else "week")


def session_expired_notice(status: SourceStatus | None = None) -> Notice:
    return Notice(
        "Sign in to Moodle again",
        "Your Moodle sign-in expired, so PingMe can't read your courses. "
        "Click to sign in and approve the MFA prompt.",
        "signin",
    )


def new_teachers_notice(teachers: list[Teacher]) -> Notice:
    names = ", ".join(f"{t.name} ({t.course})" for t in teachers[:3])
    more = f" and {len(teachers) - 3} more" if len(teachers) > 3 else ""
    title = "New teacher found" if len(teachers) == 1 else "New teachers found"
    return Notice(
        title,
        f"{names}{more} can email you but is not in your Outlook rule yet. "
        "Click to see the address list.",
        "senders",
    )


class DesktopIngestNotices:
    """Ingestion's notifier interface (pingme.ingest.Notifier) as desktop notices."""

    def __init__(self, notifications: Notifications):
        self.notifications = notifications

    def session_expired(self, status: SourceStatus) -> None:
        self.notifications.notify(session_expired_notice(status))

    def new_teachers(self, teachers: list[Teacher]) -> None:
        self.notifications.notify(new_teachers_notice(teachers))


# -- how they are shown ----------------------------------------------------------------


class NativeNotifications:
    """desktop-notifier on its own event loop thread, so clicks arrive while PingMe runs.

    `on_action(action)` runs on a new thread for each click.
    """

    def __init__(self, on_action: Callable[[str], Any], icon_path: Path | None = None):
        from desktop_notifier import DesktopNotifier, Icon

        self._on_action = on_action
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, name="pingme-notifications", daemon=True
        )
        self._thread.start()
        # Windows registers the icon as a file URI, which needs an absolute path.
        has_icon = icon_path is not None and icon_path.is_file()
        icon = Icon(path=icon_path.resolve()) if has_icon else None
        self._notifier = DesktopNotifier(app_name=APP_NAME, app_icon=icon)

    def notify(self, notice: Notice) -> None:
        on_clicked = (lambda: self._clicked(notice.action)) if notice.action else None

        async def send() -> None:
            await self._notifier.send(
                title=notice.title, message=notice.body, on_clicked=on_clicked
            )

        asyncio.run_coroutine_threadsafe(send(), self._loop).result(SEND_TIMEOUT_SECONDS)

    def _clicked(self, action: str | None) -> None:
        if action:
            threading.Thread(target=self._on_action, args=(action,), daemon=True).start()

    def close(self) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)


class TrayNotifications:
    """The tray icon's balloon: works everywhere pystray does, but clicks do nothing."""

    def __init__(self, icon: Any):
        self.icon = icon

    def notify(self, notice: Notice) -> None:
        self.icon.notify(notice.body, notice.title)

    def close(self) -> None:
        pass


def make_notifications(
    on_action: Callable[[str], Any], icon_path: Path | None, tray_icon: Any
) -> Any:
    try:
        notifications = NativeNotifications(on_action, icon_path)
    except Exception as exc:
        log.warning(
            "native notifications unavailable (%s); using the tray icon's", type(exc).__name__
        )
        return TrayNotifications(tray_icon)
    log.info("desktop notifications ready")
    return notifications
