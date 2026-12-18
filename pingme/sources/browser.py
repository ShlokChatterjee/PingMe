"""Playwright browser for Moodle, reusing a saved storage-state file (KTD-3, KTD-5).

PingMe uses the browser already on the computer: Microsoft Edge, then Google Chrome,
and Playwright's bundled Chromium only if neither starts. The `moodle.browser` setting
picks one explicitly.

The storage-state file is a live credential: it is git-ignored, written with
owner-only permissions where the OS supports it, and never logged.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol

from pingme.config import BROWSERS
from pingme.sources.errors import SessionExpiredError, SourceError
from pingme.sources.session import describe_url, is_login_url, looks_logged_in

log = logging.getLogger(__name__)

NAV_TIMEOUT_MS = 45_000
RELOGIN_TIMEOUT_S = 300


# Tried in this order when the setting is "auto". "chromium" is Playwright's own build,
# which needs `playwright install chromium`; the others are installed browsers.
AUTO_ORDER = ("msedge", "chrome", "chromium")
BROWSER_LABELS = {
    "msedge": "Microsoft Edge",
    "chrome": "Google Chrome",
    "chromium": "Playwright's bundled Chromium",
}


class BrowserUnavailableError(SourceError):
    """No usable browser could be started."""

    def __init__(self, reason: str):
        super().__init__("moodle", reason)


class Launcher(Protocol):
    """What launch_browser needs: Playwright's `BrowserType` (pw.chromium) in production."""

    def launch(self, **kwargs: Any) -> Any: ...


def browser_candidates(preference: str = "auto") -> tuple[str, ...]:
    if preference not in BROWSERS:
        raise ValueError(f"unknown browser {preference!r}; use one of {', '.join(BROWSERS)}")
    return AUTO_ORDER if preference == "auto" else (preference,)


def launch_browser(
    launcher: Launcher, preference: str = "auto", headless: bool = True
) -> tuple[Any, str]:
    """Start the first browser that works; return it and the channel used.

    Raises BrowserUnavailableError naming what was tried and how to fix it.
    """
    tried: list[str] = []
    for channel in browser_candidates(preference):
        kwargs: dict[str, Any] = {"headless": headless}
        if channel != "chromium":
            kwargs["channel"] = channel
        try:
            browser = launcher.launch(**kwargs)
        except Exception as exc:
            first_line = (str(exc).strip().splitlines() or [""])[0][:200]
            log.info(
                "%s is not available (%s: %s)",
                BROWSER_LABELS[channel],
                type(exc).__name__,
                first_line,
            )
            tried.append(BROWSER_LABELS[channel])
            continue
        log.info("Using %s for Moodle", BROWSER_LABELS[channel])
        return browser, channel

    if preference == "auto":
        raise BrowserUnavailableError(
            "no browser could be started (tried " + ", ".join(tried) + "). Install "
            "Microsoft Edge or Google Chrome, or run `playwright install chromium`."
        )
    fix = "run `playwright install chromium`" if preference == "chromium" else "install it"
    raise BrowserUnavailableError(
        f"moodle.browser is set to {preference}, but {BROWSER_LABELS[preference]} could not "
        f"be started. {fix[0].upper() + fix[1:]}, or set moodle.browser to auto."
    )


def dashboard_url(base_url: str) -> str:
    return base_url.rstrip("/") + "/my/"


class MoodleBrowser:
    """A headless browser (see launch_browser) with the saved Moodle session.

    with MoodleBrowser(base_url, state_path) as browser:
        browser.open_dashboard()   # raises SessionExpiredError if logged out
        browser.page ...
    """

    def __init__(
        self, base_url: str, state_path: Path, headless: bool = True, browser: str = "auto"
    ):
        self.base_url = base_url.rstrip("/")
        self.state_path = Path(state_path)
        self.headless = headless
        self.preference = browser
        self.channel: str | None = None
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
            self._browser, self.channel = launch_browser(
                self._pw.chromium, self.preference, self.headless
            )
            self.context = self._browser.new_context(storage_state=str(self.state_path))
            self.context.set_default_timeout(NAV_TIMEOUT_MS)
            self.page = self.context.new_page()
        except BrowserUnavailableError:
            self.close()
            raise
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
    base_url: str,
    output: Path,
    timeout_s: int = RELOGIN_TIMEOUT_S,
    poll_s: float = 1.0,
    browser_preference: str = "auto",
) -> bool:
    """Open a visible browser at Moodle; save the session once a logged-in page loads.

    The user types their own credentials and approves MFA. Every tab is watched,
    since sign-in can open a pop-up. Returns False on timeout or if the window closes;
    raises BrowserUnavailableError when no browser can be started.
    """
    import json

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser, _ = launch_browser(pw.chromium, browser_preference, headless=False)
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
