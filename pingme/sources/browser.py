"""Playwright browser for Moodle, reusing a saved storage-state file (KTD-3, KTD-5).

The storage-state file is a live credential: it is git-ignored, written with
owner-only permissions where the OS supports it, and never logged.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from types import TracebackType
from typing import Any

from pingme.sources.errors import SessionExpiredError, SourceError
from pingme.sources.session import describe_url, is_login_url, looks_logged_in

log = logging.getLogger(__name__)

NAV_TIMEOUT_MS = 45_000
RELOGIN_TIMEOUT_S = 300


def dashboard_url(base_url: str) -> str:
    return base_url.rstrip("/") + "/my/"


class MoodleBrowser:
    """Headless Chromium with the saved Moodle session.

    with MoodleBrowser(base_url, state_path) as browser:
        browser.open_dashboard()   # raises SessionExpiredError if logged out
        browser.page ...
    """

    def __init__(self, base_url: str, state_path: Path, headless: bool = True):
        self.base_url = base_url.rstrip("/")
        self.state_path = Path(state_path)
        self.headless = headless
        self._pw: Any = None
        self._browser: Any = None
        self.context: Any = None
        self.page: Any = None

    def __enter__(self) -> MoodleBrowser:
        if not self.state_path.is_file():
            raise SessionExpiredError("no saved Moodle session; run `python -m pingme relogin`")
        from playwright.sync_api import sync_playwright

        try:
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(headless=self.headless)
            self.context = self._browser.new_context(storage_state=str(self.state_path))
            self.context.set_default_timeout(NAV_TIMEOUT_MS)
            self.page = self.context.new_page()
        except Exception as exc:
            self.close()
            raise SourceError(
                "moodle", f"could not start the browser ({type(exc).__name__})"
            ) from None
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        for closer in (self.context, self._browser):
            if closer is not None:
                try:
                    closer.close()
                except Exception:  # best effort
                    log.debug("browser close failed", exc_info=True)
        if self._pw is not None:
            self._pw.stop()
        self.context = self._browser = self._pw = self.page = None

    def goto(self, url: str) -> str:
        """Navigate and return the final URL; a login redirect raises SessionExpiredError."""
        from playwright.sync_api import Error as PlaywrightError

        try:
            self.page.goto(url, wait_until="domcontentloaded")
        except PlaywrightError as exc:
            raise SourceError("moodle", f"page load failed ({type(exc).__name__})") from None
        final = self.page.url
        if is_login_url(final):
            raise SessionExpiredError("the saved Moodle session redirected to a login page")
        return final

    def open_dashboard(self) -> str:
        return self.goto(dashboard_url(self.base_url))


def save_private(path: Path, data: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data, encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o600)


def _page_logged_in(page, base_url: str) -> bool:
    try:
        url = page.url
        has_logout = page.locator('a[href*="/login/logout.php"]').count() > 0
    except Exception:  # page navigating or closed
        return False
    return looks_logged_in(url, base_url, has_logout)


def interactive_login(
    base_url: str, output: Path, timeout_s: int = RELOGIN_TIMEOUT_S, poll_s: float = 1.0
) -> bool:
    """Open a visible browser at Moodle; save the session once a logged-in page loads.

    The user types their own credentials and approves MFA. Every tab is watched,
    since sign-in can open a pop-up. Returns False on timeout or if the window closes.
    """
    import json

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        try:
            context = browser.new_context()
            page = context.new_page()
            page.goto(dashboard_url(base_url), wait_until="domcontentloaded")
            deadline = time.monotonic() + timeout_s
            seen: list[str] = []
            while time.monotonic() < deadline:
                pages = list(context.pages)
                if not pages:
                    return False  # every window was closed
                for candidate in pages:
                    if _page_logged_in(candidate, base_url):
                        save_private(Path(output), json.dumps(context.storage_state()))
                        return True
                seen = [describe_url(p.url) for p in pages]
                try:
                    pages[0].wait_for_timeout(poll_s * 1000)
                except Exception:
                    if not context.pages:
                        return False
            log.warning(
                "no logged-in Moodle page found under %s; last pages: %s",
                base_url,
                ", ".join(seen) or "none",
            )
            return False
        finally:
            browser.close()
