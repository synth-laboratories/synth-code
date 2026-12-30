"""Fetches the Doppio checker, only when a person asks, and lets no other bytes than the pinned ones become a program.

The SHA-256 is the one that Doppio's own theorem names: `Doppio/Headline.lean` proves the soundness of the
binary with this digest, and `checker/bin/LAYER.json` repeats it. The commit is the one that put the binary and its
theorem into the repository together (version 37).
"""

from __future__ import annotations

import hashlib
import http.client
import os
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any, Final

from synth_code.limits import LIMITS
from synth_code.notebook_bridge_security import is_env_offline
from synth_code.notebook_chautauqua_doppio import DOPPIO_PINNED_BINARY_SHA256, configure_doppio
from synth_code.notebook_theory_source import TheoryError

__all__ = ("DOPPIO_COMMIT", "DOPPIO_URL", "doppio_place", "fetch_doppio")

DOPPIO_COMMIT: Final = "1d6902e9e09b6d595b1c8bf2a0e1e28ff4ff1240"
DOPPIO_URL: Final = f"https://raw.githubusercontent.com/leanprover/doppio/{DOPPIO_COMMIT}/checker/bin/doppio"
_BYTES: Final = 4_997_416
_TIMEOUT_SECONDS: Final = LIMITS.doppio_fetch_timeout_seconds


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_: Any) -> None:
        return None


def _open(url: str) -> IO[bytes]:
    return urllib.request.build_opener(_NoRedirect).open(url, timeout=_TIMEOUT_SECONDS)


def doppio_place() -> Path:
    """Where the fetched checker lies. Its folder has the digest as its name, so another version is another folder."""
    cache = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(cache).expanduser().resolve() / "synth-code" / "doppio" / DOPPIO_PINNED_BINARY_SHA256 / "doppio"


def _there(place: Path) -> bool:
    try:
        return hashlib.sha256(place.read_bytes()).hexdigest() == DOPPIO_PINNED_BINARY_SHA256
    except FileNotFoundError:
        return False


def fetch_doppio(owner: Path, *, opener: Callable[[str], IO[bytes]] = _open) -> dict[str, Any]:
    """Download the pinned checker, check it, and set it up for OWNER. Returns the status of Doppio."""
    place = doppio_place()
    if not _there(place):
        if is_env_offline():
            raise TheoryError("doppio_fetch_offline: Synth Code is offline")
        _download(place, opener)
    return configure_doppio(owner, {"binary_path": str(place), "expected_sha256": DOPPIO_PINNED_BINARY_SHA256,
                                    "execution_mode": "auto"})


def _download(place: Path, opener: Callable[[str], IO[bytes]]) -> None:
    place.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with opener(DOPPIO_URL) as answer:
            data = answer.read(_BYTES + 1)
    except (http.client.HTTPException, urllib.error.URLError, OSError) as cause:
        raise TheoryError(f"doppio_fetch_failed: {DOPPIO_URL}: {cause}") from cause
    found = hashlib.sha256(data).hexdigest()
    if found != DOPPIO_PINNED_BINARY_SHA256:
        size = f"more than {_BYTES}" if len(data) > _BYTES else str(len(data))
        raise TheoryError(f"doppio_fetch_mismatch: expected {DOPPIO_PINNED_BINARY_SHA256}, got {found} ({size} bytes)")
    # Only checked bytes reach the disk, and they get their name and the right to run last.
    descriptor, name = tempfile.mkstemp(dir=place.parent, prefix=".doppio-")
    part = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        part.chmod(0o500)
        os.replace(part, place)
    finally:
        part.unlink(missing_ok=True)
