"""One file per projection. State and cursor change in one rename, so a crash repeats no event."""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .contracts import ProjectionState

__all__ = ("load_state", "one_writer", "save_state")

_VERSION = 1


def _folder(workspace: Path, package: str) -> Path:
    folder = workspace / ".synth" / "plugin-events" / package
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.resolve() != workspace.resolve() / ".synth" / "plugin-events" / package:
        raise ValueError("the projection folder is a link")
    return folder


@contextmanager
def one_writer(workspace: Path, package: str, projection: str) -> Iterator[None]:
    """Two clients reading one projection advance it one after the other."""
    lock = os.open(_folder(workspace, package) / f"{projection}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock)


def load_state(workspace: Path, package: str, revision: str, projection: str, source: str) -> ProjectionState:
    """The saved state, or the start: another version of the package or another session begins again."""
    start = ProjectionState(package, revision, projection, source, 0, None)
    try:
        raw = json.loads((_folder(workspace, package) / f"{projection}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return start
    if set(raw) != {"version", "revision", "source", "cursor", "state"} or raw["version"] != _VERSION:
        raise ValueError("the saved projection has another shape")
    if (raw["revision"], raw["source"]) != (revision, source):
        return start
    if type(raw["cursor"]) is not int or not isinstance(raw["state"], (dict, type(None))):
        raise ValueError("the saved projection has a field of another type")
    return ProjectionState(package, revision, projection, source, raw["cursor"], raw["state"])


def save_state(workspace: Path, state: ProjectionState) -> None:
    target = _folder(workspace, state.package) / f"{state.projection}.json"
    body = json.dumps({
        "version": _VERSION, "revision": state.revision, "source": state.source,
        "cursor": state.cursor, "state": state.state,
    }, allow_nan=False)
    draft = target.with_suffix(".new")
    handle = os.open(draft, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as file:
        file.write(body)
        file.flush()
        os.fsync(file.fileno())
    draft.replace(target)
