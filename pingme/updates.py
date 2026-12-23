"""Is a newer PingMe out? Asks GitHub for the latest Release, at most once a day.

Only the version number and the Release page come back; nothing about the student is
sent (a plain unauthenticated GET). Any failure means "no update known": the check
must never get in the way of PingMe itself. Installing stays a manual step.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pingme import __version__

log = logging.getLogger(__name__)

REPO = "ShlokChatterjee/PingMe"
LATEST_API = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases/latest"
CHECK_EVERY_HOURS = 24
TIMEOUT_SECONDS = 10

_VERSION = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


@dataclass(frozen=True)
class Update:
    version: str  # "0.2.0"
    url: str  # the Release page, always on github.com/<REPO>


def parse_version(text: str) -> tuple[int, int, int] | None:
    """(major, minor, patch) from "v1.2.3" or "1.2.3"; None for anything else."""
    match = _VERSION.match(text.strip())
    return tuple(int(part) for part in match.groups()) if match else None  # type: ignore[return-value]


def fetch_latest() -> dict[str, Any]:
    """The latest published Release (drafts and pre-releases are never "latest")."""
    import httpx

    response = httpx.get(
        LATEST_API,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "PingMe-update-check"},
        timeout=TIMEOUT_SECONDS,
        follow_redirects=True,
    )
    response.raise_for_status()
    return response.json()


def newer_release(release: dict[str, Any], current: str = __version__) -> Update | None:
    """The Release as an Update if it is newer than `current`, else None."""
    tag = str(release.get("tag_name") or "")
    latest, mine = parse_version(tag), parse_version(current)
    if latest is None or mine is None or latest <= mine:
        return None
    url = str(release.get("html_url") or "")
    if not url.startswith(f"https://github.com/{REPO}/releases/"):
        url = RELEASES_PAGE  # only ever send the student to PingMe's own Releases
    return Update(".".join(map(str, latest)), url)


class UpdateChecker:
    """Checks now and then every CHECK_EVERY_HOURS on a background thread.

    `available` is the newer Update, or None. `fetch` is looked up at call time so
    tests can replace pingme.updates.fetch_latest.
    """

    def __init__(
        self,
        current: str = __version__,
        fetch: Callable[[], dict[str, Any]] | None = None,
        every_hours: float = CHECK_EVERY_HOURS,
    ):
        self.current = current
        self._fetch = fetch
        self.every_hours = every_hours
        self.available: Update | None = None
        self._stop = threading.Event()

    def check(self) -> Update | None:
        fetch = self._fetch or fetch_latest
        try:
            update = newer_release(fetch(), self.current)
        except Exception as exc:
            response = getattr(exc, "response", None)
            if getattr(response, "status_code", None) == 404:
                log.info("update check: no PingMe release is published yet")
                return self.available
            log.info("update check failed (%s)", type(exc).__name__)
            return self.available
        if update is not None and update != self.available:
            log.info("PingMe %s is available (this is %s)", update.version, self.current)
        self.available = update
        return update

    def start(self) -> None:
        threading.Thread(target=self._loop, name="pingme-update-check", daemon=True).start()

    def _loop(self) -> None:
        while True:
            self.check()
            if self._stop.wait(self.every_hours * 3600):
                return

    def stop(self) -> None:
        self._stop.set()
