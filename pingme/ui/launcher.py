"""`python -m pingme app`: serve the UI on 127.0.0.1 and show it in a native window."""

from __future__ import annotations

import logging
import secrets
import socket
import threading
import time
from collections.abc import Callable
from typing import Any

from pingme.service import PingMeService

log = logging.getLogger(__name__)


def bind_free_port() -> socket.socket:
    """A listening socket on a random free port of 127.0.0.1 (no bind race)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(64)
    return sock


class LocalServer:
    """Uvicorn on a background thread, bound to a socket we already own."""

    def __init__(
        self,
        service: PingMeService,
        on_deleted: Callable[[], None] | None = None,
        start_at_login: Any = None,
        updates: Any = None,
    ):
        import uvicorn

        from pingme.ui.server import create_app

        self.token = secrets.token_urlsafe(32)
        # Lets a second launch ask this one to show its window; nothing more.
        self.activation_key = secrets.token_urlsafe(24)
        self.on_show: Callable[[], None] | None = None
        self.sock = bind_free_port()
        self.port = self.sock.getsockname()[1]
        app = create_app(
            service,
            self.token,
            self.port,
            on_deleted=on_deleted,
            activation_key=self.activation_key,
            on_show=self._show,
            start_at_login=start_at_login,
            updates=updates,
        )
        config = uvicorn.Config(app, log_level="warning", lifespan="off", access_log=False)
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(
            target=self.server.run, kwargs={"sockets": [self.sock]}, daemon=True
        )

    def _show(self) -> None:
        if self.on_show is not None:
            self.on_show()

    @property
    def launch_url(self) -> str:
        """Opened once by the window; the token moves into a cookie on first load."""
        return f"http://127.0.0.1:{self.port}/?token={self.token}"

    def start(self, timeout: float = 10.0) -> None:
        self.thread.start()
        deadline = time.monotonic() + timeout
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("the PingMe window's local server did not start")
            time.sleep(0.05)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(5)
        self.sock.close()


AUTO: Any = object()


def run_app(
    service: PingMeService,
    open_window: bool = True,
    webview: Any = None,
    start_hidden: bool = False,
    instance: Any = None,
    start_at_login: Any = AUTO,
    tray_factory: Callable[[Any], Any] | None = None,
    notifications_factory: Callable[[Any], Any] | None = None,
) -> int:
    """Serve the UI and run the scheduler; with a window, also the tray and notifications.

    `instance` (desktop.instance.SingleInstance, already acquired) learns this
    server's address so a second launch can show the window.
    """
    from pingme.desktop.app import DesktopApp
    from pingme.updates import UpdateChecker

    if start_at_login is AUTO:
        from pingme.desktop.autostart import StartAtLogin

        start_at_login = StartAtLogin.for_data_dir(service.settings.data_dir)
    desktop: DesktopApp | None = None

    def deleted() -> None:
        if desktop is not None:
            desktop.on_deleted()

    updates = UpdateChecker()
    server = LocalServer(
        service, on_deleted=deleted, start_at_login=start_at_login, updates=updates
    )
    server.start()
    if service.settings.check_updates:
        updates.start()
    if instance is not None:
        instance.publish(server.port, server.activation_key)
    log.info("PingMe window server on 127.0.0.1:%d", server.port)
    try:
        if open_window:
            if webview is None:
                import webview  # pywebview
            desktop = DesktopApp(
                service,
                server,
                webview,
                start_hidden=start_hidden,
                tray_factory=tray_factory,
                notifications_factory=notifications_factory,
                start_at_login=start_at_login,
            )
            desktop.run()  # until Quit
        else:
            service.start_scheduler()
            print("PingMe is running. Open this address in a browser (it holds a one-time")
            print("secret for this launch, so do not share it):")
            print(server.launch_url)
            print("Press Ctrl+C to stop.")
            while server.thread.is_alive() and not service.deleted:
                time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
        if not service.deleted:
            service.stop()
    return 0
