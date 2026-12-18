"""Calendar feed address from Moodle's export page (desktop phase 5)."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from pingme.sources.calendar_export import export_calendar, parse_export_url
from pingme.sources.capture import (
    CaptureResult,
    Recorded,
    Scrubber,
    capture_calendar_export,
    page_kind,
)
from pingme.sources.errors import ParseError, SessionExpiredError
from tests.fakes import FakeMoodleBrowser

FIXTURES = Path(__file__).parent.parent / "fixtures" / "moodle"
BASE = "https://moodle.example.edu"
TOKEN = "0123456789abcdef0123456789abcdef01234567"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlparse(url).query)


# -- reading the address -----------------------------------------------------------


def test_reads_the_address_from_the_result_page():
    url = parse_export_url(fixture("calendar_export_url_standard.html"), BASE)
    assert url is not None
    assert url.startswith(f"{BASE}/calendar/export_execute.php?")
    q = query(url)
    assert q["userid"] == ["4242"]
    assert q["authtoken"] == [TOKEN]
    assert q["preset_what"] == ["all"]
    assert q["preset_time"] == ["recentupcoming"]
    assert "&amp;" not in url


def test_the_form_page_has_no_address():
    assert parse_export_url(fixture("calendar_export_form_standard.html"), BASE) is None


@pytest.mark.parametrize(
    "markup",
    [
        # In a link instead of a text box.
        f'<a href="{BASE}/calendar/export_execute.php?userid=7&amp;authtoken={TOKEN}">feed</a>',
        # As plain text, with the period Moodle preselected for a different choice.
        f"<p>{BASE}/calendar/export_execute.php?userid=7&amp;authtoken={TOKEN}"
        "&amp;preset_what=courses&amp;preset_time=weeknow</p>",
        # Plain http is upgraded.
        f'<input value="http://moodle.example.edu/calendar/export_execute.php?userid=7&authtoken={TOKEN}">',
    ],
)
def test_address_variants_are_normalised(markup):
    url = parse_export_url(markup, BASE)
    assert url is not None and url.startswith("https://")
    q = query(url)
    assert q["userid"] == ["7"] and q["authtoken"] == [TOKEN]
    assert q["preset_what"] == ["all"] and q["preset_time"] == ["recentupcoming"]


@pytest.mark.parametrize(
    "markup",
    [
        # Another site's address is never taken.
        f'<input value="https://evil.example/calendar/export_execute.php?userid=7&authtoken={TOKEN}">',
        # No token, or no user.
        f'<input value="{BASE}/calendar/export_execute.php?userid=7">',
        f'<input value="{BASE}/calendar/export_execute.php?authtoken={TOKEN}">',
        # A different page.
        f'<input value="{BASE}/calendar/view.php?userid=7&authtoken={TOKEN}">',
    ],
)
def test_untrustworthy_addresses_are_ignored(markup):
    assert parse_export_url(markup, BASE) is None


# -- submitting the form -------------------------------------------------------------


def export_browser(**kwargs) -> FakeMoodleBrowser:
    return FakeMoodleBrowser(
        {"/calendar/export.php": fixture("calendar_export_form_standard.html")},
        after_submit=fixture("calendar_export_url_standard.html"),
        **kwargs,
    )


def test_export_picks_all_events_recent_and_upcoming_then_reads_the_address():
    browser = export_browser()
    export = export_calendar(browser)
    assert browser.visited == [f"{BASE}/calendar/export.php"]
    assert browser.checked == [
        'input[type="radio"][value="all"]',
        'input[type="radio"][value="recentupcoming"]',
    ]
    assert browser.clicked == ['[name="generateurl"]']
    assert query(export.url)["authtoken"] == [TOKEN]
    assert "Get calendar URL" in export.form_html
    assert "calendarexporturl" in export.result_html


def test_unexpected_export_page_is_a_parse_error():
    browser = FakeMoodleBrowser({"/calendar/export.php": "<p>Calendar export is disabled</p>"})
    with pytest.raises(ParseError, match="unexpected layout"):
        export_calendar(browser)


def test_no_address_after_submitting_is_a_parse_error():
    browser = export_browser()
    browser.after_submit = "<p>Something went wrong</p>"
    with pytest.raises(ParseError, match="did not show a calendar address"):
        export_calendar(browser)


# -- capturing the page for fixtures -------------------------------------------------------


def test_capture_records_both_pages_and_scrubs_the_token_and_user_id():
    result = CaptureResult()
    capture_calendar_export(result, export_browser())
    assert [r.name for r in result.records] == [
        "calendar_export.html",
        "calendar_export_url.html",
    ]
    assert result.notes == ["calendar export: address found (token scrubbed)"]

    scrubber = Scrubber()
    scrubber.learn(result.records)
    scrubbed = scrubber.scrub(result.records[1].content)
    assert TOKEN not in scrubbed
    assert "authtoken=AUTHTOKEN" in scrubbed
    assert "userid=4242" not in scrubbed
    # The scrubbed page still parses, so it works as a fixture.
    assert query(parse_export_url(scrubbed, BASE))["authtoken"] == ["AUTHTOKEN"]
    assert "Ab12Cd34Ef" not in scrubber.scrub(result.records[0].content)


def test_capture_notes_a_failed_export_and_keeps_going():
    result = CaptureResult()
    capture_calendar_export(result, FakeMoodleBrowser({}))
    assert result.records == []
    assert result.notes == ["calendar export: the calendar export page has an unexpected layout"]


def test_capture_passes_on_an_expired_session():
    class Expired(FakeMoodleBrowser):
        def goto(self, url):
            raise SessionExpiredError()

    with pytest.raises(SessionExpiredError):
        capture_calendar_export(CaptureResult(), Expired({}))


def test_scrubber_handles_token_and_user_id_forms():
    scrubber = Scrubber()
    scrubber.learn([Recorded("page", "p.html", "")])
    text = scrubber.scrub(
        "export_execute.php?userid=4242&amp;authtoken=deadbeef42 "
        '<input name="userid" value="4242"> authtoken%3Ddeadbeef42'
    )
    assert "4242" not in text and "deadbeef42" not in text
    assert text.count("AUTHTOKEN") == 2


def test_export_page_kind():
    assert page_kind(f"{BASE}/calendar/export.php") == "calendar_export"


def test_scrubber_replaces_user_picture_context_ids():
    scrubber = Scrubber()
    scrubber.learn([Recorded("page", "p.html", "")])
    text = scrubber.scrub(
        f'<img src="{BASE}/pluginfile.php/1306115/user/icon/boost/f2?rev=3">'
        f'<img src="{BASE}/pluginfile.php/623165/user/icon/boost/f1">'
        f'<img src="{BASE}/pluginfile.php/1306115/user/icon/boost/f1">'
        f'<a href="{BASE}/pluginfile.php/55/mod_resource/content/1/outline.pdf">'
    )
    assert "1306115" not in text and "623165" not in text
    first, second, again = (
        part.split("/user/icon")[0].rsplit("/", 1)[1] for part in text.split("<img")[1:]
    )
    assert first == again != second  # the same person keeps the same stand-in
    assert "pluginfile.php/55/mod_resource" in text  # course files are left alone


# -- the real UPEI pages -----------------------------------------------------------------

UPEI = "https://moodle31.upei.ca"


def test_upei_result_page_gives_the_feed_address():
    url = parse_export_url(fixture("calendar_export_url_upei.html"), UPEI)
    assert url == (
        f"{UPEI}/calendar/export_execute.php?userid=900001&authtoken=AUTHTOKEN"
        "&preset_what=all&preset_time=recentupcoming"
    )


def test_upei_form_page_has_no_address_and_another_host_is_refused():
    assert parse_export_url(fixture("calendar_export_form_upei.html"), UPEI) is None
    assert parse_export_url(fixture("calendar_export_url_upei.html"), BASE) is None


def test_export_works_against_the_upei_form():
    browser = FakeMoodleBrowser(
        {"/calendar/export.php": fixture("calendar_export_form_upei.html")},
        after_submit=fixture("calendar_export_url_upei.html"),
        base_url=UPEI,
    )
    export = export_calendar(browser)
    assert browser.clicked == ['[name="generateurl"]']
    assert query(export.url)["preset_time"] == ["recentupcoming"]


def test_upei_form_offers_the_choices_pingme_picks():
    from bs4 import BeautifulSoup

    from pingme.sources.calendar_export import GENERATE_BUTTON, PERIOD_RADIO, WHAT_RADIO

    soup = BeautifulSoup(fixture("calendar_export_form_upei.html"), "html.parser")
    for selector in (WHAT_RADIO, PERIOD_RADIO, GENERATE_BUTTON):
        assert len(soup.select(selector)) == 1, selector
