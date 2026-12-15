from __future__ import annotations

import smtplib
from email import message_from_bytes

import pytest

from pingme.delivery.email_sender import (
    EmailSender,
    deliver_brief,
    new_teacher_email,
    render_brief,
    session_expired_email,
)
from pingme.storage.database import Database
from pingme.storage.models import Briefing, BriefingItem, SourceStatus, Teacher

TZ = "America/Halifax"


class FakeSMTP:
    def __init__(self, outbox, failures):
        self.outbox = outbox
        self.failures = failures

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def login(self, user, password):
        self.password = password

    def send_message(self, message):
        if self.failures:
            self.failures.pop()
            raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
        self.outbox.append(message)


@pytest.fixture
def outbox():
    return []


def sender_with(settings, outbox, failures=0):
    pending = [1] * failures
    sleeps = []
    sender = EmailSender(settings, lambda: FakeSMTP(outbox, pending), sleep=sleeps.append)
    return sender, sleeps


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "t.db")
    database.initialise()
    return database


def sample_brief(**kw):
    return Briefing(
        type="daily",
        generated_at="2026-12-16T11:00:00+00:00",
        changes_since="2026-12-15T11:00:00+00:00",
        urgent=[BriefingItem("A3: Linked Lists", "CS 2910", due_display="Wed Dec 16, 11:59 PM")],
        upcoming=[
            BriefingItem(
                "A3: Linked Lists", "CS 2910", due_display="Wed Dec 16, 11:59 PM", weight=0.05
            )
        ],
        changes=[BriefingItem("A3: Linked Lists", "CS 2910", detail="moved from Fri to Wed")],
        crunch_warnings=["Crunch Wed Dec 16 to Fri Dec 18: 3 items due (A3, PS7, Quiz 4)"],
        stale_sources=[
            "Moodle stale since 2:00 AM (session expired: run `python -m pingme relogin`)"
        ],
        email_highlights=[
            BriefingItem(
                "<script>alert(1)</script> Exam room",
                "MATH 2920",
                sender="jsmith@upei.ca",
                detail="Room changed",
                kind="email",
            )
        ],
        summary="A3 moved to tonight.",
        window_label="Today and tomorrow",
        **kw,
    )


def test_rendered_daily_contains_every_section(settings):
    subject, html, text = render_brief(sample_brief(), TZ)
    for needle in (
        "A3: Linked Lists",
        "moved from Fri to Wed",
        "Crunch Wed Dec 16",
        "Moodle stale since 2:00 AM",
        "Due within 24 hours",
        "(5%)",
    ):
        assert needle in html
    assert "moved from Fri to Wed" in text
    assert subject.startswith("PingMe Daily brief, Wed Dec 16: 1 due, 1 change")


def test_email_subject_with_script_is_escaped(settings):
    _, html, _ = render_brief(sample_brief(), TZ)
    assert "<script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_message_has_html_and_text_parts(settings, outbox):
    sender, _ = sender_with(settings, outbox)
    subject, html, text = render_brief(sample_brief(), TZ)
    sender.send(subject, html, text)
    message = message_from_bytes(outbox[0].as_bytes())
    types = [p.get_content_type() for p in message.walk()]
    assert "text/plain" in types and "text/html" in types
    assert message["To"] == "student@example.com"
    assert "pingme.bot@gmail.com" in message["From"]


def test_two_failures_then_success_marks_delivered_once(settings, db, outbox, clock):
    sender, sleeps = sender_with(settings, outbox, failures=2)
    briefing_id, delivered = deliver_brief(db, sender, sample_brief(), clock, TZ)
    assert delivered is True
    assert len(outbox) == 1
    assert len(sleeps) == 2
    assert db.get_briefing(briefing_id)["delivered_at"] == "2026-12-14T16:00:00+00:00"


def test_three_failures_leave_undelivered_and_log_without_password(
    settings, db, outbox, clock, caplog
):
    sender, _ = sender_with(settings, outbox, failures=3)
    with caplog.at_level("ERROR"):
        briefing_id, delivered = deliver_brief(db, sender, sample_brief(), clock, TZ)
    assert delivered is False
    assert db.get_briefing(briefing_id)["delivered_at"] is None
    assert db.last_delivered_briefing("daily") is None
    assert "attempt 3 of 3" in caplog.text
    assert settings.gmail_app_password not in caplog.text


def test_expiry_notification_includes_relogin_command(settings):
    status = SourceStatus("moodle", "expired", expired_at="2026-12-15T06:00:00+00:00")
    subject, html, text = session_expired_email(status, settings)
    assert "python -m pingme relogin" in html and "python -m pingme relogin" in text
    assert "Tue Dec 15, 2:00 AM" in text


def test_new_teacher_notification_lists_addresses():
    _, html, text = new_teacher_email([Teacher("CS 2910", "Ada Lovelace", "alovelace@upei.ca")])
    assert "alovelace@upei.ca" in html and "alovelace@upei.ca" in text
