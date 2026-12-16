"""Redirected UPEI mail, read from the PingMe Gmail inbox over IMAP (R3, KTD-4).

`MailSource` keeps the transport swappable: a later OAuth reader replaces only
`ImapMailSource`.
"""

from __future__ import annotations

import contextlib
import email
import imaplib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from email.header import decode_header, make_header
from email.message import Message
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any, Protocol

from pingme.clock import iso, to_utc
from pingme.sources.errors import AuthError, SourceError
from pingme.storage.models import ScrapedItem

SOURCE = "gmail"
IMAP_HOST = "imap.gmail.com"
MAX_BODY_CHARS = 20_000


@dataclass
class MailBatch:
    items: list[ScrapedItem] = field(default_factory=list)
    cursor: str | None = None  # store only after the items are saved


class MailSource(Protocol):
    def fetch_since(self, cursor: str | None) -> MailBatch: ...


# -- message parsing ---------------------------------------------------------


class _TextExtractor(HTMLParser):
    _BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul"}
    _SKIP = {"script", "style", "head", "title"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    text = "".join(parser.parts)
    lines = [re.sub(r"[ \t\xa0]+", " ", line).strip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def decode_mime(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value))).strip()
    except (UnicodeDecodeError, LookupError, ValueError):
        return value.strip()


def _part_text(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def extract_body(message: Message) -> str:
    plain: list[str] = []
    html: list[str] = []
    for part in message.walk() if message.is_multipart() else [message]:
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain":
            plain.append(_part_text(part))
        elif ctype == "text/html":
            html.append(_part_text(part))
    if any(p.strip() for p in plain):
        text = "\n".join(plain).strip()
    elif html:
        text = html_to_text("\n".join(html))
    else:
        text = ""
    return text[:MAX_BODY_CHARS]


def parse_message(raw: bytes, own_address: str | None = None) -> ScrapedItem | None:
    """One raw RFC 822 message to an email item; None for mail PingMe sent itself."""
    message = email.message_from_bytes(raw)
    name, address = parseaddr(decode_mime(message.get("From")))
    address = address.strip().lower()
    if own_address and address == own_address.strip().lower():
        return None

    received_at = None
    if message.get("Date"):
        try:
            received_at = iso(to_utc(parsedate_to_datetime(message["Date"])))
        except (TypeError, ValueError):
            received_at = None

    message_id = (message.get("Message-ID") or "").strip()
    subject = decode_mime(message.get("Subject")) or "(no subject)"
    to = [addr for _, addr in getaddresses(message.get_all("To", []))]
    return ScrapedItem(
        source=SOURCE,
        item_type="email",
        item_id=message_id or f"no-id:{address}:{received_at}:{subject}",
        title=subject,
        body=extract_body(message),
        sender=address or None,
        metadata={
            "sender_name": name or None,
            "received_at": received_at,
            "message_id": message_id or None,
            "to": to,
        },
    )


# -- IMAP transport ----------------------------------------------------------


def _parse_cursor(cursor: str | None) -> tuple[str | None, int]:
    if not cursor:
        return None, 0
    validity, _, uid = cursor.partition(":")
    try:
        return validity or None, int(uid)
    except ValueError:
        return None, 0


class ImapMailSource:
    """Reads the INBOX read-only. The cursor is `UIDVALIDITY:last UID`."""

    def __init__(
        self,
        address: str,
        app_password: str,
        connect: Callable[[], Any] | None = None,
        mailbox: str = "INBOX",
        batch_limit: int = 200,
    ):
        self.address = address
        self._password = app_password
        self._connect = connect or (lambda: imaplib.IMAP4_SSL(IMAP_HOST, timeout=60))
        self.mailbox = mailbox
        self.batch_limit = batch_limit

    def fetch_since(self, cursor: str | None) -> MailBatch:
        try:
            conn = self._connect()
        except (OSError, imaplib.IMAP4.error) as exc:
            raise SourceError(SOURCE, f"could not reach Gmail ({type(exc).__name__})") from None
        try:
            try:
                conn.login(self.address, self._password)
            except imaplib.IMAP4.error:
                raise AuthError(
                    SOURCE,
                    "Gmail rejected the app password. Create a new app password for the "
                    "PingMe Gmail and update GMAIL_APP_PASSWORD in .env",
                ) from None
            return self._fetch(conn, cursor)
        except (OSError, imaplib.IMAP4.error) as exc:
            raise SourceError(SOURCE, f"reading Gmail failed ({type(exc).__name__})") from None
        finally:
            with contextlib.suppress(Exception):  # best effort
                conn.logout()

    def _fetch(self, conn: Any, cursor: str | None) -> MailBatch:
        status, data = conn.select(self.mailbox, readonly=True)
        if status != "OK":
            raise SourceError(SOURCE, f"could not open the {self.mailbox} mailbox")
        validity = _uidvalidity(conn)
        old_validity, last_uid = _parse_cursor(cursor)
        if old_validity and validity and old_validity != validity:
            last_uid = 0  # mailbox was rebuilt; Message-IDs keep re-reads idempotent

        status, data = conn.uid("SEARCH", None, f"UID {last_uid + 1}:*")
        if status != "OK":
            raise SourceError(SOURCE, "searching the inbox failed")
        uids = sorted(int(u) for u in (data[0] or b"").split() if int(u) > last_uid)
        uids = uids[: self.batch_limit]

        batch = MailBatch(cursor=cursor)
        newest = last_uid
        for uid in uids:
            status, parts = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
            if status != "OK":
                raise SourceError(SOURCE, f"fetching message {uid} failed")
            raw = next((p[1] for p in parts if isinstance(p, tuple) and len(p) > 1), None)
            if raw is not None:
                item = parse_message(raw, own_address=self.address)
                if item is not None:
                    item.metadata["imap_uid"] = uid
                    batch.items.append(item)
            newest = max(newest, uid)
        batch.cursor = f"{validity or ''}:{newest}"
        return batch


def _uidvalidity(conn: Any) -> str | None:
    try:
        typ, data = conn.response("UIDVALIDITY")
    except Exception:  # optional capability
        return None
    if data and data[0] is not None:
        value = data[0]
        return value.decode() if isinstance(value, bytes) else str(value)
    return None
