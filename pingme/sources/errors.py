"""Errors raised by data sources. Messages are user-readable and never contain secrets."""

from __future__ import annotations


class SourceError(Exception):
    """A source could not be read. `reason` is safe to show and log."""

    def __init__(self, source: str, reason: str):
        super().__init__(f"{source}: {reason}")
        self.source = source
        self.reason = reason


class AuthError(SourceError):
    """Credentials were rejected (app password, revoked token)."""


class SessionExpiredError(SourceError):
    """The saved Moodle browser session is no longer logged in."""

    def __init__(self, reason: str = "the saved Moodle session has expired"):
        super().__init__("moodle", reason)


class ParseError(SourceError):
    """A page or response did not have the expected shape."""
