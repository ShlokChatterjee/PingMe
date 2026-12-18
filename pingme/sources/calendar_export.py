"""Get the student's Moodle calendar feed URL from a signed-in session.

Moodle's Calendar > Export calendar page (`/calendar/export.php`) has a form: which
events (all, or one course...), which period, and a "Get calendar URL" button. The
reply shows a private `export_execute.php?userid=...&authtoken=...` address. PingMe
submits the form for all events, recent and upcoming, and reads the address back, so
the student never copies it by hand.

The address grants read access to the student's calendar: callers store it as a
secret and never log it.
"""

from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from bs4 import BeautifulSoup

from pingme.sources.errors import ParseError

SOURCE = "moodle"
EXPORT_PATH = "/calendar/export.php"
WHAT = "all"
PERIOD = "recentupcoming"

# Form controls, matched by value so they survive renamed field ids.
WHAT_RADIO = f'input[type="radio"][value="{WHAT}"]'
PERIOD_RADIO = f'input[type="radio"][value="{PERIOD}"]'
GENERATE_BUTTON = '[name="generateurl"]'

_EXPORT_URL = re.compile(r"""https?://[^\s"'<>]+/calendar/export_execute\.php\?[^\s"'<>]+""")


@dataclass
class CalendarExport:
    url: str
    form_html: str  # the export page before submitting (for captures)
    result_html: str  # the page showing the address (for captures)


def parse_export_url(page_html: str, base_url: str) -> str | None:
    """The calendar feed address on an export page, set to all events, recent and upcoming.

    Only an address on the same Moodle host with a user id and token counts.
    """
    candidates: list[str] = []
    soup = BeautifulSoup(page_html, "html.parser")
    for node in soup.select("input[value*='export_execute.php'], a[href*='export_execute.php']"):
        candidates.append(str(node.get("value") or node.get("href") or ""))
    candidates.extend(_EXPORT_URL.findall(html_lib.unescape(page_html)))

    host = urlparse(base_url).netloc.lower()
    for raw in candidates:
        url = html_lib.unescape(raw).strip()
        parts = urlparse(url)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        if parts.netloc.lower() != host or not parts.path.endswith("/calendar/export_execute.php"):
            continue
        if not query.get("userid") or not query.get("authtoken"):
            continue
        query["preset_what"] = WHAT
        query["preset_time"] = PERIOD
        return urlunparse(parts._replace(scheme="https", query=urlencode(query)))
    return None


def export_calendar(browser: Any) -> CalendarExport:
    """Submit the export form in a signed-in MoodleBrowser and read the address.

    Raises SessionExpiredError (from goto) when signed out, ParseError when the page
    does not look like Moodle's export form or shows no address.
    """
    base = browser.base_url
    browser.goto(base + EXPORT_PATH)
    page = browser.page
    form_html = page.content()
    for selector in (WHAT_RADIO, PERIOD_RADIO, GENERATE_BUTTON):
        if page.locator(selector).count() == 0:
            raise ParseError(SOURCE, "the calendar export page has an unexpected layout")
    page.locator(WHAT_RADIO).first.check()
    page.locator(PERIOD_RADIO).first.check()
    with page.expect_navigation():
        page.locator(GENERATE_BUTTON).first.click()
    result_html = page.content()
    url = parse_export_url(result_html, base)
    if url is None:
        raise ParseError(SOURCE, "Moodle did not show a calendar address")
    return CalendarExport(url, form_html, result_html)
