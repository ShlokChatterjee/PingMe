"""Where PingMe keeps its files.

By default everything lives in the per-user data folder
(`platformdirs.user_data_dir("PingMe")`, e.g. `%LOCALAPPDATA%\\PingMe` on Windows).
`--data-dir` overrides it, and `PINGME_DEV=1` keeps the repository layout
(`./data`, `./.env`, `./config.yaml`) for development.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

import platformdirs

APP_NAME = "PingMe"
DEV_ENV = "PINGME_DEV"
SETTINGS_FILE = "settings.json"
DEV_DATA_DIR = Path("data")


def default_data_dir() -> Path:
    """The per-user data folder. Tests replace this with a temporary folder."""
    return Path(platformdirs.user_data_dir(APP_NAME, appauthor=False))


def dev_mode(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return env.get(DEV_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def resolve_data_dir(
    override: str | Path | None = None, environ: Mapping[str, str] | None = None
) -> Path:
    """`--data-dir` if given, `./data` in dev mode, otherwise the per-user folder."""
    if override:
        return Path(override).expanduser()
    if dev_mode(environ):
        return DEV_DATA_DIR
    return default_data_dir()


def default_paths(data_dir: Path) -> dict[str, Path]:
    """Settings path fields for a data folder."""
    return {
        "db_path": data_dir / "pingme.db",
        "browser_state_path": data_dir / "browser_state" / "moodle.json",
        "outlines_dir": data_dir / "outlines",
        "log_file": data_dir / "pingme.log",
    }
