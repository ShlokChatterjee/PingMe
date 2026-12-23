"""The tray icon: colour shows PingMe's state, the menu runs the common actions."""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable
from typing import Any

from pingme.desktop.icons import TrayState, draw_icon, tray_state

log = logging.getLogger(__name__)

REFRESH_SECONDS = 30
MENU = (
    "Open PingMe",
    "Send today's brief now",
    "Sign in to Moodle",
    "Pause",
    "Quit",
)


class Tray:
    """`app` provides show, send_brief_now, sign_in, toggle_pause, quit and service."""

    def __init__(self, app: Any, pystray: Any = None, refresh_seconds: float = REFRESH_SECONDS):
        if pystray is None:
            import pystray
        self.app = app
        self.refresh_seconds = refresh_seconds
        self.state: TrayState | None = None
        self._stop = threading.Event()
        item, menu = pystray.MenuItem, pystray.Menu
        actions: list[tuple[str, Callable[[], Any]]] = [
            ("Open PingMe", app.show),
            ("Send today's brief now", app.send_brief_now),
            ("Sign in to Moodle", app.sign_in),
            ("Pause", app.toggle_pause),
            ("Quit", app.quit),
        ]
        items = []
        for label, action in actions:
            if label == "Quit":
                items.append(menu.SEPARATOR)
            items.append(
                item(
                    label,
                    _guarded(label, action),
                    default=label == "Open PingMe",  # what a click on the icon does
                    checked=(lambda _item: app.service.paused) if label == "Pause" else None,
                )
            )
        self.menu = menu(*items)
        self.icon = pystray.Icon("PingMe", draw_icon("ok"), "PingMe", self.menu)

    def start(self) -> None:
        if sys.platform == "darwin":
            self.icon.run_detached()  # the window owns the macOS main loop
        else:
            threading.Thread(target=self.icon.run, name="pingme-tray", daemon=True).start()
        threading.Thread(target=self._refresh_loop, name="pingme-tray-refresh", daemon=True).start()

    def refresh(self) -> TrayState:
        service = self.app.service
        summary = service.status()
        state = tray_state(
            summary,
            service.clock.now(),
            service.settings.ingest_interval_hours,
            service.settings.timezone,
        )
        if state != self.state:
            if self.state is None or state.level != self.state.level:
                self.icon.icon = draw_icon(state.level)
            self.icon.title = state.tooltip
            self.state = state
        self.icon.update_menu()  # the Pause tick
        return state

    def _refresh_loop(self) -> None:
        while True:
            try:
                self.refresh()
            except Exception:
                log.exception("could not update the tray icon")
            if self._stop.wait(self.refresh_seconds):
                return

    def stop(self) -> None:
        self._stop.set()
        try:
            self.icon.stop()
        except Exception:
            log.debug("tray icon already stopped", exc_info=True)


def _guarded(label: str, action: Callable[[], Any]) -> Callable[[], None]:
    def run() -> None:
        try:
            action()
        except Exception:
            log.exception("tray action %r failed", label)

    return run
