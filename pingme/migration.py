"""One-time import of a repository setup (`.env`, `config.yaml`, `data/`) into the
per-user data folder and the OS keychain.

The originals are copied, not moved, so nothing is lost if something goes wrong; the
report tells the student what went where and what they can delete. Messages name
variables and files, never secret values.
"""

from __future__ import annotations

import shutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from pingme.config import (
    _MISSING,
    _YAML_FIELDS,
    EMAIL_FIELDS,
    SECRET_VARS,
    ConfigError,
    Settings,
    _apply,
    _dig,
    _read_yaml,
    _validate,
    read_settings_json,
    write_settings_json,
)
from pingme.keychain import KEYCHAIN_VARS, KeychainError, keychain_name, set_secret
from pingme.paths import DEV_ENV, SETTINGS_FILE


@dataclass
class MigrationReport:
    source: Path
    data_dir: Path
    keychain: str = ""
    secrets: list[str] = field(default_factory=list)
    addresses: list[str] = field(default_factory=list)
    settings: list[str] = field(default_factory=list)
    ignored_settings: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    skipped_files: list[str] = field(default_factory=list)
    leftovers: list[str] = field(default_factory=list)

    def render(self) -> str:
        lines = [f"PingMe moved your setup from {self.source} to {self.data_dir}:"]
        if self.secrets:
            lines.append(f"  - {', '.join(self.secrets)} -> {self.keychain} (service 'PingMe')")
        if self.addresses or self.settings:
            moved = self.addresses + [f"config.yaml {name}" for name in self.settings]
            lines.append(f"  - {', '.join(moved)} -> {SETTINGS_FILE}")
        if self.files:
            lines.append(f"  - data/ ({len(self.files)} files) -> {self.data_dir}")
        if self.skipped_files:
            lines.append(
                f"  - kept the existing copy of {len(self.skipped_files)} file(s) already "
                f"in the new folder: {', '.join(self.skipped_files[:5])}"
                + (" ..." if len(self.skipped_files) > 5 else "")
            )
        if self.ignored_settings:
            lines.append(
                "  - not carried over (data now lives in the folder above): "
                + ", ".join(self.ignored_settings)
            )
        if len(lines) == 1:
            lines.append("  - nothing to import")
        if self.leftovers:
            lines.append(
                "The originals are unchanged. Once PingMe works, delete "
                + ", ".join(self.leftovers)
                + (" (.env holds secrets in plain text)." if ".env" in self.leftovers else ".")
            )
        lines.append(f"To keep using the repository files instead, set {DEV_ENV}=1.")
        return "\n".join(lines)


def legacy_files(source: Path) -> list[str]:
    """PingMe's own setup files in `source`.

    Only files that are recognisably PingMe's count, so running PingMe from a folder
    that happens to hold some other `.env` or `data/` imports nothing.
    """
    found = []
    env_file = source / ".env"
    if env_file.is_file() and any(k in SECRET_VARS for k in dotenv_values(env_file)):
        found.append(".env")
    if _is_pingme_config(source / "config.yaml"):
        found.append("config.yaml")
    data = source / "data"
    if (data / "pingme.db").is_file() or (data / "browser_state").is_dir():
        found.append("data/")
    return found


def _is_pingme_config(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        data = _read_yaml(path)
    except ConfigError:
        return False
    return any(keys[0] in data for keys in _YAML_FIELDS)


def needs_migration(data_dir: Path, source: Path) -> bool:
    """True when the data folder is not set up yet and `source` holds an old setup."""
    if (data_dir / SETTINGS_FILE).exists():
        return False
    if _same_place(source / "data", data_dir):
        return False
    return bool(legacy_files(source))


def migrate(data_dir: Path, source: Path, now: datetime | None = None) -> MigrationReport:
    """Import `.env`, `config.yaml`, and `data/` from `source` into `data_dir`.

    Secrets go to the keychain first: if the keychain refuses, nothing else changes and
    the migration can be retried. settings.json is written last; its presence marks the
    migration as done.
    """
    source = source.resolve()
    report = MigrationReport(source=source, data_dir=data_dir.resolve())
    if _same_place(source / "data", data_dir):
        raise ConfigError("The data folder is the repository's data/ folder; nothing to move.")

    found = legacy_files(source)
    env: dict[str, str] = {}
    if ".env" in found:
        env = {k: v.strip() for k, v in dotenv_values(source / ".env").items() if v}
        report.leftovers.append(".env")

    settings = read_settings_json(data_dir / SETTINGS_FILE)
    if "config.yaml" in found:
        yaml_data = _read_yaml(source / "config.yaml")
        checked: dict[str, Any] = {}
        _apply(checked, yaml_data, "config.yaml")
        _validate(Settings(**checked))  # reject bad values before changing anything
        _copy_yaml_settings(yaml_data, settings, report)
        report.leftovers.append("config.yaml")

    secrets = {name: env[name] for name in KEYCHAIN_VARS if env.get(name)}
    if secrets:
        report.keychain = keychain_name()
        for name, value in secrets.items():
            try:
                set_secret(name, value)
            except KeychainError as exc:
                raise ConfigError(
                    f"{exc} Nothing else was moved; the next run tries again. Fix the "
                    f"keychain, or set {DEV_ENV}=1 to keep using .env."
                ) from None
            report.secrets.append(name)

    for keys, name in EMAIL_FIELDS.items():
        if env.get(name):
            settings.setdefault(keys[0], {})[keys[1]] = env[name]
            report.addresses.append(name)

    if "data/" in found:
        _copy_tree(source / "data", data_dir, report)
        if report.files:
            report.leftovers.append("data/")

    settings["migration"] = {
        "source": str(source),
        "migrated_at": (now or datetime.now(UTC)).isoformat(timespec="seconds"),
        "imported": sorted(set(report.secrets + report.addresses))
        + [f"config.yaml {name}" for name in report.settings],
    }
    write_settings_json(data_dir / SETTINGS_FILE, settings)
    return report


def _copy_yaml_settings(
    yaml_data: Mapping[str, Any], settings: dict[str, Any], report: MigrationReport
) -> None:
    known = set()
    for keys in _YAML_FIELDS:
        known.add(keys[0])
        raw = _dig(yaml_data, keys)
        if raw is _MISSING:
            continue
        dotted = ".".join(keys)
        if keys[0] == "paths":
            report.ignored_settings.append(f"config.yaml {dotted}")
            continue
        node = settings
        for key in keys[:-1]:
            node = node.setdefault(key, {})
        node[keys[-1]] = raw
        report.settings.append(dotted)
    for key in yaml_data:
        if key not in known:
            report.ignored_settings.append(f"config.yaml {key} (unknown setting)")


def _copy_tree(src: Path, dest: Path, report: MigrationReport) -> None:
    for path in sorted(src.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(src)
        target = dest / relative
        if target.exists():
            report.skipped_files.append(relative.as_posix())
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        report.files.append(relative.as_posix())


def _same_place(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False
