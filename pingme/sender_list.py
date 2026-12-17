"""Relevant senders: course teachers from Moodle plus the user's allowlist (R4-R6, F3).

- `senders` prints the list to paste into the Outlook redirect rule.
- `SenderDirectory.tag` maps an email sender to a course or allowlist label.
- After each Moodle scrape, teacher addresses missing from the last printed list
  produce one notification and a line in every brief until `senders` is rerun.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from pingme.clock import Clock, iso
from pingme.storage.database import Database
from pingme.storage.models import Teacher

log = logging.getLogger(__name__)

NewTeacherNotifier = Callable[[list[Teacher]], None]


def normalize_pattern(pattern: str) -> str:
    """`Prof@UPEI.ca` -> `prof@upei.ca`; `@upei.ca` or `upei.ca` -> `upei.ca`."""
    value = pattern.strip().lower()
    if value.startswith("@"):
        value = value[1:]
    if not value or " " in value or "." not in value.split("@")[-1]:
        raise ValueError(f"'{pattern}' is not an email address or domain")
    return value


# -- teachers ----------------------------------------------------------------


def store_teachers(db: Database, teachers: dict[str, list[Teacher]], clock: Clock) -> None:
    """Replace each scraped course's Moodle teacher list, keeping rule-list and warning state.

    Only Moodle-sourced rows are replaced; outline contacts stay. Moodle hides emails
    from students, so a missing email never clears one already known.
    """
    now = iso(clock.now())
    with db.connect() as conn:
        for course, people in teachers.items():
            names = {t.name for t in people}
            existing = {
                r["name"]: r
                for r in conn.execute("SELECT * FROM course_teachers WHERE course = ?", (course,))
            }
            for name, row in existing.items():
                if name not in names and row["source"] == "moodle":
                    conn.execute(
                        "DELETE FROM course_teachers WHERE course = ? AND name = ?", (course, name)
                    )
            for teacher in people:
                email = teacher.email.lower() if teacher.email else None
                row = existing.get(teacher.name)
                if row is None:
                    conn.execute(
                        "INSERT INTO course_teachers (course, name, email, first_seen_at) "
                        "VALUES (?, ?, ?, ?)",
                        (course, teacher.name, email, now),
                    )
                elif email and row["email"] != email:
                    _set_email(conn, course, teacher.name, email)


def _set_email(conn, course: str, name: str, email: str) -> None:
    # A changed address has not been in a printed list yet.
    conn.execute(
        "UPDATE course_teachers SET email = ?, in_rule_list = 0, warned_at = NULL "
        "WHERE course = ? AND name = ?",
        (email, course, name),
    )


_TITLES = {"dr", "prof", "professor", "mr", "mrs", "ms", "mx"}


def name_key(name: str) -> str:
    """Compare names loosely: "Dr. Ada M. Lovelace" and "Ada Lovelace" match."""
    words = [w for w in re.findall(r"[^\W\d_]+", name.lower()) if w not in _TITLES]
    if len(words) > 2:
        words = [words[0], words[-1]]  # drop middle names and initials
    return " ".join(words)


def store_outline_contacts(
    db: Database, course: str, contacts: list[Teacher], clock: Clock
) -> list[Teacher]:
    """Merge contacts read from a course outline; return the new or changed ones.

    A contact matching a Moodle teacher (by email or loosely by name) fills in that
    row's email; otherwise it is added with source 'outline'. Outline rows are never
    removed by Moodle scrapes; re-importing an outline updates them.
    """
    now = iso(clock.now())
    changed: list[Teacher] = []
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM course_teachers WHERE course = ?", (course,)).fetchall()
        for contact in contacts:
            email = contact.email.lower() if contact.email else None
            match = next((r for r in rows if email and r["email"] == email), None) or next(
                (r for r in rows if name_key(r["name"]) == name_key(contact.name)), None
            )
            if match is None:
                conn.execute(
                    "INSERT INTO course_teachers "
                    "(course, name, email, first_seen_at, source, role) "
                    "VALUES (?, ?, ?, ?, 'outline', ?)",
                    (course, contact.name, email, now, contact.role),
                )
                changed.append(contact)
                rows = conn.execute(
                    "SELECT * FROM course_teachers WHERE course = ?", (course,)
                ).fetchall()
                continue
            if contact.role and not match["role"]:
                conn.execute(
                    "UPDATE course_teachers SET role = ? WHERE course = ? AND name = ?",
                    (contact.role, course, match["name"]),
                )
            if email and match["email"] != email:
                _set_email(conn, course, match["name"], email)
                changed.append(contact)
    return changed


def _teacher(row) -> Teacher:
    return Teacher(
        row["course"],
        row["name"],
        row["email"],
        bool(row["in_rule_list"]),
        role=row["role"],
        source=row["source"],
    )


def all_teachers(db: Database) -> list[Teacher]:
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM course_teachers ORDER BY course, name").fetchall()
    return [_teacher(r) for r in rows]


def pending_new_teachers(db: Database) -> list[Teacher]:
    """Teachers whose address is not in the last printed sender list."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM course_teachers t WHERE t.email IS NOT NULL AND NOT EXISTS ("
            "  SELECT 1 FROM course_teachers p WHERE p.email = t.email AND p.in_rule_list = 1"
            ") ORDER BY t.course, t.name"
        ).fetchall()
    return [_teacher(r) for r in rows]


def check_new_teachers(db: Database, clock: Clock, notify: NewTeacherNotifier | None) -> list[str]:
    """Notify once about pending teachers not yet warned about. Returns brief lines."""
    pending = pending_new_teachers(db)
    with db.connect() as conn:
        unwarned_rows = conn.execute(
            "SELECT course, name FROM course_teachers WHERE warned_at IS NULL"
        ).fetchall()
    unwarned_keys = {(r["course"], r["name"]) for r in unwarned_rows}
    unwarned = [t for t in pending if (t.course, t.name) in unwarned_keys]
    if unwarned and notify is not None:
        try:
            notify(unwarned)
        except Exception:
            log.exception("could not send the new-teacher notification")
        else:
            now = iso(clock.now())
            with db.connect() as conn:
                conn.executemany(
                    "UPDATE course_teachers SET warned_at = ? WHERE course = ? AND name = ?",
                    [(now, t.course, t.name) for t in unwarned],
                )
    return new_teacher_warnings(pending)


def new_teacher_warnings(pending: list[Teacher]) -> list[str]:
    return [
        f"New sender for {t.course}: {t.name} <{t.email}> is not in your Outlook rule. "
        "Run `python -m pingme senders` and update the rule."
        for t in pending
    ]


# -- allowlist ---------------------------------------------------------------


def allowlist_add(db: Database, pattern: str, label: str | None = None) -> str:
    value = normalize_pattern(pattern)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO sender_allowlist (pattern, label) VALUES (?, ?) "
            "ON CONFLICT (pattern) DO UPDATE SET label = excluded.label",
            (value, label),
        )
    return value


def allowlist_remove(db: Database, pattern: str) -> bool:
    value = normalize_pattern(pattern)
    with db.connect() as conn:
        cur = conn.execute("DELETE FROM sender_allowlist WHERE pattern = ?", (value,))
    return cur.rowcount > 0


def allowlist_entries(db: Database) -> list[tuple[str, str | None]]:
    with db.connect() as conn:
        rows = conn.execute("SELECT pattern, label FROM sender_allowlist ORDER BY pattern")
        return [(r["pattern"], r["label"]) for r in rows]


# -- sender list -------------------------------------------------------------


@dataclass
class SenderList:
    addresses: list[str] = field(default_factory=list)  # teachers + allowlisted addresses
    domains: list[str] = field(default_factory=list)  # allowlisted domains
    missing_email: list[Teacher] = field(default_factory=list)


def build_sender_list(db: Database) -> SenderList:
    teachers = all_teachers(db)
    addresses = {t.email for t in teachers if t.email}
    domains: set[str] = set()
    for pattern, _ in allowlist_entries(db):
        (addresses if "@" in pattern else domains).add(pattern)
    with_email = {(t.course, name_key(t.name)) for t in teachers if t.email}
    missing = [
        t for t in teachers if not t.email and (t.course, name_key(t.name)) not in with_email
    ]
    return SenderList(sorted(addresses), sorted(domains), missing)


def mark_printed(db: Database) -> None:
    """Every teacher address is now in the rule list; pending warnings clear."""
    with db.connect() as conn:
        conn.execute("UPDATE course_teachers SET in_rule_list = 1 WHERE email IS NOT NULL")


def format_sender_list(senders: SenderList) -> str:
    lines = ["Paste these into the Outlook rule (From: ... -> Redirect to your PingMe Gmail):", ""]
    if senders.addresses or senders.domains:
        lines.append("; ".join(senders.addresses + senders.domains))
    else:
        lines.append("(no senders yet: run an ingestion with a valid Moodle session first)")
    if senders.missing_email:
        lines += [
            "",
            "No address known for these teachers. `python -m pingme grades import` reads",
            "them from course outlines; otherwise add them by hand:",
        ]
        lines += [f"  - {t.name} ({t.course})" for t in senders.missing_email]
        lines += ["Then: python -m pingme allowlist add <address> --label '<course>'"]
    return "\n".join(lines)


# -- tagging -----------------------------------------------------------------


class SenderDirectory:
    """Maps an email sender to a course (teachers) or a label (allowlist)."""

    def __init__(self, teachers: list[Teacher], allowlist: list[tuple[str, str | None]]):
        self._courses: dict[str, list[str]] = {}
        for teacher in teachers:
            if teacher.email:
                courses = self._courses.setdefault(teacher.email.lower(), [])
                if teacher.course not in courses:
                    courses.append(teacher.course)
        self._addresses = {p: (label or p) for p, label in allowlist if "@" in p}
        self._domains = {p: (label or p) for p, label in allowlist if "@" not in p}

    @classmethod
    def load(cls, db: Database) -> SenderDirectory:
        return cls(all_teachers(db), allowlist_entries(db))

    def tag(self, sender: str | None) -> str | None:
        if not sender:
            return None
        address = sender.strip().lower()
        if address in self._courses:
            return " / ".join(sorted(self._courses[address]))
        if address in self._addresses:
            return self._addresses[address]
        domain = address.rsplit("@", 1)[-1]
        for pattern, label in sorted(self._domains.items(), key=lambda kv: -len(kv[0])):
            if domain == pattern or domain.endswith("." + pattern):
                return label
        return None
