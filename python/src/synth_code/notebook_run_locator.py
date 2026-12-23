"""One small private file per connected run: where its owner store and notebook are (SUB-1144).

The notebook server starts knowing only the run Core named. This file tells it where to look; it
grants nothing. The owner store decides, on every call.
"""

from __future__ import annotations

import json
import os
import secrets
import stat
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Final

from .limits import LIMITS
from .notebook_connection import ConnectionRefused, Refusal, RunIdentity

__all__ = ("RUN_FILES", "RunLocator", "find", "remove", "save", "scan")

_BYTES_MAX = LIMITS.notebook_run_locator_bytes_max
_DATABASES = ("notebook-threads.sqlite3", "notebook-access.sqlite", "notebook-views.sqlite")
# What answering a run changes in its owner's store: the record of the call, the grant's use, a view's
# state and a proposal for review. The store also holds which programs the notebook runs and which
# folder it belongs to. Those the server never changes. SQLite keeps up to three files beside each.
RUN_FILES: Final = (
    *(name + side for name in _DATABASES for side in ("", "-journal", "-wal", "-shm")),
    "notebook-review.lock", "review-*.json", ".review-write-*",
)


@dataclass(frozen=True, slots=True)
class RunLocator:
    workspace: str
    run: str
    owner: str
    notes_root: str
    connection_id: str

    def __post_init__(self) -> None:
        if not all(isinstance(value, str) and value for value in asdict(self).values()):
            raise ConnectionRefused(Refusal.IDENTITY_INVALID, "a run locator holds five names")
        if not Path(self.owner).is_absolute() or not Path(self.notes_root).is_absolute():
            raise ConnectionRefused(Refusal.IDENTITY_INVALID, "a run locator names absolute folders")

    @property
    def identity(self) -> RunIdentity:
        return RunIdentity(self.workspace, self.run)


def _path(state: Path, identity: RunIdentity) -> Path:
    return state / f"{identity.agent_id}.json"


def _read(path: Path) -> RunLocator:
    """One record. However it is damaged, the refusal is the same kind; only a missing one is another matter."""
    try:
        locator = _parsed(path)
        _ = locator.identity
    except FileNotFoundError:
        raise
    except (OSError, ValueError, RecursionError) as error:
        if isinstance(error, ConnectionRefused):
            raise
        raise ConnectionRefused(
            Refusal.IDENTITY_INVALID, f"the run locator cannot be read ({type(error).__name__})"
        ) from error
    return locator


def _parsed(path: Path) -> RunLocator:
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), encoding="utf-8") as source:
        held = os.fstat(source.fileno())
        if not stat.S_ISREG(held.st_mode) or held.st_uid != os.getuid() or held.st_mode & 0o077:
            raise ConnectionRefused(Refusal.IDENTITY_INVALID, "the run locator is not a private file")
        raw = json.loads(source.read(_BYTES_MAX))
    if not isinstance(raw, dict) or set(raw) != set(RunLocator.__slots__):
        raise ConnectionRefused(Refusal.IDENTITY_INVALID, "unknown run locator fields")
    return RunLocator(**raw)


def find(state: Path, identity: RunIdentity) -> RunLocator:
    try:
        locator = _read(_path(state, identity))
    except FileNotFoundError:
        raise ConnectionRefused(Refusal.NOT_CONNECTED, "no notebook is connected to this run") from None
    if locator.identity != identity:
        raise ConnectionRefused(Refusal.NOT_CONNECTED, "the notebook is connected to another run")
    return locator


def scan(state: Path) -> Iterator[RunLocator]:
    """Every run that can reach its notebook. One whose record is damaged cannot, and never stands in another's way."""
    for path in sorted(state.glob("run-*.json")):
        try:
            yield _read(path)
        except (FileNotFoundError, ConnectionRefused):
            continue


def save(state: Path, locator: RunLocator) -> None:
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(state, 0o700)
    path = _path(state, locator.identity)
    staged = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    with open(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as out:
        json.dump(asdict(locator), out)
    os.replace(staged, path)


def remove(state: Path, identity: RunIdentity) -> None:
    _path(state, identity).unlink(missing_ok=True)
