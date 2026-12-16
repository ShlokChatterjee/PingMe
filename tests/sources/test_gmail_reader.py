from __future__ import annotations

import imaplib

import pytest

from pingme.sources.errors import AuthError, SourceError
from pingme.sources.gmail_reader import ImapMailSource, html_to_text, parse_message

OWN = "pingme.bot@gmail.com"
PASSWORD = "abcd efgh ijkl mnop"


def raw(fixtures_dir, name):
    return (fixtures_dir / "emails" / name).read_bytes()


class FakeImap:
    def __init__(self, messages: dict[int, bytes], reject_login=False, validity="777"):
        self.messages = messages
        self.reject_login = reject_login
        self.validity = validity
        self.readonly = None
        self.logged_out = False

    def login(self, user, password):
        if self.reject_login:
            raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials")
        return "OK", [b"logged in"]

    def select(self, mailbox, readonly=False):
        self.readonly = readonly
        return "OK", [str(len(self.messages)).encode()]

    def response(self, code):
        return code, [self.validity.encode()]

    def uid(self, command, *args):
        if command == "SEARCH":
            low = int(args[1].split()[1].split(":")[0])
            found = [u for u in sorted(self.messages) if u >= low]
            # Real IMAP returns the highest UID for "N:*" even when N is above it.
            if not found and self.messages:
                found = [max(self.messages)]
            return "OK", [" ".join(str(u) for u in found).encode()]
        if command == "FETCH":
            uid = int(args[0])
            return "OK", [(f"{uid} (UID {uid} BODY[] {{1}}".encode(), self.messages[uid]), b")"]
        raise AssertionError(command)

    def logout(self):
        self.logged_out = True


def test_redirected_message_keeps_professor_as_sender(fixtures_dir):
    item = parse_message(raw(fixtures_dir, "redirected_prof.eml"), own_address=OWN)
    assert item.sender == "jsmith@upei.ca"
    assert item.metadata["sender_name"] == "Dr. Jane Smith"
    assert item.title == "MATH 2920: Problem Set 7 deadline moved"
    assert item.metadata["received_at"] == "2026-12-15T13:12:00+00:00"
    assert "due Wednesday" in item.body
    assert item.item_id == "<prof-001@upei.ca>"
    assert item.item_type == "email" and item.source == "gmail"


def test_html_only_message_yields_readable_text(fixtures_dir):
    item = parse_message(raw(fixtures_dir, "html_only.eml"))
    assert "Three new co-op postings are live. Apply by Dec 20." in item.body
    assert "Software Dev & QA" in item.body
    assert "<" not in item.body and "track()" not in item.body and "color" not in item.body


def test_encoded_subject_and_sender_decode(fixtures_dir):
    item = parse_message(raw(fixtures_dir, "encoded_subject.eml"))
    assert item.title == "Résumé du cours — FREN 1100"
    assert item.metadata["sender_name"] == "François Lévesque"
    assert item.body == "Voici le résumé."  # plain part preferred


def test_message_from_pingme_is_skipped(fixtures_dir):
    assert parse_message(raw(fixtures_dir, "from_pingme.eml"), own_address=OWN) is None


def test_html_to_text_block_spacing():
    assert html_to_text("<p>One</p><p>Two</p>") == "One\n\nTwo"


def test_incremental_fetch_with_cursor(fixtures_dir):
    messages = {
        5: raw(fixtures_dir, "redirected_prof.eml"),
        6: raw(fixtures_dir, "html_only.eml"),
        7: raw(fixtures_dir, "from_pingme.eml"),
    }
    fake = FakeImap(messages)
    source = ImapMailSource(OWN, PASSWORD, connect=lambda: fake)
    first = source.fetch_since(None)
    assert [i.sender for i in first.items] == ["jsmith@upei.ca", "coop@upei.ca"]
    assert first.cursor == "777:7"
    assert fake.readonly is True and fake.logged_out

    second = source.fetch_since(first.cursor)
    assert second.items == []
    assert second.cursor == "777:7"

    messages[8] = raw(fixtures_dir, "encoded_subject.eml")
    third = source.fetch_since(second.cursor)
    assert [i.metadata["imap_uid"] for i in third.items] == [8]
    assert third.cursor == "777:8"


def test_uidvalidity_change_rereads(fixtures_dir):
    fake = FakeImap({1: raw(fixtures_dir, "redirected_prof.eml")}, validity="900")
    batch = ImapMailSource(OWN, PASSWORD, connect=lambda: fake).fetch_since("777:50")
    assert len(batch.items) == 1
    assert batch.cursor == "900:1"


def test_login_rejection_is_readable_and_secret_free():
    source = ImapMailSource(OWN, PASSWORD, connect=lambda: FakeImap({}, reject_login=True))
    with pytest.raises(AuthError) as err:
        source.fetch_since(None)
    assert "app password" in str(err.value)
    assert PASSWORD not in str(err.value)


def test_connection_failure():
    def refuse():
        raise OSError("network down")

    with pytest.raises(SourceError, match="could not reach Gmail"):
        ImapMailSource(OWN, PASSWORD, connect=refuse).fetch_since(None)
