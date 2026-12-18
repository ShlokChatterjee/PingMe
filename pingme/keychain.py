"""Secrets in the OS keychain (Windows Credential Manager, macOS Keychain, Secret Service).

Each secret is stored under service "PingMe" with the variable name as the user name.
Errors name the variable and the keychain, never the value.
"""

from __future__ import annotations

import logging

import keyring
from keyring.errors import PasswordDeleteError

SERVICE = "PingMe"

# Values that grant access to something. The two email addresses are settings, not
# secrets, and live in settings.json.
KEYCHAIN_VARS = ("MOODLE_ICS_URL", "GMAIL_APP_PASSWORD", "LLM_API_KEY")

log = logging.getLogger(__name__)

_FRIENDLY_NAMES = {
    "keyring.backends.Windows": "Windows Credential Manager",
    "keyring.backends.macOS": "macOS Keychain",
    "keyring.backends.SecretService": "Secret Service keyring",
    "keyring.backends.kwallet": "KWallet",
}


class KeychainError(Exception):
    """The keychain is unavailable or refused a change. Never carries a secret."""


def _check(name: str) -> None:
    if name not in KEYCHAIN_VARS:
        raise ValueError(f"{name} is not stored in the keychain")


def keychain_name() -> str:
    """A readable name for the active keychain, for messages to the student."""
    cls = type(keyring.get_keyring())
    return _FRIENDLY_NAMES.get(cls.__module__, cls.__name__)


def get_secret(name: str) -> str:
    """The stored value, or "" when it is not set or the keychain cannot be read."""
    _check(name)
    try:
        return keyring.get_password(SERVICE, name) or ""
    except Exception as exc:  # any backend failure means "not available here"
        log.warning("Could not read %s from the keychain (%s)", name, type(exc).__name__)
        return ""


def set_secret(name: str, value: str) -> None:
    _check(name)
    if not value:
        raise ValueError(f"{name} must not be empty")
    try:
        keyring.set_password(SERVICE, name, value)
    except Exception as exc:
        raise KeychainError(
            f"Could not save {name} in the system keychain ({type(exc).__name__})."
        ) from None


def delete_secret(name: str) -> bool:
    """Remove a secret; False when it was not stored."""
    _check(name)
    try:
        keyring.delete_password(SERVICE, name)
    except PasswordDeleteError:
        return False
    except Exception as exc:
        raise KeychainError(
            f"Could not remove {name} from the system keychain ({type(exc).__name__})."
        ) from None
    return True
