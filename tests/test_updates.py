import httpx
import pytest

from pingme import updates
from pingme.updates import RELEASES_PAGE, Update, UpdateChecker, newer_release, parse_version

RELEASE_URL = "https://github.com/ShlokChatterjee/PingMe/releases/tag/v0.3.0"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("v0.2.0", (0, 2, 0)),
        ("1.10.3", (1, 10, 3)),
        ("v1.2", None),
        ("v1.2.3-beta", None),
        ("", None),
    ],
)
def test_parse_version(text, expected):
    assert parse_version(text) == expected


def test_only_a_newer_release_is_an_update():
    release = {"tag_name": "v0.3.0", "html_url": RELEASE_URL}
    assert newer_release(release, "0.2.9") == Update("0.3.0", RELEASE_URL)
    assert newer_release(release, "0.3.0") is None
    assert newer_release(release, "0.10.0") is None  # numeric, not text, comparison
    assert newer_release({"tag_name": "nightly"}, "0.1.0") is None


def test_the_link_only_ever_points_at_pingme_releases():
    release = {"tag_name": "v9.0.0", "html_url": "https://evil.example/download"}
    assert newer_release(release, "0.1.0").url == RELEASES_PAGE


def test_checker_keeps_working_when_github_fails():
    calls = iter([{"tag_name": "v9.0.0", "html_url": RELEASE_URL}, OSError("offline")])

    def fetch():
        result = next(calls)
        if isinstance(result, Exception):
            raise result
        return result

    checker = UpdateChecker("0.1.0", fetch=fetch)
    assert checker.check() == Update("9.0.0", RELEASE_URL)
    assert checker.check() == Update("9.0.0", RELEASE_URL)  # a failed check forgets nothing


def test_no_release_yet_is_not_an_error(caplog):
    request = httpx.Request("GET", updates.LATEST_API)
    response = httpx.Response(404, request=request)

    def fetch():
        raise httpx.HTTPStatusError("not found", request=request, response=response)

    caplog.set_level("INFO", logger="pingme.updates")
    assert UpdateChecker("0.1.0", fetch=fetch).check() is None
    assert "no PingMe release is published yet" in caplog.text


def test_tests_never_reach_github():
    # conftest replaces fetch_latest; the default checker must use it.
    assert UpdateChecker("0.1.0").check() is None
