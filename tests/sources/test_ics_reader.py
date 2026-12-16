from __future__ import annotations

import httpx
import pytest

from pingme.sources.errors import AuthError, SourceError
from pingme.sources.ics_reader import fetch_ics, parse_ics, read_ics
from pingme.storage.change_detector import apply_batch
from pingme.storage.database import Database

URL = "https://moodle.example.edu/calendar/export_execute.php?userid=7&authtoken=SECRETTOKEN123"


def client_returning(status=200, text=""):
    return httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(status, text=text))
    )


def test_fixture_parses(fixtures_dir):
    items = parse_ics((fixtures_dir / "moodle_calendar.ics").read_text())
    assert len(items) == 4
    by_key = {i.link_key: i for i in items}
    a3 = by_key["48211"]
    assert a3.title == "A3: Linked Lists"
    assert a3.course == "CS 2910"
    assert a3.item_type == "assignment"
    assert a3.due_date == "2026-12-19T03:59:00+00:00"
    assert a3.source == "moodle_ics"
    assert by_key["48230"].item_type == "calendar_event"
    assert by_key["48230"].body == "Room 210, Memorial Hall"


def test_all_day_event_is_local_midnight(fixtures_dir):
    items = parse_ics((fixtures_dir / "moodle_calendar.ics").read_text())
    reading = next(i for i in items if i.title == "Reading week")
    # Dec 21 00:00 in Halifax (AST, UTC-4) is 04:00 UTC.
    assert reading.due_date == "2026-12-21T04:00:00+00:00"
    assert reading.metadata["all_day"] is True


def test_revoked_token_says_regenerate_without_token():
    with pytest.raises(AuthError) as err:
        fetch_ics(URL, client_returning(403))
    assert "Regenerate the calendar URL" in str(err.value)
    assert "SECRETTOKEN123" not in str(err.value)


def test_malformed_body_raises():
    with pytest.raises(SourceError):
        read_ics(URL, "America/Halifax", client_returning(200, "<html>Login</html>"))
    with pytest.raises(SourceError):
        parse_ics("BEGIN:VCALENDAR\nBEGIN:VEVENT\nDTSTART:notadate\nEND")


def test_network_error_message_has_no_token():
    def boom(request):
        raise httpx.ConnectError(f"failed to connect to {request.url}")

    client = httpx.Client(transport=httpx.MockTransport(boom))
    with pytest.raises(SourceError) as err:
        fetch_ics(URL, client)
    assert "SECRETTOKEN123" not in str(err.value)
    assert err.value.__cause__ is None


def test_server_error():
    with pytest.raises(SourceError, match="HTTP 500"):
        fetch_ics(URL, client_returning(500))


def test_items_accepted_by_change_detector(fixtures_dir, tmp_path, clock):
    db = Database(tmp_path / "t.db")
    db.initialise()
    items = read_ics(
        URL,
        "America/Halifax",
        client_returning(200, (fixtures_dir / "moodle_calendar.ics").read_text()),
    )
    report = apply_batch(db, "moodle_ics", items, complete=True, clock=clock)
    assert report.count("new") == 4
