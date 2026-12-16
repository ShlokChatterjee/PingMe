"""Moodle calendar `.ics` feed: a no-login source of due dates (R2).

Items from the feed never cause removals (KTD-7): the export only covers a window.
"""

from __future__ import annotations

import re
from datetime import date, datetime

import httpx
from icalendar import Calendar

from pingme.clock import iso, local_midnight, to_utc
from pingme.sources.errors import AuthError, SourceError
from pingme.storage.models import ScrapedItem

SOURCE = "moodle_ics"
_DUE_SUFFIX = re.compile(r"\s+(is\s+due|due)\.?$", re.IGNORECASE)


def fetch_ics(url: str, client: httpx.Client | None = None, timeout: float = 30) -> str:
    """Download the feed. Errors never include the URL: it embeds a private token."""
    own_client = client is None
    client = client or httpx.Client(timeout=timeout, follow_redirects=True)
    try:
        response = client.get(url)
    # `from None`: httpx exception text includes the URL, so it is not chained.
    except httpx.TimeoutException:
        raise SourceError(SOURCE, "the calendar feed timed out") from None
    except httpx.HTTPError as exc:
        raise SourceError(
            SOURCE, f"could not reach the calendar feed ({type(exc).__name__})"
        ) from None
    finally:
        if own_client:
            client.close()
    if response.status_code in (401, 403):
        raise AuthError(
            SOURCE,
            "the calendar feed refused access; the export token may be revoked. "
            "Regenerate the calendar URL in Moodle (Calendar > Export calendar) "
            "and update MOODLE_ICS_URL in .env",
        )
    if response.status_code >= 400:
        raise SourceError(SOURCE, f"the calendar feed returned HTTP {response.status_code}")
    return response.text


def _as_utc(value: date | datetime, tz: str) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            # Floating time: interpret in the user's timezone.
            from zoneinfo import ZoneInfo

            value = value.replace(tzinfo=ZoneInfo(tz))
        return to_utc(value)
    return local_midnight(value, tz)


def parse_ics(text: str, tz: str = "America/Halifax") -> list[ScrapedItem]:
    if "BEGIN:VCALENDAR" not in text:
        raise SourceError(SOURCE, "the calendar feed did not return calendar data")
    try:
        calendar = Calendar.from_ical(text)
    except Exception as exc:  # icalendar raises a variety of types on bad input
        raise SourceError(
            SOURCE, f"the calendar feed could not be parsed ({exc.__class__.__name__})"
        ) from None

    items: list[ScrapedItem] = []
    for event in calendar.walk("VEVENT"):
        uid = str(event.get("UID", "")).strip()
        summary = str(event.get("SUMMARY", "")).strip()
        if not uid or not summary:
            continue
        event_id = uid.split("@", 1)[0]
        start = event.get("DTSTART")
        if start is None:
            continue
        all_day = not isinstance(start.dt, datetime)
        due = _as_utc(start.dt, tz)

        course = None
        categories = event.get("CATEGORIES")
        if categories is not None:
            cats = categories if isinstance(categories, list) else [categories]
            names = [str(c) for cat in cats for c in getattr(cat, "cats", [cat])]
            course = names[0].strip() if names else None

        is_due = bool(_DUE_SUFFIX.search(summary))
        title = _DUE_SUFFIX.sub("", summary) if is_due else summary
        description = str(event.get("DESCRIPTION", "")).strip() or None
        items.append(
            ScrapedItem(
                source=SOURCE,
                item_type="assignment" if is_due else "calendar_event",
                item_id=uid,
                title=title,
                course=course,
                body=description,
                due_date=iso(due),
                link_key=event_id if event_id.isdigit() else None,
                metadata={"summary": summary, "all_day": all_day},
            )
        )
    return items


def read_ics(url: str, tz: str, client: httpx.Client | None = None) -> list[ScrapedItem]:
    return parse_ics(fetch_ics(url, client), tz)
