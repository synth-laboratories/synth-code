"""The environments opened in one project: each version in its own folder, and which one is in use.

Runs are kept by the session, never here, so changing or restoring a version cannot lose one.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
from dataclasses import dataclass
from pathlib import Path

from synth_code.research_runs.errors import ResearchCode, ResearchRefused, Stage
from synth_code.research_runs.fields import NAME, Fields, load_json

from .package import LOCK, Environment, check_requirements, locked_environment

__all__ = ("EnvironmentStore", "Preview")

_ROOT = ".synth-research"
_STATE = "current.json"
_MAX_FILE_BYTES = 1024 * 1024
_SHOWN = 16


@dataclass(frozen=True, slots=True)
class Preview:
    """What would change, and what the person is asked to allow. `digest` is what an approval names."""

    name: str
    title: str
    version: str
    replaces: str | None
    digest: str
    added: tuple[str, ...]
    changed: tuple[str, ...]
    removed: tuple[str, ...]
    asks: tuple[str, ...]

    def wire(self) -> dict[str, object]:
        return {"name": self.name, "title": self.title, "version": self.version, "replaces": self.replaces,
                "digest": self.digest, "added": list(self.added), "changed": list(self.changed),
                "removed": list(self.removed), "asks": list(self.asks)}

    def lines(self) -> tuple[str, ...]:
        head = f"{self.title} {self.version}" + ("" if self.replaces is None else f", replaces {self.replaces}")
        files = (f"{word}: {', '.join(names)}" for word, names in
                 (("Added", self.added), ("Changed", self.changed), ("Removed", self.removed)) if names)
        return (head, *files, *(f"Asks: {item}" for item in self.asks), f"Digest: {self.digest}")


def _refuse(code: ResearchCode, detail: str) -> ResearchRefused:
    return ResearchRefused(code, Stage.OPEN, detail)


def _write(path: Path, raw: bytes, mode: int) -> None:
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(handle, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def _read(path: Path) -> bytes:
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError as error:
        raise _refuse(ResearchCode.ENVIRONMENT_MISSING, f"{path.name} is missing") from error
    except OSError as error:
        raise _refuse(ResearchCode.ENVIRONMENT_PATH, f"{path.name} is not a plain file") from error
    with os.fdopen(handle, "rb") as stream:
        raw = stream.read(_MAX_FILE_BYTES + 1)
    if len(raw) > _MAX_FILE_BYTES:
        raise _refuse(ResearchCode.FILE_TOO_LARGE, f"{path.name} is over {_MAX_FILE_BYTES} bytes")
    return raw


class EnvironmentStore:
    def __init__(self, project: Path) -> None:
        self._root = project.resolve(strict=True) / _ROOT

    def _folder(self, name: str) -> Path:
        if NAME.fullmatch(name) is None:
            raise _refuse(ResearchCode.FIELD_INVALID, "an environment has a short lower-case name")
        folder = self._root / name
        for path in (self._root, folder):
            if path.is_symlink():
                raise _refuse(ResearchCode.ENVIRONMENT_PATH, f"{path.name} is a link")
        return folder

    def _pointer(self, name: str) -> tuple[str, str | None] | None:
        path = self._folder(name) / _STATE
        if not path.exists() and not path.is_symlink():
            return None
        fields = Fields(load_json(_read(path), _STATE), "current")
        found = fields.digest("current"), fields.optional("previous", fields.digest)
        fields.done()
        return found

    def _version(self, name: str, digest: str) -> Environment:
        folder = self._folder(name) / digest[:_SHOWN]
        if folder.is_symlink() or not folder.is_dir():
            raise _refuse(ResearchCode.ENVIRONMENT_MISSING, f"{name} {digest[:_SHOWN]} is not in this project")
        with os.scandir(folder) as entries:
            files = {entry.name: _read(folder / entry.name) for entry in entries}
        found = locked_environment(files)
        if found.digest != digest or found.name != name:
            raise _refuse(ResearchCode.ENVIRONMENT_CHANGED, f"{name} is not the environment that was opened")
        return found

    def current(self, name: str) -> Environment:
        """The version in use, with every file checked again."""
        pointer = self._pointer(name)
        if pointer is None:
            raise _refuse(ResearchCode.ENVIRONMENT_MISSING, f"{name} is not open in this project")
        return self._version(name, pointer[0])

    def preview(self, found: Environment) -> Preview:
        """Say what opening would change. Nothing is written."""
        check_requirements(found)
        pointer = self._pointer(found.name)
        held = None if pointer is None else self._version(found.name, pointer[0])
        old = {} if held is None else held.files
        return Preview(
            found.name, found.title, found.version, None if held is None else held.version, found.digest,
            tuple(sorted(found.files.keys() - old.keys())),
            tuple(sorted(name for name in found.files.keys() & old.keys() if found.files[name] != old[name])),
            tuple(sorted(old.keys() - found.files.keys())), found.asks(),
        )

    def open(self, found: Environment, approved: str) -> Preview:
        """Put one approved environment in the project and use it. The approval names exactly these bytes."""
        shown = self.preview(found)
        if approved != found.digest:
            raise _refuse(ResearchCode.APPROVAL_MISMATCH, "the approval names another environment")
        folder = self._folder(found.name)
        for path in (self._root, folder):
            path.mkdir(mode=0o700, exist_ok=True)
        final = folder / found.digest[:_SHOWN]
        if not final.exists():
            fresh = folder / f".{secrets.token_hex(8)}"
            fresh.mkdir(mode=0o700)
            try:
                for name, raw in {**found.files, LOCK: found.lock}.items():
                    _write(fresh / name, raw, 0o400)
                fresh.rename(final)
            except BaseException:
                shutil.rmtree(fresh)
                raise
        self._version(found.name, found.digest)
        pointer = self._pointer(found.name)
        if pointer is None or pointer[0] != found.digest:
            self._point(found.name, found.digest, None if pointer is None else pointer[0])
        return shown

    def rollback(self, name: str) -> Environment:
        """Use the version before this one. Both stay in the project."""
        pointer = self._pointer(name)
        if pointer is None or pointer[1] is None:
            raise _refuse(ResearchCode.ENVIRONMENT_NO_PREVIOUS, f"{name} has no earlier version here")
        found = self._version(name, pointer[1])
        self._point(name, pointer[1], pointer[0])
        return found

    def _point(self, name: str, current: str, previous: str | None) -> None:
        folder = self._folder(name)
        fresh = folder / f".{secrets.token_hex(8)}"
        _write(fresh, json.dumps({"current": current, "previous": previous}).encode() + b"\n", 0o600)
        fresh.replace(folder / _STATE)
