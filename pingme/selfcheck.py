"""`pingme selfcheck`: can this copy of PingMe run? For installers, CI and support.

Checks that the files PingMe reads at run time are present (prompts, selectors,
templates, static files, icon), that the setup wizard renders for a fresh data
folder, that a real keychain backend is active, and that the browser driver, window,
tray and notification libraries load. It reads nothing from the student's data and
writes only to a temporary folder (secrets are read-only, from the keychain).
"""

from __future__ import annotations

import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str = ""

    def render(self) -> str:
        return f"{'ok  ' if self.ok else 'FAIL'} {self.name}" + (
            f": {self.detail}" if self.detail else ""
        )


def _resources() -> str:
    from pingme.delivery.email_sender import TEMPLATES
    from pingme.desktop.app import ICON_PATH
    from pingme.intelligence.llm import PROMPTS_DIR
    from pingme.sources.moodle_parser import SELECTORS_PATH
    from pingme.ui.server import HERE

    needed = [
        SELECTORS_PATH,
        PROMPTS_DIR / "daily_brief.md",
        PROMPTS_DIR / "weekly_brief.md",
        PROMPTS_DIR / "chat_system.md",
        PROMPTS_DIR / "grade_extract.md",
        TEMPLATES,
        HERE / "templates" / "base.html",
        HERE / "templates" / "setup" / "welcome.html",
        HERE / "static" / "style.css",
        HERE / "static" / "htmx.min.js",
        ICON_PATH,
    ]
    missing = [str(p) for p in needed if not p.exists()]
    if missing:
        raise FileNotFoundError("missing " + ", ".join(missing))
    return f"{len(needed)} files and folders"


def _wizard() -> str:
    from fastapi.testclient import TestClient

    from pingme.config import load_settings
    from pingme.service import PingMeService
    from pingme.ui.server import create_app

    with tempfile.TemporaryDirectory(
        prefix="pingme-selfcheck-", ignore_cleanup_errors=True
    ) as folder:
        data_dir = Path(folder) / "PingMe"

        def load():
            return load_settings(required=(), environ={}, data_dir=data_dir)

        service = PingMeService(load(), settings_loader=load)
        port, token = 8765, "selfcheck"
        app = create_app(service, token, port)
        client = TestClient(app, base_url=f"http://127.0.0.1:{port}")
        response = client.get(f"/?token={token}", follow_redirects=True)
        if response.status_code != 200 or "Welcome to PingMe" not in response.text:
            raise RuntimeError(f"got {response.status_code} at {response.url.path}")
        return f"{response.url.path} renders"


def _keychain() -> str:
    import keyring

    backend = type(keyring.get_keyring())
    name = f"{backend.__module__}.{backend.__name__}"
    if backend.__module__.startswith(("keyring.backends.fail", "keyring.backends.null")):
        raise RuntimeError(f"no usable keychain ({name})")
    return name


def _browser_driver() -> str:
    from playwright._impl._driver import compute_driver_executable

    driver = compute_driver_executable()
    node = Path(driver[0] if isinstance(driver, tuple) else driver)
    if not node.is_file():
        raise FileNotFoundError(f"missing {node}")
    return node.name


def _desktop_libraries() -> str:
    import desktop_notifier  # noqa: F401
    import pystray  # noqa: F401
    import webview  # noqa: F401

    loaded = ["pywebview", "pystray", "desktop-notifier"]
    if sys.platform == "win32":
        import desktop_notifier.backends.winrt  # noqa: F401
        import webview.platforms.winforms  # noqa: F401

        loaded.append("WinRT toasts and the Edge WebView2 window")
    return ", ".join(loaded)


CHECKS: list[tuple[str, Callable[[], str]]] = [
    ("resources", _resources),
    ("setup wizard", _wizard),
    ("keychain", _keychain),
    ("browser driver", _browser_driver),
    ("window, tray and notifications", _desktop_libraries),
]


def run_checks() -> list[Check]:
    results = []
    for name, check in CHECKS:
        try:
            results.append(Check(name, True, check()))
        except Exception as exc:
            results.append(Check(name, False, f"{type(exc).__name__}: {exc}"))
    return results
