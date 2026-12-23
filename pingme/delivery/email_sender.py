"""Send briefs and notifications through the PingMe Gmail over SMTP (R8, R16, R17)."""

from __future__ import annotations

import logging
import smtplib
import time
from collections.abc import Callable
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from pingme.clock import Clock, format_local, iso
from pingme.config import Settings
from pingme.intelligence.brief_builder import render_text
from pingme.storage.database import Database
from pingme.storage.models import Briefing, SourceStatus, Teacher

log = logging.getLogger(__name__)

TEMPLATES = Path(__file__).with_name("templates")
SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 465
RELOGIN_COMMAND = "python -m pingme relogin"

_env = Environment(
    loader=FileSystemLoader(TEMPLATES),
    autoescape=select_autoescape(["html"]),
    trim_blocks=True,
    lstrip_blocks=True,
)


def render(template: str, **context: Any) -> str:
    return _env.get_template(template).render(**context)


def brief_subject(brief: Briefing, tz: str) -> str:
    day = format_local(brief.generated_at, tz, "%a %b %d")
    label = "Daily brief" if brief.type == "daily" else "Weekly brief"
    parts = [f"{len(brief.upcoming)} due"]
    if brief.changes:
        parts.append(f"{len(brief.changes)} change{'s' if len(brief.changes) != 1 else ''}")
    if brief.crunch_warnings:
        parts.append("crunch ahead")
    if brief.stale_sources:
        parts.append("stale data")
    return f"PingMe {label}, {day}: " + ", ".join(parts)


def render_brief(brief: Briefing, tz: str) -> tuple[str, str, str]:
    """(subject, html, text) for a brief."""
    subject = brief_subject(brief, tz)
    html = render(f"{brief.type}.html", brief=brief, subject=subject)
    return subject, html, render_text(brief)


class EmailSender:
    def __init__(
        self,
        settings: Settings,
        smtp_factory: Callable[[], Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.settings = settings
        self._smtp_factory = smtp_factory or (
            lambda: smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=60)
        )
        self._sleep = sleep

    def build_message(self, subject: str, html: str, text: str) -> EmailMessage:
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = f"PingMe <{self.settings.gmail_address}>"
        message["To"] = self.settings.briefing_recipient
        message["Date"] = formatdate(localtime=False)
        message["Message-ID"] = make_msgid(domain="pingme.local")
        message.set_content(text)
        message.add_alternative(html, subtype="html")
        return message

    def send(self, subject: str, html: str, text: str) -> None:
        message = self.build_message(subject, html, text)
        with self._smtp_factory() as smtp:
            smtp.login(self.settings.gmail_address, self.settings.gmail_app_password)
            smtp.send_message(message)

    def send_with_retry(self, subject: str, html: str, text: str) -> bool:
        attempts = max(1, self.settings.brief_retry_attempts)
        for attempt in range(1, attempts + 1):
            try:
                self.send(subject, html, text)
                return True
            except (smtplib.SMTPException, OSError) as exc:
                # The exception carries the server's reply, never the password; log
                # output is also passed through the secret-masking formatter.
                log.error(
                    "sending '%s' failed (attempt %d of %d): %s: %s",
                    subject,
                    attempt,
                    attempts,
                    type(exc).__name__,
                    exc,
                )
                if attempt < attempts:
                    self._sleep(self.settings.brief_retry_delay_seconds)
        return False


def email_configured(settings: Settings) -> bool:
    """True when briefs can be emailed: a PingMe Gmail, its app password, a recipient."""
    return bool(
        settings.gmail_address and settings.gmail_app_password and settings.briefing_recipient
    )


def save_brief(db: Database, brief: Briefing, tz: str) -> int:
    """Store a brief (not yet delivered); returns its id."""
    _, html, _ = render_brief(brief, tz)
    return db.save_briefing(
        brief.type, brief.to_dict(), html, brief.changes_since, brief.generated_at
    )


def deliver_brief(
    db: Database, sender: EmailSender, brief: Briefing, clock: Clock, tz: str
) -> tuple[int, bool]:
    """Save the brief, send it, and mark it delivered only on success."""
    subject, html, text = render_brief(brief, tz)
    briefing_id = db.save_briefing(
        brief.type, brief.to_dict(), html, brief.changes_since, brief.generated_at
    )
    delivered = sender.send_with_retry(subject, html, text)
    if delivered:
        db.mark_briefing_delivered(briefing_id, iso(clock.now()))
    return briefing_id, delivered


def session_expired_email(status: SourceStatus, settings: Settings) -> tuple[str, str, str]:
    expired = format_local(status.expired_at, settings.timezone) if status.expired_at else None
    copy_hint = (
        "Running PingMe on a headless machine? Run "
        f"`{RELOGIN_COMMAND} --output moodle.json` on your laptop and copy the file to "
        f"{settings.browser_state_path} on the PingMe host."
    )
    html = render(
        "session_expired.html",
        brief=None,
        subject="PingMe: log in to Moodle again",
        expired_at=expired,
        command=RELOGIN_COMMAND,
        copy_hint=copy_hint,
    )
    text = (
        f"Your saved Moodle session expired{' at ' + expired if expired else ''}.\n"
        "PingMe stopped reading Moodle; briefs continue with the calendar feed and email.\n\n"
        f"Run on a computer with a screen:\n\n    {RELOGIN_COMMAND}\n\n"
        "Log in and approve the MFA prompt; the window closes by itself.\n\n" + copy_hint + "\n"
    )
    return "PingMe: log in to Moodle again", html, text


def new_teacher_email(teachers: list[Teacher]) -> tuple[str, str, str]:
    subject = "PingMe: add new senders to your Outlook rule"
    html = render("new_teacher.html", brief=None, subject=subject, teachers=teachers)
    lines = [f"  - {t.name} <{t.email}> ({t.course})" for t in teachers]
    text = (
        "These people are not in your Outlook redirect rule yet:\n"
        + "\n".join(lines)
        + "\n\nRun `python -m pingme senders` and paste the list into the rule.\n"
    )
    return subject, html, text
