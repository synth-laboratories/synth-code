"""Project files that evidence points at, read through verified descriptors (SUB-871)."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from .credential_files import project_credential
from .limits import LIMITS
from .notebook_project import ProjectError, _open_root

__all__ = [
    "COPIED_BYTES_MAX",
    "EVIDENCE_DIRECTORY",
    "EvidenceError",
    "EvidenceSources",
    "SourceChanging",
    "SourceFile",
    "SourceMissing",
]

EVIDENCE_DIRECTORY = ".synth-evidence"
# The ledger is one 16 MiB file, so it copies only small files.
COPIED_BYTES_MAX = LIMITS.notebook_evidence_source_copied_bytes_max


class EvidenceError(ValueError):
    """The evidence operation failed without silently replacing its revision."""


class SourceChanging(EvidenceError):
    """The file was written while it was read, so it has no one digest."""


class SourceMissing(EvidenceError):
    """There is no file at the path."""


@dataclass(frozen=True, slots=True)
class SourceFile:
    digest: str
    size: int
    # Absent when the file is too large to copy into the ledger.
    data: bytes | None


@dataclass(frozen=True, slots=True)
class _FileState:
    """A write to the file changes this, so an equal state has an equal digest."""

    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int

    @classmethod
    def of(cls, stream: BinaryIO) -> _FileState:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise EvidenceError("source must be a regular nonlinked file")
        return cls(
            metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns
        )


def _open_part(name: str, flags: int, folder: int) -> int:
    try:
        return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | flags, dir_fd=folder)
    except FileNotFoundError as exc:
        raise SourceMissing("source missing") from exc


# Many claims can cite one checkpoint of several GB. A state names one content of one file on this
# computer, so every reader of this process shares what one of them read.
_LARGE: dict[_FileState, SourceFile] = {}


def _measured(stream: BinaryIO, before: _FileState) -> SourceFile:
    if before.size <= COPIED_BYTES_MAX:
        data = stream.read(before.size + 1)
        file = SourceFile(hashlib.sha256(data).hexdigest(), len(data), data)
    else:
        file = SourceFile(hashlib.file_digest(stream, "sha256").hexdigest(), before.size, None)
    if _FileState.of(stream) != before:
        raise SourceChanging("source changed while it was read")
    if file.data is None:
        _LARGE[before] = file
    return file


class EvidenceSources:
    def __init__(self, root: Path) -> None:
        self._root = root

    def known(self, path: str) -> SourceFile | None:
        """The digest that can be had at once. None for a large file that was not read since it changed."""
        with self._opened(path) as stream:
            state = _FileState.of(stream)
            if state.size > COPIED_BYTES_MAX:
                return _LARGE.get(state)
            return _measured(stream, state)

    def measure(self, path: str) -> SourceFile:
        """Digest a file of any size. Only a small file is held in memory."""
        with self._opened(path) as stream:
            before = _FileState.of(stream)
            return _LARGE[before] if before in _LARGE else _measured(stream, before)

    def read(self, path: str) -> bytes:
        """The content of a file that is parsed, which is never large."""
        data = self.measure(path).data
        if data is None:
            raise EvidenceError("source exceeds evidence size limit")
        return data

    @contextmanager
    def _opened(self, path: str) -> Iterator[BinaryIO]:
        parts = path.split("/")
        if (
            len(parts) > 32
            or "\\" in path
            or ":" in path
            or "\x00" in path
            or any(part in {"", ".", "..", ".synth-notebook", EVIDENCE_DIRECTORY} for part in parts)
        ):
            raise EvidenceError("invalid source path")
        if project_credential(self._root, path) is not None:
            raise EvidenceError("evidence never cites a credential file")
        try:
            with _open_root(self._root) as root:
                descriptor = os.dup(root)
                try:
                    for part in parts[:-1]:
                        child = _open_part(part, os.O_DIRECTORY, descriptor)
                        os.close(descriptor)
                        descriptor = child
                    file_descriptor = _open_part(parts[-1], os.O_NONBLOCK, descriptor)
                    with os.fdopen(file_descriptor, "rb") as stream:
                        yield stream
                finally:
                    os.close(descriptor)
        except (OSError, ProjectError) as exc:
            raise EvidenceError("source unavailable") from exc
