"""Typed read/write/list over one store subfolder, with ownership and compare-and-swap.

Resolution order, lowest precedence first: user (`<home>/<store>/`), checked-in
(`<repo>/.synth-code/tanha/`, read-only, tanha only), project
(`<home>/projects/<repo-key>/<store>/`). A higher scope's entry with the same id wins.
"""

from __future__ import annotations

import contextlib
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from ..limits import LIMITS
from ..project_file import ProjectFileRefused, read_text
from .entry import Entry, EntryId, decode_entry, encode_entry
from .errors import (
    MemoryAccessDenied,
    MemoryConflict,
    MemoryEntryInvalid,
    MemoryEntryNotFound,
    MemoryEntryTooLarge,
    MemoryStage,
    MemoryWithheld,
)
from .git_repo import CommitId, MemoryRepo
from .journal import MemoryRead, ReadSink
from .origin import Reader, note
from .paths import MemoryHome, Scope, StoreName
from .redact import SecretKind, redact

__all__ = [
    "ExpectAbsent",
    "ExpectCommit",
    "Expectation",
    "MemoryStore",
    "ResolvedEntry",
    "WriteReceipt",
    "open_store",
]

_PRECEDENCE: tuple[Scope, ...] = (Scope.USER, Scope.CHECKED_IN, Scope.PROJECT)


def _fsync_directory(directory: Path) -> None:
    try:
        dir_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _atomic_write_text(path: Path, text: str) -> None:
    """Write UTF-8 text via sibling temp file, fsync, atomic replace, and parent-dir fsync."""
    parent = path.parent
    tmp = parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    encoded = text.encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        _fsync_directory(parent)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


@dataclass(frozen=True, slots=True)
class ExpectAbsent:
    """The writer believes the entry does not exist yet in the target scope."""


@dataclass(frozen=True, slots=True)
class ExpectCommit:
    """The writer read the entry at this commit; refuse if it moved since."""

    commit: CommitId


Expectation = ExpectAbsent | ExpectCommit


@dataclass(frozen=True, slots=True)
class ResolvedEntry:
    entry: Entry
    store: StoreName
    scope: Scope
    path: Path
    # None for checked-in entries, which live in the project repo, not the memory repo.
    commit: CommitId | None
    # The store sub-folder the entry lives in (`research/experiments/`); None at the store root.
    folder: StoreName | None = None

    @property
    def key(self) -> str:
        """`<store>/<id>` or `<store>/<folder>/<id>`: the entry's name in listings and the index."""
        middle = "" if self.folder is None else f"{self.folder}/"
        return f"{self.store}/{middle}{self.entry.id}"

    def expect(self) -> Expectation:
        return ExpectAbsent() if self.commit is None else ExpectCommit(self.commit)


@dataclass(frozen=True, slots=True)
class WriteReceipt:
    store: StoreName
    id: EntryId
    scope: Scope
    path: Path
    commit: CommitId
    redacted: tuple[SecretKind, ...]


@dataclass(frozen=True, slots=True)
class MemoryStore:
    """One store, opened by one plugin. Reads are open; writes need ownership."""

    home: MemoryHome
    store: StoreName
    owner: str
    sink: ReadSink | None = None
    # Optional sub-folder inside the store (`research/experiments/`, `research/<investigation>/`).
    folder: StoreName | None = None

    @property
    def repo(self) -> MemoryRepo:
        return MemoryRepo(self.home.root)

    def _guard_write(self, scope: Scope) -> Path:
        if self.owner != self.store.value:
            raise MemoryAccessDenied(
                MemoryStage.GUARD, f"plugin {self.owner!r} may not write store {self.store.value!r}")
        directory = self._dir(scope)
        if directory is None or not self.home.writable(scope):
            raise MemoryAccessDenied(MemoryStage.GUARD, f"scope {scope} is not writable for {self.store.value!r}")
        return directory

    def _resolve(self, directory: Path, scope: Scope, entry_id: EntryId) -> ResolvedEntry | None:
        path = directory / entry_id.filename
        text = self._text(path, scope)
        if text is None:
            return None
        entry = decode_entry(text, source=str(path))
        if entry.id != entry_id:
            raise MemoryEntryInvalid(MemoryStage.DECODE, f"{path}: id {entry.id} does not match file name")
        commit = None if scope is Scope.CHECKED_IN else self.repo.last_commit(path)
        return ResolvedEntry(entry, self.store, scope, path, commit, self.folder)

    def _text(self, path: Path, scope: Scope) -> str | None:
        """An entry the opened folder brought along is a project file, not the person's memory."""
        if scope is not Scope.CHECKED_IN or self.home.repo is None:
            return path.read_text(encoding="utf-8") if path.is_file() else None
        try:
            return read_text(self.home.repo, path, limit=LIMITS.memory_entry_bytes_max)
        except ProjectFileRefused as error:
            raise MemoryEntryInvalid(MemoryStage.READ, str(error)) from error

    def _dir(self, scope: Scope) -> Path | None:
        directory = self.home.store_dir(self.store, scope)
        if directory is None or self.folder is None:
            return directory
        return directory / self.folder.value

    def _layers(self) -> list[tuple[Scope, Path]]:
        return [(scope, d) for scope in _PRECEDENCE if (d := self._dir(scope)) is not None]

    def get(self, entry_id: EntryId, *, scope: Scope | None = None) -> ResolvedEntry | None:
        """The winning entry (or the one in `scope`), not journaled: use `read` for turn input."""
        layers = [(s, d) for s, d in self._layers() if scope is None or s is scope]
        found = None
        for layer_scope, directory in layers:
            found = self._resolve(directory, layer_scope, entry_id) or found
        return found

    def read(self, entry_id: EntryId) -> ResolvedEntry:
        """Read for a turn: resolves overrides and journals the path and commit."""
        found = self.get(entry_id)
        if found is None:
            raise MemoryEntryNotFound(MemoryStage.READ, f"{self.store.value}/{entry_id} not found")
        reader = Reader(self.home)
        if not reader.may_read(found):
            why = ("counts as Local only, because the record of its project cannot be read" if reader.origin_unreadable(found)
                   else "comes from a project that does not allow it here · /security")
            raise MemoryWithheld(MemoryStage.READ, f"{self.store.value}/{entry_id} {why}")
        if self.sink is not None:
            self.sink.record(MemoryRead.of(found))
        return found

    def list(self) -> tuple[ResolvedEntry, ...]:
        merged: dict[EntryId, ResolvedEntry] = {}
        for scope, directory in self._layers():
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.md")):
                resolved = self._resolve(directory, scope, EntryId(path.stem))
                if resolved is not None:
                    merged[resolved.entry.id] = resolved
        return tuple(sorted(merged.values(), key=lambda r: r.entry.id.value))

    def readable(self) -> tuple[ResolvedEntry, ...]:
        """Those of `list` that a turn in this project may show. The sink counts the others."""
        reader, found = Reader(self.home), self.list()
        shown = tuple(resolved for resolved in found if reader.may_read(resolved))
        if self.sink is not None and len(shown) < len(found):
            names = tuple(f"{self.store.value}/{resolved.entry.id}" for resolved in found
                          if resolved not in shown and reader.origin_unreadable(resolved))
            self.sink.withhold(len(found) - len(shown), names)
        return shown

    def walk(self) -> tuple[ResolvedEntry, ...]:
        """`list()` of the store root, then of each sub-folder one level down, in name order."""
        if self.folder is not None:
            return self.list()
        folders = sorted({
            child.name
            for _, directory in self._layers() if directory.is_dir()
            for child in directory.iterdir() if child.is_dir() and not child.name.startswith(".")
        })
        nested = (MemoryStore(self.home, self.store, self.owner, self.sink, StoreName(name)).list()
                  for name in folders)
        return self.list() + tuple(resolved for group in nested for resolved in group)

    def write(self, entry: Entry, expect: Expectation, *, scope: Scope = Scope.USER) -> WriteReceipt:
        directory = self._guard_write(scope)
        text, kinds = redact(encode_entry(entry))
        if len(text.encode()) > LIMITS.memory_entry_bytes_max:
            raise MemoryEntryTooLarge(
                MemoryStage.ENCODE, f"entry is {len(text.encode())} bytes; cap {LIMITS.memory_entry_bytes_max}")
        path = directory / entry.id.filename
        with self.repo.locked():
            actual = self.repo.last_commit(path) if path.exists() else None
            match expect:
                case ExpectAbsent() if path.exists():
                    raise MemoryConflict(MemoryStage.COMMIT, f"{path.name} already exists",
                                         expected=None, actual=str(actual) if actual else None)
                case ExpectCommit(commit) if actual != commit:
                    raise MemoryConflict(MemoryStage.COMMIT, f"{path.name} changed since {commit}",
                                         expected=str(commit), actual=str(actual) if actual else None)
            directory.mkdir(parents=True, exist_ok=True)
            if scope is Scope.USER:
                note(self.home, path.read_bytes() if path.exists() else None, text.encode())
            _atomic_write_text(path, text)
            where = self.store.value if self.folder is None else f"{self.store.value}/{self.folder.value}"
            message = f"{where}: {'record' if isinstance(expect, ExpectAbsent) else 'revise'} {entry.id}"
            commit = self.repo.commit((path,), message)
        return WriteReceipt(self.store, entry.id, scope, path, commit, kinds)


def open_store(
    home: MemoryHome, store: str, *, owner: str, sink: ReadSink | None = None, folder: str | None = None,
) -> MemoryStore:
    return MemoryStore(home, StoreName(store), owner, sink, None if folder is None else StoreName(folder))
