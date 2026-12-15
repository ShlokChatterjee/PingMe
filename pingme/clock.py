"""Time handling. Everything is stored in UTC; local time is for display and scheduling.

Code takes a `Clock` so tests can pin "now".
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

DEFAULT_TZ = "America/Halifax"


class Clock(Protocol):
    def now(self) -> datetime:
        """Current time, timezone-aware, in UTC."""
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class FixedClock:
    """A clock that only moves when told to."""

    def __init__(self, at: datetime | str):
        self._now = parse_iso(at) if isinstance(at, str) else to_utc(at)

    def now(self) -> datetime:
        return self._now

    def set(self, at: datetime | str) -> None:
        self._now = parse_iso(at) if isinstance(at, str) else to_utc(at)

    def advance(self, **kwargs: float) -> None:
        self._now = self._now + timedelta(**kwargs)


def to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("naive datetime: attach a timezone first")
    return dt.astimezone(UTC)


def parse_iso(value: str) -> datetime:
    """Parse an ISO 8601 string to an aware UTC datetime. Naive strings are UTC."""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def iso(dt: datetime) -> str:
    """Canonical storage format: UTC, seconds precision, `+00:00` suffix.

    One format everywhere means ISO strings compare correctly as text in SQL.
    """
    return to_utc(dt).replace(microsecond=0).isoformat()


def normalize_iso(value: str | None) -> str | None:
    """Canonical form of a stored timestamp, or None."""
    if value is None or not str(value).strip():
        return None
    return iso(parse_iso(str(value)))


def to_local(dt: datetime, tz: str = DEFAULT_TZ) -> datetime:
    return to_utc(dt).astimezone(ZoneInfo(tz))


def local_midnight(day: date, tz: str = DEFAULT_TZ) -> datetime:
    """Start of `day` in local time, as an aware UTC datetime."""
    return datetime.combine(day, time.min, tzinfo=ZoneInfo(tz)).astimezone(UTC)


def local_day_bounds(day: date, tz: str = DEFAULT_TZ) -> tuple[datetime, datetime]:
    """[start, end) of a local calendar day in UTC. Handles 23 h and 25 h DST days."""
    return local_midnight(day, tz), local_midnight(day + timedelta(days=1), tz)


def format_local(dt: datetime | str, tz: str = DEFAULT_TZ, fmt: str = "%a %b %d, %I:%M %p") -> str:
    """Human-readable local time, e.g. `Wed Dec 16, 11:59 PM` (leading zeros trimmed)."""
    value = parse_iso(dt) if isinstance(dt, str) else dt
    text = to_local(value, tz).strftime(fmt)
    return text.replace(" 0", " ")
