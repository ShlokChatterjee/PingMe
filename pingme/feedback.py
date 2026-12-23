"""Settings, Send feedback: a prefilled GitHub issue for beta testers.

The issue carries the PingMe version, the system, which parts of setup are done, and
the most recent warnings and errors from the log, scrubbed. It never carries email
content, briefs, item titles, teacher names, addresses, links, file paths under the
student's folders, or secrets: log lines are reduced to what helps debugging, and
anything that looks like personal data is replaced with a <placeholder>. The issue
form opens in the browser, so the student sees and can edit everything before
submitting, and the repository is public, which the page says plainly.
"""

from __future__ import annotations

import contextlib
import functools
import platform
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from pingme import __version__
from pingme.updates import REPO

ISSUE_TEMPLATE = "beta-feedback.yml"
NEW_ISSUE = f"https://github.com/{REPO}/issues/new"
MAX_RECORDS = 12  # most recent warnings and errors
MAX_LINES_PER_RECORD = 12  # a traceback is cut to its last lines
MAX_LOG_CHARS = 3000  # keeps the issue address well under browser limits
TAIL_BYTES = 256 * 1024  # only the end of the log is read

SOURCE_NAMES = {"moodle": "Moodle", "moodle_ics": "Calendar feed", "gmail": "Gmail"}

# A record starts with the LOG_FORMAT prefix: "2026-12-23 16:04:55,385 LEVEL logger: ".
_RECORD = re.compile(r"^\d{4}-\d{2}-\d{2} (\d{2}:\d{2}:\d{2}),\d+ (\w+) ([\w.]+): (.*)$")
_PROBLEM_LEVELS = {"WARNING", "ERROR", "CRITICAL"}

_SCRUBS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "<email>"),
    (re.compile(r"\b(?:https?|webcal|file)://\S+", re.I), "<link>"),
    (re.compile(r"\b[A-Za-z]:\\Users\\[^\\\s\"']+", re.I), r"C:\\Users\\<user>"),
    (re.compile(r"/(?:home|Users)/[^/\s\"']+"), "/home/<user>"),
    # Course codes such as MATH 2920 or CS-1910 say which courses a student takes.
    (re.compile(r"\b[A-Z]{2,5}[ -]?\d{3,4}[A-Z]?\b"), "<course>"),
    # Long tokens: session ids, calendar keys, hashes.
    (re.compile(r"\b[A-Za-z0-9_-]{24,}\b"), "<token>"),
]
# Quoted values are where titles, names and course text end up in messages; only
# PingMe's own Moodle selector names (from selectors.yaml) are kept.
_QUOTED = re.compile(r"""(['"])([^'"\n]{2,})\1""")
# Messages that name a course, a person or an item after a known lead-in: the name
# runs to a verb such as "failed" (course names can hold ; or ,), else to punctuation.
_VERBS = r"(?:failed|could|is|was|were|not|found|has|had|marked|did)\b"
_NAMED = re.compile(
    r"(\b(?:course|for|teacher|item|title|from|subject)\s+(?:<course>\s*)?)"
    rf"(?!<|{_VERBS})(?:[^\s(][^\n]{{0,119}}?(?=\s+{_VERBS})"
    r"|[^\s:;,()][^:;,()\n]{0,59}?(?=[:;,()\n]|$))",
    re.I,
)


@functools.cache
def _selector_words() -> frozenset[str]:
    """Every key and value in selectors.yaml: debugging detail, never personal."""
    import yaml

    from pingme.sources.moodle_parser import SELECTORS_PATH

    words: set[str] = set()

    def walk(node: Any, path: str = "") -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                dotted = f"{path}.{key}" if path else str(key)
                words.update((str(key), dotted))  # messages name them as "group.key"
                walk(value, dotted)
        elif isinstance(node, list):
            for value in node:
                walk(value, path)
        elif isinstance(node, str):
            words.add(node)

    with contextlib.suppress(OSError, yaml.YAMLError):
        walk(yaml.safe_load(SELECTORS_PATH.read_text(encoding="utf-8")))
    return frozenset(words)


def _quoted(match: re.Match[str]) -> str:
    quote, inner = match.groups()
    return match.group(0) if inner in _selector_words() else f"{quote}<text>{quote}"


# Traceback frames: keep the module path inside PingMe or a library, drop the rest.
_FRAME = re.compile(r'^(\s*File ")([^"]*?)(", line \d+.*)$')
_FRAME_KEEP = re.compile(r"[\\/]((?:pingme|site-packages|Lib)[\\/].+)$")


def _frame(match: re.Match[str]) -> str:
    inner = _FRAME_KEEP.search(match.group(2))
    path = inner.group(1).replace("\\", "/") if inner else "<file>"
    return f"{match.group(1)}{path}{match.group(3)}"


def scrub(text: str, folders: Iterable[Path] = ()) -> str:
    """Replace personal data in one log line with placeholders."""
    frame = _FRAME.match(text)
    if frame:
        return _frame(frame)
    for folder in folders:
        for form in {str(folder), str(folder).replace("\\", "/")}:
            if form and len(form) > 3:
                text = text.replace(form, "<folder>")
    text = _QUOTED.sub(_quoted, text)
    for pattern, replacement in _SCRUBS:
        text = pattern.sub(replacement, text)
    return _NAMED.sub(lambda m: m.group(1) + "<name>", text)


def recent_problems(log_file: Path | None, folders: Iterable[Path] = ()) -> list[str]:
    """The last MAX_RECORDS warnings and errors (with traceback tails), scrubbed."""
    if log_file is None or not log_file.is_file():
        return []
    with log_file.open("rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - TAIL_BYTES))
        lines = f.read().decode("utf-8", "replace").splitlines()
    folders = list(folders)
    records: list[list[str]] = []
    keep = False
    for line in lines:
        match = _RECORD.match(line)
        if match:
            time, level, logger, message = match.groups()
            keep = level in _PROBLEM_LEVELS
            if keep:
                records.append([f"{time} {level} {logger}: {scrub(message, folders)}"])
        elif keep and records and line.strip():
            records[-1].append(scrub(line.rstrip(), folders))
    out = []
    for record in records[-MAX_RECORDS:]:
        head, rest = record[0], record[1:]
        if len(rest) > MAX_LINES_PER_RECORD:
            rest = ["    ..."] + rest[-MAX_LINES_PER_RECORD:]
        out.append("\n".join([head, *rest]))
    return out


@dataclass(frozen=True)
class FeedbackReport:
    version: str
    system: str
    log: str

    def issue_url(self) -> str:
        """A new issue on the beta-feedback form, with version, system and log filled in."""
        query = {
            "template": ISSUE_TEMPLATE,
            "title": "[Beta] ",
            "version": self.version,
            "system": self.system,
            "logs": self.log or "(no recent warnings or errors)",
        }
        return f"{NEW_ISSUE}?{urlencode(query)}"


def _system_line() -> str:
    build = "installed app" if getattr(sys, "frozen", False) else "from source"
    if sys.platform == "win32":
        release, version = platform.release(), platform.version()
        name = f"Windows {release} ({version})"
    elif sys.platform == "darwin":
        name = f"macOS {platform.mac_ver()[0]}"
    else:
        name = platform.system() or sys.platform
    return f"{name}, {build}, Python {platform.python_version()}"


def _yes(flag: bool) -> str:
    return "yes" if flag else "no"


def build_report(service: Any) -> FeedbackReport:
    summary = service.status()
    settings = service.settings
    sources = ", ".join(
        f"{SOURCE_NAMES.get(s.source, s.source)} {s.state if s.known else 'not run yet'}"
        for s in summary.sources
        if s.source in summary.configured_sources
    )
    system = "\n".join(
        [
            _system_line(),
            f"Setup finished: {_yes(not service.setup_needed())}",
            f"Moodle sign-in: {summary.moodle_session}",
            f"Sources: {sources or 'none yet'}",
            f"Email briefs: {_yes(summary.email_configured)}, "
            f"Claude key: {_yes(summary.llm_configured)}, "
            f"paused: {_yes(summary.paused)}",
        ]
    )
    folders = [settings.data_dir.resolve(), Path.home()]
    problems = recent_problems(settings.log_file, folders)
    log = ""
    for record in reversed(problems):  # newest first until the budget runs out
        if len(log) + len(record) + 1 > MAX_LOG_CHARS:
            break
        log = record + ("\n" + log if log else "")
    return FeedbackReport(__version__, system, log)
