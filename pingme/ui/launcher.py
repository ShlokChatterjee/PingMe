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

WINDOW_SIZE = (1040, 780)
MIN_SIZE = (720, 520)
CLOSE_AFTER_DELETE_SECONDS = 4


def bind_free_port() -> socket.socket:
    """A listening socket on a random free port of 127.0.0.1 (no bind race)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(64)
    return sock


class LocalServer:
    """Uvicorn on a background thread, bound to a socket we already own."""

    def __init__(self, service: PingMeService, on_deleted: Callable[[], None] | None = None):
        import uvicorn

        from pingme.ui.server import create_app

        self.token = secrets.token_urlsafe(32)
        self.sock = bind_free_port()
        self.port = self.sock.getsockname()[1]
        app = create_app(service, self.token, self.port, on_deleted=on_deleted)
        config = uvicorn.Config(app, log_level="warning", lifespan="off", access_log=False)
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(
            target=self.server.run, kwargs={"sockets": [self.sock]}, daemon=True
        )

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


def run_app(service: PingMeService, open_window: bool = True, webview: Any = None) -> int:
    window: Any = None

    def close_window_soon() -> None:
        if window is not None:
            timer = threading.Timer(CLOSE_AFTER_DELETE_SECONDS, window.destroy)
            timer.daemon = True
            timer.start()

    server = LocalServer(service, on_deleted=close_window_soon)
    server.start()
    log.info("PingMe window server on 127.0.0.1:%d", server.port)
    try:
        if open_window:
            if webview is None:
                import webview  # pywebview
            window = webview.create_window(
                "PingMe",
                server.launch_url,
                width=WINDOW_SIZE[0],
                height=WINDOW_SIZE[1],
                min_size=MIN_SIZE,
            )
            webview.start()  # blocks until the window closes
        else:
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
