from __future__ import annotations

import pytest

from pingme.sender_list import (
    SenderDirectory,
    allowlist_add,
    allowlist_entries,
    allowlist_remove,
    build_sender_list,
    check_new_teachers,
    format_sender_list,
    mark_printed,
    pending_new_teachers,
    store_teachers,
)
from pingme.storage.database import Database
from pingme.storage.models import Teacher


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "t.db")
    database.initialise()
    return database


SMITH = Teacher("MATH 2920", "Jane Smith", "JSmith@upei.ca")
TURING = Teacher("CS 2910", "Alan Turing", "aturing@upei.ca")


def test_ae5_teacher_email_tags_course(db, clock):
    store_teachers(db, {"MATH 2920": [SMITH], "CS 2910": [TURING]}, clock)
    directory = SenderDirectory.load(db)
    assert directory.tag("jsmith@upei.ca") == "MATH 2920"
    assert directory.tag("JSMITH@UPEI.CA") == "MATH 2920"
    assert directory.tag("stranger@upei.ca") is None


def test_ae6_new_ta_warns_once_and_clears_after_senders(db, clock):
    store_teachers(db, {"CS 2910": [TURING]}, clock)
    mark_printed(db)
    notices = []
    assert check_new_teachers(db, clock, notices.append) == []

    ta = Teacher("CS 2910", "Ada Lovelace", "alovelace@upei.ca")
    store_teachers(db, {"CS 2910": [TURING, ta]}, clock)
    warnings = check_new_teachers(db, clock, notices.append)
    assert len(notices) == 1 and [t.email for t in notices[0]] == ["alovelace@upei.ca"]
    assert len(warnings) == 1 and "alovelace@upei.ca" in warnings[0]

    # Still pending on the next scrape: brief line stays, no second notification.
    assert len(check_new_teachers(db, clock, notices.append)) == 1
    assert len(notices) == 1

    mark_printed(db)
    assert pending_new_teachers(db) == []
    assert check_new_teachers(db, clock, notices.append) == []


def test_teacher_in_two_courses_listed_once(db, clock):
    store_teachers(
        db,
        {"CS 2910": [TURING], "CS 3620": [Teacher("CS 3620", "Alan Turing", "aturing@upei.ca")]},
        clock,
    )
    senders = build_sender_list(db)
    assert senders.addresses == ["aturing@upei.ca"]
    assert SenderDirectory.load(db).tag("aturing@upei.ca") == "CS 2910 / CS 3620"


def test_domain_allowlist_matches_any_sender(db):
    allowlist_add(db, "@coop.upei.ca", label="co-op office")
    allowlist_add(db, "registrar@upei.ca", label="registrar")
    directory = SenderDirectory.load(db)
    assert directory.tag("jobs@coop.upei.ca") == "co-op office"
    assert directory.tag("x@mail.coop.upei.ca") == "co-op office"
    assert directory.tag("registrar@upei.ca") == "registrar"
    assert directory.tag("someone@upei.ca") is None


def test_teacher_without_email_listed_for_manual_entry(db, clock):
    store_teachers(db, {"CS 2910": [TURING, Teacher("CS 2910", "Grace Hopper", None)]}, clock)
    senders = build_sender_list(db)
    assert [t.name for t in senders.missing_email] == ["Grace Hopper"]
    text = format_sender_list(senders)
    assert "aturing@upei.ca" in text and "Grace Hopper (CS 2910)" in text


def test_allowlist_crud_and_validation(db):
    assert allowlist_add(db, "  Clubs@UPEI.ca ") == "clubs@upei.ca"
    assert allowlist_entries(db) == [("clubs@upei.ca", None)]
    assert allowlist_remove(db, "clubs@upei.ca") is True
    assert allowlist_remove(db, "clubs@upei.ca") is False
    with pytest.raises(ValueError):
        allowlist_add(db, "not an address")


def test_sender_list_includes_allowlist(db, clock):
    store_teachers(db, {"MATH 2920": [SMITH]}, clock)
    allowlist_add(db, "registrar@upei.ca")
    allowlist_add(db, "coop.upei.ca")
    senders = build_sender_list(db)
    assert senders.addresses == ["jsmith@upei.ca", "registrar@upei.ca"]
    assert senders.domains == ["coop.upei.ca"]


def test_removed_teacher_dropped_and_changed_email_pending(db, clock):
    store_teachers(db, {"CS 2910": [TURING, Teacher("CS 2910", "Old TA", "old@upei.ca")]}, clock)
    mark_printed(db)
    store_teachers(db, {"CS 2910": [Teacher("CS 2910", "Alan Turing", "alan.t@upei.ca")]}, clock)
    assert [t.email for t in pending_new_teachers(db)] == ["alan.t@upei.ca"]
    assert build_sender_list(db).addresses == ["alan.t@upei.ca"]


def test_notification_failure_retries(db, clock):
    store_teachers(db, {"CS 2910": [TURING]}, clock)

    def broken(_):
        raise RuntimeError("smtp down")

    check_new_teachers(db, clock, broken)
    notices = []
    check_new_teachers(db, clock, notices.append)
    assert len(notices) == 1
