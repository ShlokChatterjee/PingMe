"""Capture sanitized Moodle pages for parser fixtures (`python -m pingme capture`).

Runs the real scraper through a recording page, so the capture holds exactly the
pages and AJAX replies PingMe reads. Names, email addresses, profile ids and the
session key are replaced before anything is written. Output goes under the
git-ignored data directory; review it before copying files into tests/fixtures.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from pingme.sources.errors import SessionExpiredError, SourceError
from pingme.sources.moodle_parser import (
    MoodlePage,
    MoodleScrape,
    parse_sesskey,
    person_name,
    scrape_moodle,
)

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PROFILE_ID_RE = re.compile(r"(/user/(?:view|profile)\.php\?(?:[^\"'\s<>]*?&(?:amp;)?)?id=)(\d+)")
WORD_RE = re.compile(r"[^\W\d_][\w'.-]*")
INITIALS_RE = re.compile(r'(<span class="userinitials[^"]*"[^>]*>)[^<]{1,4}(</span>)')
USER_ID_JSON_RE = re.compile(r'("user_?id"\s*:\s*)(\d+)', re.IGNORECASE)
# The calendar feed token, and user ids in query strings and form fields.
AUTHTOKEN_RE = re.compile(r"(authtoken(?:=|%3D|\"\s*value=\"))([A-Za-z0-9]+)", re.IGNORECASE)
# A user's picture lives under their personal context id, which identifies them.
USER_PICTURE_RE = re.compile(r"(pluginfile\.php/)(\d+)(/user/icon/)")
USER_ID_PARAM_RE = re.compile(
    r"""((?:[?&]|&amp;|%26|%3F)userid(?:=|%3D)|name="userid"\s+value="|data-user-?id=")(\d+)""",
    re.IGNORECASE,
)
# Text of these is always a person's name, whatever characters it contains.
PROFILE_LINK_SELECTORS = (
    'a[href*="/user/view.php"]',
    'a[href*="/user/profile.php"]',
    'th a[href*="/user/"]',
)
# These usually hold a name, but may hold other text; only name-shaped text counts.
NAME_SELECTORS = (
    ".usertext",
    ".logininfo a",
    ".author a",
    "td.author",
)
LINK_LABELS = {"view profile", "log out", "my courses", "edit profile", "profile"}
PAGE_KINDS = (
    ("/my/", "dashboard"),
    ("/mod/assign/index.php", "assign_index"),
    ("/course/view.php", "course"),
    ("/mod/forum/view.php", "forum"),
    ("/user/index.php", "participants"),
    ("/calendar/export.php", "calendar_export"),
)


@dataclass
class Recorded:
    kind: str
    name: str
    content: str


@dataclass
class CaptureResult:
    records: list[Recorded] = field(default_factory=list)
    scrape: MoodleScrape | None = None
    error: str | None = None
    notes: list[str] = field(default_factory=list)


class RecordingPage:
    """Wraps a MoodlePage and keeps every page and AJAX reply it returns."""

    def __init__(self, inner: MoodlePage):
        self.inner = inner
        self.base_url = inner.base_url
        self.records: list[Recorded] = []
        self._url = ""
        self._names: dict[str, int] = {}

    def goto(self, url: str) -> str:
        self._url = url
        return self.inner.goto(url)

    def html(self) -> str:
        content = self.inner.html()
        kind = page_kind(self._url)
        self.records.append(Recorded(kind, self._file_name(kind, self._url, "html"), content))
        return content

    def ajax(self, sesskey: str, method: str, args: dict[str, Any]) -> Any:
        try:
            reply = self.inner.ajax(sesskey, method, args)
        except Exception as exc:
            self.records.append(
                Recorded(
                    "ajax",
                    self._file_name("ajax", method, "json"),
                    json.dumps({"refused": type(exc).__name__, "detail": str(exc)}),
                )
            )
            raise
        text = reply if isinstance(reply, str) else json.dumps(reply)
        self.records.append(Recorded("ajax", self._file_name("ajax", method, "json"), text))
        return reply

    def _file_name(self, kind: str, url_or_method: str, ext: str) -> str:
        if kind == "ajax":
            stem = f"ajax_{url_or_method}"
        else:
            query = parse_qs(urlparse(url_or_method).query)
            ident = (query.get("id") or query.get("f") or [""])[0]
            stem = f"{kind}_{ident}" if ident else kind
        count = self._names.get(stem, 0)
        self._names[stem] = count + 1
        return f"{stem}.{ext}" if count == 0 else f"{stem}_{count + 1}.{ext}"


def page_kind(url: str) -> str:
    path = urlparse(url).path
    for marker, kind in PAGE_KINDS:
        if marker in path or path.endswith(marker.rstrip("/")):
            return kind
    return "page"


class Scrubber:
    """Replaces personal details consistently across every captured file."""

    def __init__(self) -> None:
        self.names: dict[str, str] = {}
        self.emails: dict[str, str] = {}
        self.user_ids: dict[str, str] = {}
        self.secrets: set[str] = set()
        self._by_first: dict[str, list[tuple[str, str]]] = {}
        self._index_size = 0

    def learn(self, records: list[Recorded]) -> None:
        for record in records:
            if record.name.endswith(".html"):
                soup = BeautifulSoup(record.content, "html.parser")
                for selector in PROFILE_LINK_SELECTORS:
                    for node in soup.select(selector):
                        self._add_name(person_name(node), trusted=True)
                for selector in NAME_SELECTORS:
                    for node in soup.select(selector):
                        self._add_name(person_name(node))
                for badge in soup.select(".userinitials[title], .userinitials[aria-label]"):
                    label = str(badge.get("title") or badge.get("aria-label") or "")
                    self._add_name(label, trusted=True)
                sesskey = parse_sesskey(record.content)
                if sesskey:
                    self.secrets.add(sesskey)

    def _add_name(self, text: str, trusted: bool = False) -> None:
        """Remember a name to replace.

        `trusted` text comes from a profile link, so any characters are allowed
        ("Name (nickname) Surname", "Name -"). Otherwise only 2-5 plain words count.
        The name is also stored without tokens that hold no letter, so ". Name"
        and "Name -" are caught wherever the bare name appears.
        """
        text = re.sub(r"\s+", " ", text).strip()
        if not text or len(text) > 80 or text.lower() in LINK_LABELS:
            return
        words = text.split(" ")
        if not trusted and (
            not 2 <= len(words) <= 5 or not all(re.fullmatch(r"[^\W\d_][\w'.-]*", w) for w in words)
        ):
            return
        core = " ".join(w for w in words if any(ch.isalpha() for ch in w))
        for variant in dict.fromkeys((text, core)):
            if variant and WORD_RE.match(variant) and variant.lower() not in LINK_LABELS:
                alias = self.names.get(text) or f"Person {len(self.names) + 1}"
                self.names.setdefault(variant, alias)

    def scrub(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "SESSKEY")
        text = self._replace_names(text)
        text = INITIALS_RE.sub(r"\1PP\2", text)
        text = EMAIL_RE.sub(self._email, text)
        text = AUTHTOKEN_RE.sub(r"\1AUTHTOKEN", text)
        text = PROFILE_ID_RE.sub(lambda m: m.group(1) + self._user_id(m.group(2)), text)
        text = USER_ID_PARAM_RE.sub(lambda m: m.group(1) + self._user_id(m.group(2)), text)
        text = USER_PICTURE_RE.sub(
            lambda m: m.group(1) + self._user_id("context:" + m.group(2)) + m.group(3), text
        )
        return USER_ID_JSON_RE.sub(lambda m: m.group(1) + self._user_id(m.group(2)), text)

    def _replace_names(self, text: str) -> str:
        """Replace every known name in one linear scan over the words of `text`.

        Names are indexed by their first word, so each word costs one dict lookup
        however many names are known (a 1,000-name regex alternation was too slow
        on multi-megabyte pages).
        """
        if not self.names:
            return text
        if self._index_size != len(self.names):
            self._by_first = {}
            for name, alias in self.names.items():
                first = name.split(" ", 1)[0].lower()
                self._by_first.setdefault(first, []).append((name.lower(), alias))
            for candidates in self._by_first.values():
                candidates.sort(key=lambda c: len(c[0]), reverse=True)  # longest first
            self._index_size = len(self.names)
        lower = text.lower()
        out: list[str] = []
        last = 0
        for word in WORD_RE.finditer(text):
            start = word.start()
            if start < last:
                continue  # inside a name already replaced
            for name, alias in self._by_first.get(word.group(0).lower(), ()):
                end = start + len(name)
                after = lower[end : end + 1]
                if lower.startswith(name, start) and not (after.isalnum() or after == "_"):
                    out.append(text[last:start])
                    out.append(alias)
                    last = end
                    break
        out.append(text[last:])
        return "".join(out)

    def _email(self, match: re.Match[str]) -> str:
        address = match.group(0).lower()
        if address not in self.emails:
            self.emails[address] = f"person{len(self.emails) + 1}@example.edu"
        return self.emails[address]

    def _user_id(self, value: str) -> str:
        if value not in self.user_ids:
            self.user_ids[value] = str(900000 + len(self.user_ids) + 1)
        return self.user_ids[value]


def capture(page: MoodlePage, now: datetime, tz: str) -> CaptureResult:
    """Run the scraper through a recording page.

    Parse errors are reported in the result; an expired session raises.
    """
    recorder = RecordingPage(page)
    result = CaptureResult()
    try:
        result.scrape = scrape_moodle(recorder, now, tz)
    except SessionExpiredError:
        raise  # nothing useful to capture: the caller tells the user to run relogin
    except SourceError as exc:
        result.error = exc.reason
    result.records = recorder.records
    return result


def capture_calendar_export(result: CaptureResult, browser: Any) -> None:
    """Add the calendar export page, before and after "Get calendar URL", to a capture.

    Problems are noted in the report; an expired session raises.
    """
    from pingme.sources.calendar_export import export_calendar

    try:
        export = export_calendar(browser)
    except SessionExpiredError:
        raise
    except SourceError as exc:
        result.notes.append(f"calendar export: {exc.reason}")
        return
    except Exception as exc:  # a diagnostic extra: never lose the rest of the capture
        result.notes.append(f"calendar export failed ({type(exc).__name__})")
        return
    result.records.append(Recorded("calendar_export", "calendar_export.html", export.form_html))
    result.records.append(
        Recorded("calendar_export", "calendar_export_url.html", export.result_html)
    )
    result.notes.append("calendar export: address found (token scrubbed)")


def report_lines(result: CaptureResult, scrubber: Scrubber) -> list[str]:
    lines = [f"Captured {len(result.records)} files."]
    if result.error:
        lines.append(f"Scrape stopped: {result.error}")
    scrape = result.scrape
    if scrape is not None:
        lines.append(f"Scrape complete: {'yes' if scrape.complete else 'no'}")
        per_course: dict[str, dict[str, int]] = {}
        for item in scrape.items:
            counts = per_course.setdefault(item.course or "(no course)", {})
            counts[item.item_type] = counts.get(item.item_type, 0) + 1
        for course, counts in sorted(per_course.items()):
            summary = ", ".join(f"{n} {kind}" for kind, n in sorted(counts.items()))
            teachers = len(scrape.teachers.get(course, []))
            lines.append(f"  {course}: {summary}; {teachers} teacher(s)")
        for course, teachers in sorted(scrape.teachers.items()):
            if course not in per_course:
                lines.append(f"  {course}: no items; {len(teachers)} teacher(s)")
        lines.extend(f"  error: {e}" for e in scrape.errors)
    lines.extend(result.notes)
    lines.append(
        f"Scrubbed {len(scrubber.names)} names, {len(scrubber.emails)} email addresses, "
        f"{len(scrubber.user_ids)} profile ids."
    )
    lines.append(
        "Review every file before copying any into tests/fixtures/moodle: the scrubber "
        "catches names in profile links and author fields, not names written in text."
    )
    return lines


def write_capture(result: CaptureResult, out_dir: Path) -> list[str]:
    scrubber = Scrubber()
    scrubber.learn(result.records)
    out_dir.mkdir(parents=True, exist_ok=True)
    for record in result.records:
        (out_dir / record.name).write_text(scrubber.scrub(record.content), encoding="utf-8")
    lines = report_lines(result, scrubber)
    report = scrubber.scrub("\n".join(lines) + "\n")
    (out_dir / "capture_report.txt").write_text(report, encoding="utf-8")
    return report.splitlines()
