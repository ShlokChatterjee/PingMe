"""Browser choice: installed Edge, then Chrome, then bundled Chromium (desktop phase 2)."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from pingme.config import ConfigError, load_settings
from pingme.sources import browser as browser_mod
from pingme.sources.browser import (
    BrowserUnavailableError,
    MoodleBrowser,
    browser_candidates,
    launch_browser,
)
from pingme.sources.errors import SourceError


class FakeLauncher:
    """Stands in for Playwright's `pw.chromium`: only `installed` channels start."""

    def __init__(self, installed: set[str]):
        self.installed = installed
        self.calls: list[dict[str, Any]] = []

    def launch(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        channel = kwargs.get("channel", "chromium")
        if channel not in self.installed:
            raise RuntimeError(
                f"Chromium distribution '{channel}' is not found at C:\\Program Files\\x\n"
                "Run `playwright install`"
            )
        return f"browser:{channel}"


def channels(launcher: FakeLauncher) -> list[str]:
    return [call.get("channel", "chromium") for call in launcher.calls]


def test_auto_prefers_edge(caplog):
    launcher = FakeLauncher({"msedge", "chrome", "chromium"})
    with caplog.at_level(logging.INFO, logger="pingme.sources.browser"):
        browser, channel = launch_browser(launcher)
    assert (browser, channel) == ("browser:msedge", "msedge")
    assert launcher.calls == [{"headless": True, "channel": "msedge"}]
    assert "Using Microsoft Edge for Moodle" in caplog.text


def test_auto_falls_back_to_chrome(caplog):
    launcher = FakeLauncher({"chrome", "chromium"})
    with caplog.at_level(logging.INFO, logger="pingme.sources.browser"):
        _, channel = launch_browser(launcher)
    assert channel == "chrome"
    assert channels(launcher) == ["msedge", "chrome"]
    assert "Microsoft Edge is not available" in caplog.text
    assert "Using Google Chrome for Moodle" in caplog.text


def test_auto_uses_bundled_chromium_last():
    launcher = FakeLauncher({"chromium"})
    _, channel = launch_browser(launcher, headless=False)
    assert channel == "chromium"
    assert channels(launcher) == ["msedge", "chrome", "chromium"]
    # Bundled Chromium is launched without a channel; headless is passed through.
    assert launcher.calls[-1] == {"headless": False}


def test_no_browser_at_all_gives_a_clear_error():
    launcher = FakeLauncher(set())
    with pytest.raises(BrowserUnavailableError) as err:
        launch_browser(launcher)
    message = str(err.value)
    assert message.startswith("moodle: no browser could be started")
    for label in ("Microsoft Edge", "Google Chrome", "Playwright's bundled Chromium"):
        assert label in message
    assert "playwright install chromium" in message
    assert isinstance(err.value, SourceError)


@pytest.mark.parametrize("choice", ["msedge", "chrome", "chromium"])
def test_explicit_setting_uses_only_that_browser(choice):
    launcher = FakeLauncher({"msedge", "chrome", "chromium"})
    _, channel = launch_browser(launcher, choice)
    assert channel == choice
    assert channels(launcher) == [choice]


def test_explicit_setting_does_not_fall_back():
    launcher = FakeLauncher({"msedge", "chromium"})
    with pytest.raises(BrowserUnavailableError) as err:
        launch_browser(launcher, "chrome")
    assert channels(launcher) == ["chrome"]
    assert "moodle.browser is set to chrome" in str(err.value)
    assert "set moodle.browser to auto" in str(err.value)


def test_explicit_chromium_missing_says_how_to_install():
    with pytest.raises(BrowserUnavailableError, match="playwright install chromium"):
        launch_browser(FakeLauncher(set()), "chromium")


def test_candidates_reject_unknown_names():
    assert browser_candidates() == ("msedge", "chrome", "chromium")
    with pytest.raises(ValueError):
        browser_candidates("firefox")


# --- the setting ----------------------------------------------------------------


def test_browser_setting_defaults_to_auto_and_reads_config(tmp_path):
    config = tmp_path / "config.yaml"
    assert load_settings(None, config, required=(), environ={}).browser == "auto"
    config.write_text("moodle:\n  browser: chrome\n", encoding="utf-8")
    assert load_settings(None, config, required=(), environ={}).browser == "chrome"
    config.write_text("moodle:\n  browser: firefox\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="moodle.browser"):
        load_settings(None, config, required=(), environ={})


# --- both entry points use the same launcher -----------------------------------------


class FakePlaywright:
    def __init__(self, launcher: FakeLauncher):
        self.chromium = launcher
        self.stopped = False

    def start(self) -> FakePlaywright:
        return self

    def stop(self) -> None:
        self.stopped = True

    def __enter__(self) -> FakePlaywright:
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()


def _patch_playwright(monkeypatch, launcher: FakeLauncher) -> FakePlaywright:
    fake = FakePlaywright(launcher)
    import playwright.sync_api

    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: fake)
    return fake


def test_headless_ingestion_browser_uses_the_setting(tmp_path, monkeypatch):
    state = tmp_path / "moodle.json"
    state.write_text("{}", encoding="utf-8")
    launcher = FakeLauncher(set())
    fake = _patch_playwright(monkeypatch, launcher)
    with pytest.raises(BrowserUnavailableError):
        MoodleBrowser("https://moodle.example.edu", state, browser="chrome").__enter__()
    assert launcher.calls == [{"headless": True, "channel": "chrome"}]
    assert fake.stopped  # Playwright is shut down when no browser starts


def test_interactive_login_is_visible_and_falls_back(tmp_path, monkeypatch):
    launcher = FakeLauncher(set())
    _patch_playwright(monkeypatch, launcher)
    with pytest.raises(BrowserUnavailableError):
        browser_mod.interactive_login("https://moodle.example.edu", tmp_path / "s.json")
    assert channels(launcher) == ["msedge", "chrome", "chromium"]
    assert all(call["headless"] is False for call in launcher.calls)
