"""The desktop app: window, tray icon, notifications and the scheduler, together.

Closing the window hides it; PingMe keeps checking and sending briefs from the tray
until Quit. Slow actions (sign-in, sending a brief) run on their own threads, one at
a time each, and report back with a notification.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pingme.desktop.notify import Notice, make_notifications
from pingme.service import PingMeService

log = logging.getLogger(__name__)

WINDOW_SIZE = (1040, 780)
MIN_SIZE = (720, 520)
CLOSE_AFTER_DELETE_SECONDS = 4
ICON_PATH = Path(__file__).resolve().parent.parent / "ui" / "static" / "icon.png"
ACTION_PATHS = {"today": "/today", "week": "/week", "senders": "/senders", "status": "/status"}

STILL_RUNNING = Notice(
    "PingMe is still running",
    "It keeps checking Moodle and sends your briefs from the tray. Quit from the tray icon.",
)


class DesktopApp:
    def __init__(
        self,
        service: PingMeService,
        server: Any,
        webview: Any,
        start_hidden: bool = False,
        tray_factory: Callable[[DesktopApp], Any] | None = None,
        notifications_factory: Callable[[DesktopApp], Any] | None = None,
        start_at_login: Any = None,
    ):
        self.service = service
        self.server = server
        self.webview = webview
        self.start_hidden = start_hidden
        self.start_at_login = start_at_login
        self._tray_factory = tray_factory
        self._notifications_factory = notifications_factory
        self.window: Any = None
        self.tray: Any = None
        self.notifications: Any = None
        self._quitting = False
        self._told_still_running = False
        self._signin_lock = threading.Lock()
        self._brief_lock = threading.Lock()

    # -- lifecycle -----------------------------------------------------------------------

    def run(self) -> int:
        hidden = self.start_hidden and not self.service.setup_needed()
        self.window = self.webview.create_window(
            "PingMe",
            self.server.launch_url,
            width=WINDOW_SIZE[0],
            height=WINDOW_SIZE[1],
            min_size=MIN_SIZE,
            hidden=hidden,
        )
        self.window.events.closing += self._on_closing
        self.server.on_show = self.show
        if self._tray_factory is None:
            from pingme.desktop.tray import Tray

            self.tray = Tray(self)
        else:
            self.tray = self._tray_factory(self)
        self.tray.start()
        if self._notifications_factory is None:
            self.notifications = make_notifications(self.handle_action, ICON_PATH, self.tray.icon)
        else:
            self.notifications = self._notifications_factory(self)
        self.service.set_notifications(self.notifications)
        if self.start_at_login is not None:
            try:
                self.start_at_login.sync(self.service.settings.start_at_login)
            except OSError as exc:
                log.warning("could not update start at login (%s)", type(exc).__name__)
        self.service.start_scheduler()
        self.webview.start()  # until Quit destroys the window
        return 0

    def _on_closing(self) -> bool:
        """Closing the window hides it; only Quit ends PingMe."""
        if self._quitting:
            return True
        threading.Thread(target=self.window.hide, daemon=True).start()
        if not self._told_still_running:
            self._told_still_running = True
            self._notify(STILL_RUNNING)
        return False

    def quit(self) -> None:
        self._quitting = True
        if self.tray is not None:
            self.tray.stop()
        if self.notifications is not None and hasattr(self.notifications, "close"):
            self.notifications.close()
        if self.window is not None:
            self.window.destroy()

    def on_deleted(self) -> None:
        """All data was deleted: stop starting at login, then quit."""
        if self.start_at_login is not None:
            try:
                self.start_at_login.sync(False)
            except OSError as exc:
                log.warning("could not remove start at login (%s)", type(exc).__name__)
        timer = threading.Timer(CLOSE_AFTER_DELETE_SECONDS, self.quit)
        timer.daemon = True
        timer.start()

    # -- actions (tray menu, notification clicks) -----------------------------------------

    def show(self, path: str | None = None) -> None:
        if self.window is None:
            return
        if path:
            self.window.load_url(f"http://127.0.0.1:{self.server.port}{path}")
        self.window.show()
        self.window.restore()

    def handle_action(self, action: str) -> None:
        if action == "signin":
            self.sign_in()
        elif action in ACTION_PATHS:
            self.show(ACTION_PATHS[action])
        else:
            self.show()

    def send_brief_now(self) -> None:
        if not self._brief_lock.acquire(blocking=False):
            return  # one is already being sent

        def work() -> None:
            try:
                self.service.send_brief("daily")
            except Exception:
                log.exception("sending today's brief from the tray failed")
                self._notify(
                    Notice(
                        "The brief could not be built",
                        "Something went wrong. Details are in the log (Status, Open log folder).",
                        "status",
                    )
                )
            finally:
                self._brief_lock.release()

        threading.Thread(target=work, name="pingme-brief-now", daemon=True).start()

    def sign_in(self) -> None:
        if not self._signin_lock.acquire(blocking=False):
            return  # the sign-in window is already open

        def work() -> None:
            try:
                ok = self.service.relogin()
            except Exception:
                log.exception("Moodle sign-in from the tray failed")
                ok = False
            finally:
                self._signin_lock.release()
            if ok:
                self._notify(Notice("Signed in to Moodle", "PingMe is checking your courses now."))
                self._refresh_tray()
                if not self.service.paused:
                    try:
                        self.service.ingest()
                    except Exception:
                        log.exception("ingestion after sign-in failed")
            else:
                self._notify(
                    Notice(
                        "Moodle sign-in not finished",
                        "The sign-in window was closed or timed out. Click to try again.",
                        "signin",
                    )
                )
            self._refresh_tray()

        threading.Thread(target=work, name="pingme-sign-in", daemon=True).start()

    def toggle_pause(self) -> None:
        if self.service.paused:
            self.service.resume()
        else:
            self.service.pause()
        self._refresh_tray()

    # -- helpers --------------------------------------------------------------------------

    def _notify(self, notice: Notice) -> None:
        if self.notifications is None:
            return
        try:
            self.notifications.notify(notice)
        except Exception as exc:
            log.warning("could not show a notification (%s)", type(exc).__name__)

    def _refresh_tray(self) -> None:
        if self.tray is not None:
            try:
                self.tray.refresh()
            except Exception:
                log.exception("could not update the tray icon")
