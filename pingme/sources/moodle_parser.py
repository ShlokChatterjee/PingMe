"""Moodle scraping inside a saved browser session (R1, KTD-3).

Two layers:
- Parsing: pure functions over Moodle JSON or HTML, testable against fixtures.
- Navigation: `scrape_moodle` drives a logged-in page, calling Moodle's own AJAX
  service where it is allowed and falling back to page parsing where it is not.

Course names are Moodle short names, which is also what the `.ics` feed uses.
"""

from __future__ import annotations

import copy
import html as html_lib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urljoin, urlparse
from zoneinfo import ZoneInfo

import yaml
from bs4 import BeautifulSoup, Tag

from pingme.clock import iso
from pingme.sources.errors import ParseError, SessionExpiredError, SourceError
from pingme.storage.models import ScrapedItem, Teacher

log = logging.getLogger(__name__)

SOURCE = "moodle"
SELECTORS_PATH = Path(__file__).with_name("selectors.yaml")

# Items that every complete scrape re-reads from a page listing them all, so their
# absence means they were deleted (KTD-7). Action-event-only items (quizzes,
# workshops) drop out of Moodle's upcoming list once done, so absence means nothing.
REMOVABLE_PREFIXES = ("assign:", "discussion:")


def is_removable(item_id: str) -> bool:
    return item_id.startswith(REMOVABLE_PREFIXES)


# AJAX error codes that mean the session itself is gone, not just the call refused.
SESSION_ERRORS = {"invalidsesskey", "servicerequireslogin", "requireloginerror"}


@dataclass(frozen=True)
class Course:
    id: int
    shortname: str
    fullname: str


@dataclass
class MoodleScrape:
    items: list[ScrapedItem] = field(default_factory=list)
    teachers: dict[str, list[Teacher]] = field(default_factory=dict)
    complete: bool = False
    errors: list[str] = field(default_factory=list)


# -- selectors ---------------------------------------------------------------


class Selectors:
    def __init__(self, data: dict[str, Any]):
        self._data = data

    @classmethod
    def load(cls, path: Path = SELECTORS_PATH) -> Selectors:
        return cls(yaml.safe_load(path.read_text(encoding="utf-8")) or {})

    def get(self, key: str) -> Any:
        node: Any = self._data
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                raise ParseError(SOURCE, f"selector '{key}' is missing from selectors.yaml")
            node = node[part]
        return node


@lru_cache(maxsize=1)
def default_selectors() -> Selectors:
    return Selectors.load()


def _select_required(soup: BeautifulSoup | Tag, sel: Selectors, key: str) -> list[Tag]:
    found = soup.select(sel.get(key))
    if not found:
        raise ParseError(SOURCE, f"selector '{key}' matched nothing on the page")
    return found


def _text(node: Tag | None) -> str:
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip() if node else ""


def _query_id(url: str, name: str = "id") -> str | None:
    values = parse_qs(urlparse(url).query).get(name)
    return values[0] if values else None


# -- AJAX responses ----------------------------------------------------------


class AjaxRefused(Exception):
    """Moodle refused an AJAX call; fall back to page parsing."""


def unwrap_ajax(payload: Any) -> Any:
    """Return the `data` of a single-call Moodle AJAX response, or raise."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            raise AjaxRefused("response was not JSON") from None
    if isinstance(payload, list):
        if not payload:
            raise AjaxRefused("empty response")
        payload = payload[0]
    if not isinstance(payload, dict):
        raise AjaxRefused("unexpected response shape")
    if payload.get("error"):
        exception = payload.get("exception") or {}
        code = str(exception.get("errorcode") or payload.get("errorcode") or "")
        if code in SESSION_ERRORS:
            raise SessionExpiredError(f"Moodle rejected the session ({code})")
        raise AjaxRefused(code or "error")
    return payload.get("data", payload)


def parse_sesskey(html: str) -> str | None:
    match = re.search(r'"sesskey"\s*:\s*"([A-Za-z0-9]+)"', html)
    if match:
        return match.group(1)
    match = re.search(r'name="sesskey"\s+value="([A-Za-z0-9]+)"', html)
    return match.group(1) if match else None


def clean_text(value: Any) -> str:
    """Moodle web-service strings can arrive HTML-escaped twice ('&amp;amp;')."""
    text = str(value or "")
    for _ in range(3):
        unescaped = html_lib.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    return re.sub(r"\s+", " ", text).strip()


def parse_enrolled_courses(data: Any) -> list[Course]:
    data = unwrap_ajax(data)
    courses = data.get("courses") if isinstance(data, dict) else None
    if courses is None:
        raise ParseError(SOURCE, "enrolled-courses response has no 'courses' list")
    return [
        Course(
            id=int(c["id"]),
            shortname=clean_text(c.get("shortname") or c.get("fullname")),
            fullname=clean_text(c.get("fullname") or c.get("shortname")),
        )
        for c in courses
    ]


def parse_action_events(data: Any, courses: dict[int, Course] | None = None) -> list[ScrapedItem]:
    """Upcoming action events (assignments due, quizzes closing) as items."""
    data = unwrap_ajax(data)
    events = data.get("events") if isinstance(data, dict) else None
    if events is None:
        raise ParseError(SOURCE, "action-events response has no 'events' list")
    items: list[ScrapedItem] = []
    for event in events:
        course_info = event.get("course") or {}
        course_id = course_info.get("id") or event.get("courseid")
        course = None
        if courses and course_id in courses:
            course = courses[course_id].shortname
        course = course or course_info.get("shortname") or course_info.get("fullname") or None
        url = event.get("url") or ""
        cmid = _query_id(url) or str(event.get("instance") or event["id"])
        module = event.get("modulename") or "event"
        timestamp = event.get("timesort") or event.get("timestart")
        name = re.sub(r"\s+(is\s+due|is\s+due\s+to\s+be\s+graded|closes)$", "", event["name"])
        is_task = module in {"assign", "quiz", "workshop", "lesson"}
        items.append(
            ScrapedItem(
                source=SOURCE,
                item_type="assignment" if is_task else "calendar_event",
                item_id=f"{module}:{cmid}",
                title=name.strip(),
                course=course,
                due_date=iso(datetime.fromtimestamp(int(timestamp), UTC)) if timestamp else None,
                status="pending" if is_task else None,
                link_key=str(event["id"]),
                metadata={"url": url, "modulename": module, "eventtype": event.get("eventtype")},
            )
        )
    return items


# -- HTML pages --------------------------------------------------------------


def parse_course_links(html: str, base_url: str, sel: Selectors | None = None) -> list[Course]:
    """Fallback when the enrolled-courses AJAX call is refused."""
    sel = sel or default_selectors()
    soup = BeautifulSoup(html, "html.parser")
    seen: dict[int, Course] = {}
    for link in soup.select(sel.get("dashboard.course_link")):
        course_id = _query_id(urljoin(base_url, link.get("href", "")))
        name = _text(link)
        if course_id and course_id.isdigit() and name and int(course_id) not in seen:
            seen[int(course_id)] = Course(int(course_id), name, name)
    return list(seen.values())


def _parse_due_text(text: str, fmt: str, tz: str) -> str | None:
    text = text.strip()
    if not text or text in {"-", "No due date"}:
        return None
    try:
        local = datetime.strptime(text, fmt).replace(tzinfo=ZoneInfo(tz))
    except ValueError:
        return None
    return iso(local)


NOT_SUBMITTED_PHRASES = ("no submission", "not submitted", "draft", "no attempt")


def _assignment_status(submission: str, grade: str, submitted_words: list[str]) -> str:
    submission = submission.lower()
    if grade and grade != "-":
        return "graded"
    # "Draft (not submitted)" contains "submitted" but still needs handing in.
    if any(w in submission for w in NOT_SUBMITTED_PHRASES):
        return "pending"
    if any(w in submission for w in submitted_words):
        return "submitted"
    return "pending"


def _parse_overview_rows(rows: list[Tag], course: str, sel: Selectors) -> list[ScrapedItem]:
    """Moodle 5's course activity overview: every cell labels its field and value."""
    submitted_words = [w.lower() for w in sel.get("assign_index.submitted_text")]
    items: list[ScrapedItem] = []
    for row in rows:
        cmid = row.get(sel.get("assign_overview.cmid_attribute"))
        if not cmid:
            continue
        cells: dict[str, Tag] = {}
        for cell in row.select(sel.get("assign_overview.cell")):
            cells[str(cell.get("data-mdl-overview-item", "")).lower()] = cell

        def value(key: str, cells: dict[str, Tag] = cells) -> str:
            cell = cells.get(key)
            return str(cell.get("data-mdl-overview-value") or "").strip() if cell else ""

        name_cell = cells.get("name")
        link = name_cell.select_one("a[href]") if name_cell else None
        # Titles carry decorative icons ("📤 Challenge 1"); keep from the first letter/digit.
        title = re.sub(r"^[^\w(\[]+", "", clean_text(value("name") or _text(link)))
        due = value("duedate")
        grade_cell = cells.get("grade")
        grade = _text(grade_cell) if grade_cell else ""
        items.append(
            ScrapedItem(
                source=SOURCE,
                item_type="assignment",
                item_id=f"assign:{cmid}",
                title=title,
                course=course,
                due_date=iso(datetime.fromtimestamp(int(due), tz=UTC)) if due.isdigit() else None,
                status=_assignment_status(value("submissionstatus"), grade, submitted_words),
                metadata={
                    "url": link.get("href") if link else None,
                    "modulename": "assign",
                    "grade": grade or None,
                },
            )
        )
    return items


def parse_assignment_index(
    html: str, course: str, tz: str = "America/Halifax", sel: Selectors | None = None
) -> list[ScrapedItem]:
    """The course's assignments with due date and submission status.

    Reads Moodle 5's activity overview (where mod/assign/index.php now leads) and
    falls back to the classic assignment index table.
    """
    sel = sel or default_selectors()
    soup = BeautifulSoup(html, "html.parser")
    overview_rows = soup.select(sel.get("assign_overview.row"))
    if overview_rows:
        return _parse_overview_rows(overview_rows, course, sel)
    tables = soup.select(sel.get("assign_index.table"))
    if not tables:
        if soup.select(sel.get("assign_overview.overview_page")) and not soup.select(
            sel.get("assign_overview.section")
        ):
            return []  # an activity overview with no Assignments section: none in the course
        if soup.select(sel.get("assign_index.empty_notice")):
            return []
        raise ParseError(SOURCE, "selector 'assign_index.table' matched nothing on the page")
    submitted_words = [w.lower() for w in sel.get("assign_index.submitted_text")]
    due_col = sel.get("assign_index.due_column")
    sub_col = sel.get("assign_index.submission_column")
    grade_col = sel.get("assign_index.grade_column")
    items: list[ScrapedItem] = []
    for row in tables[0].select(sel.get("assign_index.row")):
        link = row.select_one(sel.get("assign_index.name_link"))
        if link is None:
            continue
        cells = row.find_all(["td", "th"])
        cmid = _query_id(link.get("href", ""))
        if not cmid:
            continue
        submission = _text(cells[sub_col]) if len(cells) > sub_col else ""
        grade = _text(cells[grade_col]) if len(cells) > grade_col else ""
        status = _assignment_status(submission, grade, submitted_words)
        due_text = _text(cells[due_col]) if len(cells) > due_col else ""
        items.append(
            ScrapedItem(
                source=SOURCE,
                item_type="assignment",
                item_id=f"assign:{cmid}",
                title=_text(link),
                course=course,
                due_date=_parse_due_text(due_text, sel.get("assign_index.due_format"), tz),
                status=status,
                metadata={"url": link.get("href"), "modulename": "assign", "grade": grade or None},
            )
        )
    return items


def parse_news_forum_link(html: str, base_url: str, sel: Selectors | None = None) -> str | None:
    sel = sel or default_selectors()
    soup = BeautifulSoup(html, "html.parser")
    wanted = str(sel.get("course_page.news_forum_text")).lower()
    links = soup.select(sel.get("course_page.news_forum_link"))
    for link in links:
        if wanted in _text(link).lower():
            return urljoin(base_url, link.get("href", ""))
    return None


def parse_news_forum(html: str, course: str, sel: Selectors | None = None) -> list[ScrapedItem]:
    sel = sel or default_selectors()
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select(sel.get("news_forum.discussion"))
    if not rows:
        if soup.select(sel.get("news_forum.empty_notice")):
            return []
        raise ParseError(SOURCE, "selector 'news_forum.discussion' matched nothing on the page")
    items: list[ScrapedItem] = []
    for row in rows:
        link = row.select_one(sel.get("news_forum.title_link"))
        if link is None:
            continue
        href = link.get("href", "")
        discussion_id = _query_id(href, "d") or href
        posted = row.select_one(sel.get("news_forum.posted_time"))
        posted_at = None
        if posted is not None and posted.get("datetime"):
            try:
                posted_at = iso(datetime.fromisoformat(posted["datetime"].replace("Z", "+00:00")))
            except ValueError:
                posted_at = None
        items.append(
            ScrapedItem(
                source=SOURCE,
                item_type="announcement",
                item_id=f"discussion:{discussion_id}",
                title=_text(link),
                course=course,
                metadata={
                    "url": href,
                    "author": _text(row.select_one(sel.get("news_forum.author"))) or None,
                    "posted_at": posted_at,
                },
            )
        )
    return items


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")


@dataclass
class Participant:
    name: str
    email: str | None
    roles: str  # lower-case role text, e.g. "teacher, non-editing teacher"


def _header_index(table: Tag, words: list[str]) -> int | None:
    """Column index whose header contains one of `words` (case-insensitive)."""
    for index, th in enumerate(table.select("thead th")):
        text = _text(th).lower()
        if any(w in text for w in words):
            return index
    return None


def person_name(node: Tag | None) -> str:
    """A person's name from a profile link, without the initials badge or picture."""
    if node is None:
        return ""
    node = copy.copy(node)
    for extra in node.select(".userinitials, img, .userpicture"):
        extra.decompose()
    return _text(node)


def parse_participant_rows(html: str, sel: Selectors | None = None) -> list[Participant]:
    """Every real row of the participants table (Moodle pads pages with empty rows).

    Columns are found by header text, since which columns appear depends on what
    the viewer may see (students get no email column at UPEI).
    """
    sel = sel or default_selectors()
    soup = BeautifulSoup(html, "html.parser")
    tables = soup.select(sel.get("participants.table"))
    if not tables:
        count = soup.select_one(sel.get("participants.count"))
        if count is not None and re.match(r"\s*0\b", _text(count)):
            return []  # "0 participants found": a filter matched no one visible
        raise ParseError(SOURCE, "selector 'participants.table' matched nothing on the page")
    table = tables[0]
    roles_at = _header_index(table, [w.lower() for w in sel.get("participants.roles_header")])
    email_at = _header_index(table, [w.lower() for w in sel.get("participants.email_header")])
    people: list[Participant] = []
    for row in table.select(sel.get("participants.row")):
        if "emptyrow" in (row.get("class") or []):
            continue
        cells = row.find_all(["td", "th"], recursive=False)
        if roles_at is not None and roles_at < len(cells):
            roles = _text(cells[roles_at])
        else:
            roles = _text(row.select_one(sel.get("participants.roles")))
        if email_at is not None and email_at < len(cells):
            email_text = _text(cells[email_at])
        else:
            email_text = _text(row.select_one(sel.get("participants.email")))
        name = person_name(row.select_one(sel.get("participants.name")))
        match = _EMAIL.search(email_text)
        if name:
            people.append(
                Participant(name, match.group(0).lower() if match else None, roles.lower())
            )
    return people


def is_teacher(person: Participant, sel: Selectors | None = None) -> bool:
    sel = sel or default_selectors()
    return any(role.lower() in person.roles for role in sel.get("participants.teacher_roles"))


def parse_participants(html: str, course: str, sel: Selectors | None = None) -> list[Teacher]:
    """Teachers and TAs of a course; email is None when Moodle hides it."""
    sel = sel or default_selectors()
    return [
        Teacher(course=course, name=p.name, email=p.email)
        for p in parse_participant_rows(html, sel)
        if is_teacher(p, sel)
    ]


def fetch_teachers(page: MoodlePage, course: Course, sel: Selectors) -> list[Teacher]:
    """Teachers only, from one small role-filtered page per teacher role.

    Moodle applies a role filter only when someone in the course holds that role;
    otherwise it returns everyone. Either way the teachers are read from the rows
    returned, so an ignored filter needs no second request: it means nobody has
    that role. "0 participants found" (teachers hidden from students) is empty.
    """
    base = page.base_url
    found: dict[str, Teacher] = {}
    for role_id in sel.get("participants.teacher_role_ids"):
        page.goto(f"{base}/user/index.php?id={course.id}&roleid={role_id}&perpage=100")
        for person in parse_participant_rows(page.html(), sel):
            if is_teacher(person, sel):
                found.setdefault(
                    person.name,
                    Teacher(course=course.shortname, name=person.name, email=person.email),
                )
    return list(found.values())


# -- navigation --------------------------------------------------------------


class MoodlePage(Protocol):
    """What the scraper needs from a logged-in browser (MoodleBrowser in production)."""

    base_url: str

    def goto(self, url: str) -> str: ...

    def html(self) -> str: ...

    def ajax(self, sesskey: str, method: str, args: dict[str, Any]) -> Any: ...


AJAX_JS = """
async ([url, body]) => {
  const r = await fetch(url, {method: 'POST', credentials: 'same-origin',
    headers: {'Content-Type': 'application/json'}, body});
  return {status: r.status, text: await r.text()};
}
"""


class PlaywrightMoodlePage:
    """Adapts MoodleBrowser to MoodlePage."""

    def __init__(self, browser: Any):
        self._browser = browser
        self.base_url = browser.base_url

    def goto(self, url: str) -> str:
        return self._browser.goto(url)

    def html(self) -> str:
        return self._browser.page.content()

    def ajax(self, sesskey: str, method: str, args: dict[str, Any]) -> Any:
        url = f"{self.base_url}/lib/ajax/service.php?sesskey={sesskey}&info={method}"
        body = json.dumps([{"index": 0, "methodname": method, "args": args}])
        result = self._browser.page.evaluate(AJAX_JS, [url, body])
        if result["status"] >= 400:
            raise AjaxRefused(f"HTTP {result['status']}")
        return result["text"]


def _fetch_courses(page: MoodlePage, sesskey: str | None, dashboard_html: str) -> list[Course]:
    if sesskey:
        try:
            return parse_enrolled_courses(
                page.ajax(
                    sesskey,
                    "core_course_get_enrolled_courses_by_timeline_classification",
                    {"offset": 0, "limit": 0, "classification": "inprogress", "sort": "fullname"},
                )
            )
        except AjaxRefused as exc:
            log.info("enrolled-courses AJAX refused (%s); parsing the dashboard", exc)
    return parse_course_links(dashboard_html, page.base_url)


def _fetch_action_events(
    page: MoodlePage, sesskey: str | None, courses: dict[int, Course], now: datetime
) -> list[ScrapedItem] | None:
    if not sesskey:
        return None
    try:
        return parse_action_events(
            page.ajax(
                sesskey,
                "core_calendar_get_action_events_by_timesort",
                {
                    "limitnum": 50,
                    "timesortfrom": int((now - timedelta(days=14)).timestamp()),
                    "limittononsuspendedevents": True,
                },
            ),
            courses,
        )
    except AjaxRefused as exc:
        log.info("action-events AJAX refused (%s); using assignment pages only", exc)
        return None


def _merge_assignments(
    events: list[ScrapedItem], index_items: list[ScrapedItem]
) -> list[ScrapedItem]:
    """Index pages give status for every assignment; action events give the event id."""
    merged = {i.item_id: i for i in index_items}
    for event in events:
        existing = merged.get(event.item_id)
        if existing is None:
            merged[event.item_id] = event
            continue
        existing.link_key = event.link_key
        existing.due_date = event.due_date or existing.due_date
        existing.metadata = {**existing.metadata, **event.metadata}
    return list(merged.values())


def list_courses(page: MoodlePage) -> list[Course]:
    """The student's current courses (signed-in session; raises SessionExpiredError)."""
    page.goto(f"{page.base_url}/my/")
    dashboard_html = page.html()
    return _fetch_courses(page, parse_sesskey(dashboard_html), dashboard_html)


def scrape_moodle(
    page: MoodlePage, now: datetime, tz: str = "America/Halifax", sel: Selectors | None = None
) -> MoodleScrape:
    """Scrape every enrolled course. `complete` is True only if every course parsed.

    Raises SessionExpiredError if the session is gone; a single course failing only
    makes the scrape incomplete.
    """
    sel = sel or default_selectors()
    base = page.base_url
    page.goto(f"{base}/my/")
    dashboard_html = page.html()
    sesskey = parse_sesskey(dashboard_html)

    courses = _fetch_courses(page, sesskey, dashboard_html)
    if not courses:
        raise ParseError(SOURCE, "no enrolled courses were found")
    by_id = {c.id: c for c in courses}
    events = _fetch_action_events(page, sesskey, by_id, now)

    result = MoodleScrape(complete=True)
    events_by_course: dict[str | None, list[ScrapedItem]] = {}
    for event in events or []:
        events_by_course.setdefault(event.course, []).append(event)

    for course in courses:
        name = course.shortname
        try:
            page.goto(f"{base}/mod/assign/index.php?id={course.id}")
            index_items = parse_assignment_index(page.html(), name, tz, sel)
            course_events = events_by_course.pop(name, [])
            course_items = _merge_assignments(course_events, index_items)

            page.goto(f"{base}/course/view.php?id={course.id}")
            forum_url = parse_news_forum_link(page.html(), base, sel)
            if forum_url:
                page.goto(forum_url)
                course_items.extend(parse_news_forum(page.html(), name, sel))
            for item in course_items:
                item.metadata["course_id"] = course.id
            result.items.extend(course_items)

            result.teachers[name] = fetch_teachers(page, course, sel)
        except SessionExpiredError:
            raise
        except SourceError as exc:
            result.complete = False
            result.errors.append(f"{name}: {exc.reason}")
            log.warning("Moodle course %s failed: %s", name, exc.reason)

    # Events for courses not in the course list (e.g. site events) are still useful.
    for leftover in events_by_course.values():
        result.items.extend(leftover)
    return result
