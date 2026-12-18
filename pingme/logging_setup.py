"""Logging with every configured secret masked (R26)."""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterable
from pathlib import Path

MASK = "********"


def mask_secrets(text: str, secrets: Iterable[str]) -> str:
    # Longest first, so a secret containing another secret is fully masked.
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        text = text.replace(secret, MASK)
    return text


class SecretMaskingFormatter(logging.Formatter):
    """Masks secrets in the whole rendered record, including tracebacks."""

    def __init__(self, secrets: Iterable[str], fmt: str | None = None, datefmt: str | None = None):
        super().__init__(fmt=fmt, datefmt=datefmt)
        self._secrets = [s for s in secrets if s]

    def format(self, record: logging.LogRecord) -> str:
        return mask_secrets(super().format(record), self._secrets)


LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def setup_logging(
    secrets: Iterable[str], level: int = logging.INFO, log_file: Path | None = None
) -> None:
    secrets = list(secrets)
    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    for handler in handlers:
        handler.setFormatter(SecretMaskingFormatter(secrets, LOG_FORMAT))
        root.addHandler(handler)
    # Third-party request logs can include full URLs (the .ics URL embeds a token).
    for noisy in ("httpx", "httpcore", "anthropic", "apscheduler.executors.default"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def close_file_logs(folder: Path) -> None:
    """Close log files inside `folder`, so they can be deleted (Windows locks open files)."""
    root = logging.getLogger()
    target = Path(folder).resolve()
    for handler in list(root.handlers):
        if isinstance(handler, logging.FileHandler):
            path = Path(handler.baseFilename).resolve()
            if path == target or target in path.parents:
                root.removeHandler(handler)
                handler.close()
