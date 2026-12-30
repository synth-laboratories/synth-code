"""Texts that were already looked at and held no secret, so that a long conversation is not looked at again (SUB-1529).

Each step of an agent is a process of its own and sends the whole conversation again. What one process looked at is
kept for the next one as a digest, below Synth Code's own folder, which no confined program opens. The digest is made
with a random word of this file, so it cannot be compared with a known text without the file. Other rules have another
file, so a text is looked at again after they change.

This only saves time. When the file cannot be used, every text is looked at.
"""

from __future__ import annotations

import hashlib
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from .off_limits import own_folders
from .owner_file import directory

__all__ = ("CheckedText", "saved")

_FOLDER: Final = "checked"
_RULES: Final = ("redact.py", "secret_scan.py", "plain_value.py", "outgoing.py")
_UNUSED_SECONDS: Final = 86_400  # the file of other rules may belong to another installed version
_SALT_BYTES: Final = 32
_DIGEST_BYTES: Final = 16
_FILE_BYTES_MAX: Final = 1 << 20  # 65,534 texts; then it starts again


class CheckedText:
    """The texts that hold no secret, by digest. PATH keeps them for the next process; without it they last as long as this one."""

    def __init__(self, path: Path | None = None) -> None:
        self._path, self._salt, self._new = path, os.urandom(_SALT_BYTES), []
        self._known: set[bytes] = set()
        if path is None:
            return
        try:
            directory(path.parent)
            for old in path.parent.glob("*.bin"):
                seen = old.stat()
                if seen.st_size > _FILE_BYTES_MAX or old != path and time.time() - seen.st_mtime > _UNUSED_SECONDS:
                    old.unlink()
            try:
                with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as made:
                    made.write(self._salt)
            except FileExistsError:
                kept = path.read_bytes()
                if len(kept) < _SALT_BYTES:  # another process makes it at this moment
                    self._path = None
                    return
                self._salt = kept[:_SALT_BYTES]
                self._known = {kept[at:at + _DIGEST_BYTES] for at in range(_SALT_BYTES, len(kept), _DIGEST_BYTES)}
        except (OSError, ValueError):
            self._path = None

    def _digest(self, text: str) -> bytes:
        return hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=_DIGEST_BYTES, key=self._salt).digest()

    def holds(self, text: str) -> bool:
        return self._digest(text) in self._known

    def add(self, text: str) -> None:
        """TEXT held no secret."""
        digest = self._digest(text)
        if digest not in self._known:
            self._known.add(digest)
            self._new.append(digest)

    def save(self) -> None:
        """Keep what is new for the next process."""
        new, self._new = self._new, []
        if self._path is None or not new:
            return
        try:
            with open(os.open(self._path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW), "ab", buffering=0) as kept:
                kept.write(b"".join(new))
        except OSError:
            self._path = None


def saved(home: Path | None = None, environ: Mapping[str, str] | None = None) -> CheckedText:
    """The texts that this person's earlier requests held, checked with the rules of this version."""
    rules = hashlib.sha256()
    try:
        for name in _RULES:
            rules.update(Path(__file__).with_name(name).read_bytes())
        own = own_folders(home or Path.home(), os.environ if environ is None else environ)[-1]
    except (OSError, RuntimeError):  # no home folder
        return CheckedText()
    return CheckedText(own / _FOLDER / f"{rules.hexdigest()[:16]}.bin")
