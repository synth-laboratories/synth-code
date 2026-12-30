"""Where the person's keys for commands are kept: the macOS Keychain (SUB-1526).

Actor: the person adds and removes a key, in a terminal. The broker reads one for each request, so a key that is
removed is not used again. No confined command reaches the Keychain. Any other program that runs as the person can
ask the Keychain for these keys, as for all that the system's `security` program keeps.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Final, Protocol

from .limits import LIMITS

__all__ = ("KeyInvalid", "KeyStore", "Keychain", "StoreFailed", "check_key", "keychain")

_SECURITY: Final = Path("/usr/bin/security")
_LABEL: Final = "synth-code.command-key"
_NOT_FOUND: Final = 44  # errSecItemNotFound, as `security` ends
# Every issued key fits. A short one would be found by chance in ordinary text.
_KEY: Final = re.compile(r"[A-Za-z0-9._~+/=:-]{16,4096}")


class KeyInvalid(ValueError):
    """The text cannot be a key. The message does not hold it."""


class StoreFailed(Exception):
    """The store did not do what was asked. The message holds no value."""


class KeyStore(Protocol):
    def get(self, service: str) -> str | None: ...
    def holds(self, service: str) -> bool: ...
    def put(self, service: str, key: str) -> None: ...
    def remove(self, service: str) -> bool: ...


def check_key(key: str) -> str:
    if _KEY.fullmatch(key) is None:
        raise KeyInvalid("Not a key · 16 or more letters, digits and . _ ~ + / = : -")
    return key


class Keychain:
    """Through the system's own program. A value goes in by its standard input and never by an argument."""

    def __init__(self, program: Path = _SECURITY) -> None:
        self._program = program

    def get(self, service: str) -> str | None:
        done = self._run("find-generic-password", "-s", _LABEL, "-a", service, "-w")
        return None if done is None else done.strip()

    def holds(self, service: str) -> bool:
        return self._run("find-generic-password", "-s", _LABEL, "-a", service) is not None

    def put(self, service: str, key: str) -> None:
        # `security -i` reads commands. The key has no character that it would read as something else.
        self._run("-i", given=f"add-generic-password -U -s {_LABEL} -a {service} -w {check_key(key)}\n")
        if self.get(service) != key:  # In this form the program ends well also when it kept nothing.
            raise StoreFailed("The Keychain did not keep the key")

    def remove(self, service: str) -> bool:
        return self._run("delete-generic-password", "-s", _LABEL, "-a", service) is not None

    def _run(self, *words: str, given: str = "") -> str | None:
        """What the program printed, or None when there is no such key. Raises StoreFailed."""
        try:
            done = subprocess.run([str(self._program), *words], input=given, capture_output=True, text=True, check=False,
                                  timeout=LIMITS.key_store_seconds)
        except (OSError, subprocess.TimeoutExpired, UnicodeError) as error:
            raise StoreFailed(f"The Keychain did not answer · {type(error).__name__}") from None
        if done.returncode == _NOT_FOUND:
            return None
        if done.returncode:
            raise StoreFailed(f"The Keychain refused · {done.returncode}")
        return done.stdout


def keychain() -> KeyStore:
    """Raises StoreFailed where there is no Keychain: a key is never kept in a weaker place."""
    if sys.platform != "darwin":
        raise StoreFailed("Keys for commands need the macOS Keychain. There is no such place on this system yet")
    return Keychain()
