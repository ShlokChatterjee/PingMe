"""Start PingMe at login: a Run key value on Windows, a LaunchAgent on macOS.

On by default (setting `app.start_at_login`), and applied when the desktop app starts
and when the setting changes. It is managed only for the normal per-user data folder:
a dev-mode or --data-dir instance never registers itself, so a test run cannot take
over the student's login. PingMe starts hidden, in the tray.
"""

from __future__ import annotations

import logging
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any, Protocol

from pingme import paths

log = logging.getLogger(__name__)

APP_NAME = "PingMe"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AGENT_LABEL = "local.pingme.app"


def launch_command() -> list[str]:
    """How to start PingMe hidden in the tray, from any working folder."""
    if getattr(sys, "frozen", False):  # the packaged app
        return [sys.executable, "app", "--hidden"]
    python = Path(sys.executable)
    windowless = python.with_name("pythonw.exe")
    if sys.platform == "win32" and windowless.is_file():
        python = windowless  # no console window at login
    main = Path(__file__).resolve().parent.parent / "__main__.py"
    return [str(python), str(main), "app", "--hidden"]


class Backend(Protocol):
    def current(self) -> list[str] | None:
        """The registered command, or None."""

    def enable(self, command: list[str]) -> None: ...

    def disable(self) -> None: ...


class WindowsRunKey:
    """HKEY_CURRENT_USER\\...\\Run, value "PingMe" (no admin rights needed)."""

    def __init__(self, registry: Any = None, key_path: str = RUN_KEY, name: str = APP_NAME):
        if registry is None:
            import winreg as registry
        self.reg = registry
        self.key_path = key_path
        self.name = name

    def current(self) -> list[str] | None:
        try:
            with self.reg.OpenKey(self.reg.HKEY_CURRENT_USER, self.key_path) as key:
                value, _ = self.reg.QueryValueEx(key, self.name)
        except OSError:
            return None
        return _split_windows(str(value))

    def enable(self, command: list[str]) -> None:
        with self.reg.CreateKeyEx(
            self.reg.HKEY_CURRENT_USER, self.key_path, 0, self.reg.KEY_SET_VALUE
        ) as key:
            self.reg.SetValueEx(
                key, self.name, 0, self.reg.REG_SZ, subprocess.list2cmdline(command)
            )

    def disable(self) -> None:
        try:
            with self.reg.OpenKey(
                self.reg.HKEY_CURRENT_USER, self.key_path, 0, self.reg.KEY_SET_VALUE
            ) as key:
                self.reg.DeleteValue(key, self.name)
        except FileNotFoundError:
            pass


def _split_windows(command: str) -> list[str]:
    """The inverse of subprocess.list2cmdline for the simple commands PingMe writes."""
    parts, current, quoted = [], "", False
    for char in command:
        if char == '"':
            quoted = not quoted
        elif char == " " and not quoted:
            if current:
                parts.append(current)
            current = ""
        else:
            current += char
    if current:
        parts.append(current)
    return parts


class MacLaunchAgent:
    """~/Library/LaunchAgents/local.pingme.app.plist, loaded by macOS at login."""

    def __init__(self, folder: Path | None = None, label: str = AGENT_LABEL):
        self.folder = folder or Path.home() / "Library" / "LaunchAgents"
        self.label = label

    @property
    def path(self) -> Path:
        return self.folder / f"{self.label}.plist"

    def current(self) -> list[str] | None:
        try:
            data = plistlib.loads(self.path.read_bytes())
        except (OSError, plistlib.InvalidFileException):
            return None
        args = data.get("ProgramArguments")
        return [str(a) for a in args] if isinstance(args, list) else None

    def enable(self, command: list[str]) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        plist = {
            "Label": self.label,
            "ProgramArguments": command,
            "RunAtLoad": True,
            "ProcessType": "Interactive",
        }
        self.path.write_bytes(plistlib.dumps(plist))

    def disable(self) -> None:
        self.path.unlink(missing_ok=True)


def default_backend() -> Backend | None:
    if sys.platform == "win32":
        return WindowsRunKey()
    if sys.platform == "darwin":
        return MacLaunchAgent()
    return None


class StartAtLogin:
    """Keeps the login item in line with the setting, for the normal data folder only."""

    def __init__(
        self,
        backend: Backend | None,
        managed: bool,
        command: list[str] | None = None,
    ):
        self.backend = backend
        self.managed = managed
        self.command = command or launch_command()

    @classmethod
    def for_data_dir(cls, data_dir: Path, environ: Any = None) -> StartAtLogin:
        environ = os.environ if environ is None else environ
        managed = not paths.dev_mode(environ) and _same(data_dir, paths.default_data_dir())
        return cls(default_backend(), managed)

    @property
    def available(self) -> bool:
        return self.backend is not None and self.managed

    @property
    def why_unavailable(self) -> str:
        if self.backend is None:
            return "Start at login is not available on this system yet."
        return (
            "Start at login is set only for the normal PingMe data folder "
            "(not in dev mode or with --data-dir)."
        )

    def registered(self) -> bool:
        return self.available and self.backend.current() is not None

    def sync(self, enabled: bool) -> str:
        """Register or remove the login item. Returns what changed."""
        if not self.available:
            return "unmanaged"
        current = self.backend.current()
        if enabled:
            if current == self.command:
                return "unchanged"
            self.backend.enable(self.command)
            log.info("PingMe will start at login")
            return "enabled"
        if current is None:
            return "unchanged"
        self.backend.disable()
        log.info("PingMe will no longer start at login")
        return "disabled"


def _same(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False
