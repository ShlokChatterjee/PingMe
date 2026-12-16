"""Source status lifecycle and the Moodle session manager (R7-R9, F2).

    valid --(login page seen, Moodle only)--> expired --(relogin)--> valid
    valid --(3 consecutive non-auth errors)--> failing --(success)--> valid

The manager never fills in credentials. It records state, sends one notification
per expiry through an injected callable, and lets `relogin` restore the session.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from urllib.parse import urlparse

from pingme.clock import Clock, iso
from pingme.storage.database import Database
from pingme.storage.models import SourceStatus

log = logging.getLogger(__name__)

FAILING_THRESHOLD = 3

LOGIN_HOSTS = (
    "login.microsoftonline.com",
    "login.microsoft.com",
    "login.live.com",
    "login.windows.net",
    "adfs.",
)
LOGIN_PATHS = ("/login/", "/auth/saml", "/auth/oidc", "/auth/oauth2", "/auth/shibboleth")

Notifier = Callable[[SourceStatus], None]


def is_login_url(url: str) -> bool:
    """True when a URL is a Microsoft or Moodle login page."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if any(host == h or host.startswith(h) for h in LOGIN_HOSTS):
        return True
    path = parsed.path.lower()
    return any(p in path for p in LOGIN_PATHS)


def is_dashboard_url(url: str, base_url: str) -> bool:
    """True when the browser has landed on a logged-in Moodle page."""
    parsed, base = urlparse(url), urlparse(base_url)
    if (parsed.hostname or "").lower() != (base.hostname or "").lower():
        return False
    return not is_login_url(url) and parsed.path.rstrip("/").endswith("/my")


def looks_logged_in(url: str, base_url: str, has_logout_link: bool) -> bool:
    """A page on the Moodle host that is not a login page and offers a logout link.

    The dashboard path alone is not enough: after login Moodle may land on
    /my/courses.php or the site home instead of /my/.
    """
    parsed, base = urlparse(url), urlparse(base_url)
    if (parsed.hostname or "").lower() != (base.hostname or "").lower():
        return False
    if is_login_url(url):
        return False
    return has_logout_link or is_dashboard_url(url, base_url)


def describe_url(url: str) -> str:
    """Host and path only: query strings can carry login tokens."""
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.hostname or ''}{parsed.path}"


class SourceTracker:
    """Records per-source success and failure in `source_status`."""

    def __init__(self, db: Database, clock: Clock, source: str):
        self.db = db
        self.clock = clock
        self.source = source

    def status(self) -> SourceStatus:
        return self.db.get_source_status(self.source)

    def record_success(self, cursor: str | None = None) -> SourceStatus:
        status = self.status()
        now = iso(self.clock.now())
        if status.state == "expired":
            # Data arrived, so the session is evidently fine again.
            status.expired_at = None
            status.notified_at = None
        status.state = "valid"
        status.last_success_at = now
        status.last_attempt_at = now
        status.consecutive_failures = 0
        status.last_error = None
        if cursor is not None:
            status.cursor = cursor
        self.db.save_source_status(status)
        return status

    def record_failure(self, reason: str) -> SourceStatus:
        """A non-auth error (network, timeout, page structure)."""
        status = self.status()
        status.last_attempt_at = iso(self.clock.now())
        status.consecutive_failures += 1
        status.last_error = reason
        if status.state == "valid" and status.consecutive_failures >= FAILING_THRESHOLD:
            status.state = "failing"
            log.warning("%s marked failing after %d errors", self.source, FAILING_THRESHOLD)
        self.db.save_source_status(status)
        return status


class MoodleSessionManager(SourceTracker):
    def __init__(self, db: Database, clock: Clock, notify: Notifier | None = None):
        super().__init__(db, clock, "moodle")
        self.notify = notify

    def is_usable(self) -> bool:
        """False while expired: Moodle is not scraped until `relogin` succeeds (R7)."""
        return self.status().state != "expired"

    def record_expired(self, reason: str = "login page detected") -> bool:
        """Mark the session expired; notify only once per expiry. Returns True if notified."""
        status = self.status()
        now = iso(self.clock.now())
        status.last_attempt_at = now
        status.last_error = reason
        if status.state != "expired":
            status.state = "expired"
            status.expired_at = now
            status.notified_at = None
        notified = False
        if status.notified_at is None and self.notify is not None:
            try:
                self.notify(status)
            except Exception:
                log.exception("could not send the session-expired notification")
            else:
                status.notified_at = now
                notified = True
        self.db.save_source_status(status)
        return notified

    def check_url(self, final_url: str) -> bool:
        """Classify where loading the dashboard ended up. True if logged in."""
        if is_login_url(final_url):
            self.record_expired("redirected to a login page")
            return False
        return True

    def relogin(self, login_flow: Callable[[], bool]) -> bool:
        """Run the interactive login. On success the source becomes `valid`."""
        if not login_flow():
            status = self.status()
            status.last_error = "re-login did not finish"
            if status.state != "expired":
                status.state = "expired"
                status.expired_at = status.expired_at or iso(self.clock.now())
            self.db.save_source_status(status)
            return False
        status = self.status()
        status.state = "valid"
        status.expired_at = None
        status.notified_at = None
        status.consecutive_failures = 0
        status.last_error = None
        self.db.save_source_status(status)
        return True
