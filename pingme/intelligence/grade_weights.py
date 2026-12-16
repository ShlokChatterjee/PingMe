"""Grade weights: extract from an outline, propose per-assignment weights, store on confirmation.

Only rows with `confirmed_at` affect ranking (R22, AE7). The LLM names components
and maps assignments to them; per-assignment shares are computed here, so
"Assignments (4) - 20%" always gives 5% each.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from pingme.clock import Clock, iso, to_local
from pingme.intelligence.llm import LLMClient, LLMError, load_prompt
from pingme.storage.database import Database
from pingme.storage.models import StoredItem, Teacher

log = logging.getLogger(__name__)

MIN_TOTAL, MAX_TOTAL = 0.95, 1.05

CONTACT_ROLES = ["instructor", "teaching_assistant", "lab_instructor", "coordinator", "other"]
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

SCHEMA = {
    "type": "object",
    "properties": {
        "components": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "weight_percent": {"type": "number"},
                    "type": {
                        "type": "string",
                        "enum": ["exam", "assignment", "quiz", "project", "participation", "other"],
                    },
                    "count": {"type": "integer"},
                },
                "required": ["name", "weight_percent", "type", "count"],
                "additionalProperties": False,
            },
        },
        "mapping": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "assignment_id": {"type": "integer"},
                    "component": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                },
                "required": ["assignment_id", "component"],
                "additionalProperties": False,
            },
        },
        "contacts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "email": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                    "role": {
                        "type": "string",
                        "enum": CONTACT_ROLES,
                    },
                },
                "required": ["name", "email", "role"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["components", "mapping", "contacts"],
    "additionalProperties": False,
}


class GradeImportError(Exception):
    pass


@dataclass
class Component:
    name: str
    weight: float  # 0.20 for 20%
    type: str | None = None
    count: int = 0


@dataclass
class Proposal:
    course: str
    components: list[Component] = field(default_factory=list)
    # scraped_items.id -> (component name, share of the final grade)
    assignments: dict[int, tuple[str, float]] = field(default_factory=dict)
    titles: dict[int, str] = field(default_factory=dict)
    # Instructors and TAs named in the outline (emails checked against its text).
    contacts: list[Teacher] = field(default_factory=list)
    # Addresses the model gave that do not appear in the outline; never saved.
    dropped_emails: list[str] = field(default_factory=list)

    @property
    def total(self) -> float:
        return sum(c.weight for c in self.components)

    @property
    def problem(self) -> str | None:
        if not self.components:
            return "no grade components were found"
        if not (MIN_TOTAL - 1e-9 <= self.total <= MAX_TOTAL + 1e-9):
            return f"components add up to {self.total * 100:.0f}%, not about 100%"
        return None

    def recompute_shares(self) -> None:
        """Split each component's weight across its assignments."""
        mapped: dict[str, list[int]] = {}
        for item_id, (component, _) in self.assignments.items():
            mapped.setdefault(component, []).append(item_id)
        by_name = {c.name: c for c in self.components}
        for component, ids in mapped.items():
            comp = by_name.get(component)
            if comp is None:
                continue
            parts = max(comp.count, len(ids))
            for item_id in ids:
                self.assignments[item_id] = (component, comp.weight / parts)


def current_semester(now: datetime, tz: str = "America/Halifax") -> str:
    local = to_local(now, tz)
    season = "winter" if local.month <= 4 else "summer" if local.month <= 8 else "fall"
    return f"{local.year}-{season}"


def _contacts(course: str, data: dict, outline_text: str, proposal: Proposal) -> None:
    """Keep each contact; keep its email only if it is written in the outline."""
    in_outline = {m.lower() for m in EMAIL_RE.findall(outline_text)}
    seen: set[str] = set()
    for entry in data.get("contacts") or []:
        name = re.sub(r"\s+", " ", str(entry.get("name") or "")).strip()
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        email = str(entry.get("email") or "").strip().lower() or None
        if email and email not in in_outline:
            proposal.dropped_emails.append(email)
            email = None
        role = entry.get("role") if entry.get("role") in CONTACT_ROLES else "other"
        proposal.contacts.append(Teacher(course, name, email, role=role, source="outline"))


def _build_proposal(
    course: str, data: dict, assignments: list[StoredItem], outline_text: str = ""
) -> Proposal:
    proposal = Proposal(course=course, titles={a.id: a.title for a in assignments})
    _contacts(course, data, outline_text, proposal)
    for comp in data["components"]:
        weight = float(comp["weight_percent"]) / 100.0
        if weight < 0 or weight > 1:
            raise ValueError("component weight out of range")
        proposal.components.append(
            Component(
                str(comp["name"]).strip(), weight, comp.get("type"), int(comp.get("count") or 0)
            )
        )
    names = {c.name for c in proposal.components}
    valid_ids = {a.id for a in assignments}
    for entry in data["mapping"]:
        item_id, component = int(entry["assignment_id"]), entry.get("component")
        if item_id not in valid_ids or not component:
            continue
        if component not in names:
            raise ValueError(f"mapping names unknown component '{component}'")
        proposal.assignments[item_id] = (component, 0.0)
    proposal.recompute_shares()
    return proposal


def propose_weights(
    llm: LLMClient, model: str, course: str, outline_text: str, assignments: list[StoredItem]
) -> Proposal:
    """Ask the LLM for the breakdown; one retry on malformed output, then fail."""
    listing = "\n".join(f"- id {a.id}: {a.title}" for a in assignments) or "(none posted yet)"
    prompt = (
        f"Course: {course}\n\nMoodle assignments:\n{listing}\n\n"
        f"Course outline:\n<outline>\n{outline_text}\n</outline>"
    )
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            data = llm.complete_json(
                model=model,
                system=load_prompt("grade_extract.md"),
                prompt=prompt,
                schema=SCHEMA,
                effort="medium",
            )
            return _build_proposal(course, data, assignments, outline_text)
        except (LLMError, ValueError, KeyError, TypeError) as exc:
            last_error = exc
            log.warning("grade extraction attempt %d for %s failed: %s", attempt + 1, course, exc)
    raise GradeImportError(f"could not extract grade weights for {course}: {last_error}")


def save_weights(
    db: Database, proposal: Proposal, semester: str, clock: Clock, confirmed: bool = True
) -> None:
    """Replace this course's rows for the semester. Refuses an invalid breakdown."""
    if proposal.problem:
        raise GradeImportError(f"{proposal.course}: {proposal.problem}; edit before saving")
    now = iso(clock.now()) if confirmed else None
    with db.connect() as conn:
        conn.execute(
            "DELETE FROM grade_weights WHERE course = ? AND semester = ?",
            (proposal.course, semester),
        )
        ids: dict[str, int] = {}
        for comp in proposal.components:
            cur = conn.execute(
                "INSERT INTO grade_weights (course, component, weight, type, semester, "
                "confirmed_at) VALUES (?, ?, ?, ?, ?, ?)",
                (proposal.course, comp.name, comp.weight, comp.type, semester, now),
            )
            ids[comp.name] = int(cur.lastrowid)
        conn.executemany(
            "INSERT INTO assignment_weights (item_id, grade_weight_id, weight, confirmed_at) "
            "VALUES (?, ?, ?, ?)",
            [
                (item_id, ids[component], share, now)
                for item_id, (component, share) in proposal.assignments.items()
            ],
        )


def stored_weights(db: Database) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT course, component, weight, type, semester, confirmed_at FROM grade_weights "
            "ORDER BY semester DESC, course, weight DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def format_proposal(proposal: Proposal) -> str:
    lines = [f"{proposal.course}: proposed grade breakdown"]
    for comp in proposal.components:
        count = f" ({comp.count})" if comp.count else ""
        lines.append(f"  {comp.name}{count}: {comp.weight * 100:.1f}%")
    lines.append(f"  Total: {proposal.total * 100:.1f}%")
    if proposal.assignments:
        lines.append("  Assignment mapping:")
        for item_id, (component, share) in sorted(
            proposal.assignments.items(), key=lambda kv: proposal.titles.get(kv[0], "")
        ):
            title = proposal.titles.get(item_id, f"item {item_id}")
            lines.append(f"    {title} -> {component} ({share * 100:.1f}%)")
    unmapped = [t for i, t in proposal.titles.items() if i not in proposal.assignments]
    if unmapped:
        lines.append("  Not mapped (ranked by urgency only): " + ", ".join(sorted(unmapped)))
    if proposal.problem:
        lines.append(f"  Problem: {proposal.problem}")
    lines.extend(format_contacts(proposal))
    return "\n".join(lines)


def format_contacts(proposal: Proposal) -> list[str]:
    lines = []
    if proposal.contacts:
        lines.append("  Contacts from the outline:")
        for c in proposal.contacts:
            role = (c.role or "other").replace("_", " ")
            lines.append(f"    {c.name} <{c.email or 'no email in outline'}> ({role})")
    if proposal.dropped_emails:
        lines.append(
            "  Ignored (not written in the outline): " + ", ".join(proposal.dropped_emails)
        )
    return lines


# -- interactive confirmation ------------------------------------------------

Ask = Callable[[str], str]


def choose_file(candidates: list[str], ask: Ask, say: Callable[[str], None]) -> int | None:
    """Pick one of several candidate outline names; None means skip."""
    if len(candidates) == 1:
        return 0
    say("Several possible outlines found:")
    for i, name in enumerate(candidates, 1):
        say(f"  {i}. {name}")
    while True:
        answer = ask(f"Which one? [1-{len(candidates)}, s to skip] ").strip().lower()
        if answer in {"s", "skip", ""}:
            return None
        if answer.isdigit() and 1 <= int(answer) <= len(candidates):
            return int(answer) - 1
        say("Please enter a number from the list or s.")


def edit_proposal(proposal: Proposal, ask: Ask, say: Callable[[str], None]) -> None:
    say("Enter each component's percentage (Enter keeps it, 0 removes it).")
    kept = []
    for comp in proposal.components:
        answer = ask(f"  {comp.name} [{comp.weight * 100:.1f}]: ").strip().rstrip("%")
        if answer:
            try:
                comp.weight = float(answer) / 100.0
            except ValueError:
                say("    not a number; kept as is")
        if comp.weight > 0:
            kept.append(comp)
    proposal.components = kept
    names = {c.name for c in kept}
    proposal.assignments = {i: v for i, v in proposal.assignments.items() if v[0] in names}
    proposal.recompute_shares()


def confirm_proposal(proposal: Proposal, ask: Ask, say: Callable[[str], None]) -> bool:
    """Show the proposal; loop until the user confirms a valid one or skips."""
    while True:
        say(format_proposal(proposal))
        answer = ask("[c]onfirm, [e]dit, or [s]kip? ").strip().lower()
        if answer.startswith("c"):
            if proposal.problem:
                say(f"Cannot save: {proposal.problem}. Edit the percentages first.")
                continue
            return True
        if answer.startswith("e"):
            edit_proposal(proposal, ask, say)
        elif answer.startswith("s"):
            return False
