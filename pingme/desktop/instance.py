"""Only one PingMe per data folder: a second launch shows the running window instead.

The lock is an OS file lock (released when the process exits, even after a crash) in
the per-user temp folder, so it never lands in exports or blocks "delete all data".
The running app publishes its port and a separate activation key next to the lock;
that key can only ask the window to show itself, never read or change anything.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import IO, Any

log = logging.getLogger(__name__)

ACTIVATE_HEADER = "X-PingMe-Activate"
ACTIVATE_PATH = "/instance/show"


class SingleInstance:
    def __init__(self, data_dir: Path, folder: Path | None = None):
        key = hashlib.sha256(str(data_dir.resolve()).lower().encode("utf-8")).hexdigest()[:16]
        folder = folder or Path(tempfile.gettempdir())
        self.lock_path = folder / f"pingme-{key}.lock"
        self.info_path = folder / f"pingme-{key}.json"
        self._handle: IO[bytes] | None = None

    @property
    def held(self) -> bool:
        return self._handle is not None

    def acquire(self) -> bool:
        """True if this process is now the only PingMe for the data folder."""
        if self._handle is not None:
            return True
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.lock_path, "a+b")  # noqa: SIM115 - held for the app's lifetime
        try:
            _lock(handle)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def publish(self, port: int, activation_key: str) -> None:
        data = {"pid": os.getpid(), "port": port, "key": activation_key}
        fd = os.open(self.info_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def running_info(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.info_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def release(self) -> None:
        if self._handle is None:
            return
        with contextlib.suppress(OSError):
            self.info_path.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            _unlock(self._handle)
        self._handle.close()
        self._handle = None


def show_running(instance: SingleInstance, post: Any = None) -> bool:
    """Ask the running PingMe to show its window. False if it did not answer."""
    info = instance.running_info()
    if not info or not isinstance(info.get("port"), int) or not info.get("key"):
        return False
    if post is None:
        import httpx

        post = httpx.post
    try:
        response = post(
            f"http://127.0.0.1:{info['port']}{ACTIVATE_PATH}",
            headers={ACTIVATE_HEADER: str(info["key"])},
            timeout=3,
        )
    except Exception as exc:
        log.info("the running PingMe did not answer (%s)", type(exc).__name__)
        return False
    return response.status_code == 204


if os.name == "nt":
    import msvcrt

    def _lock(handle: IO[bytes]) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(handle: IO[bytes]) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock(handle: IO[bytes]) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(handle: IO[bytes]) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
