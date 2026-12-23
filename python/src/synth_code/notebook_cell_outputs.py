"""Files a finished notebook cell leaves behind: bounds, collection and private storage.

A cell writes into a private directory that disappears with its run. Collection
keeps the bytes of regular files in the owner's journal, addressed by digest, and
names every entry it would not keep.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from .limits import LIMITS

__all__ = (
    "NO_OUTPUTS",
    "OUTPUT_BOUNDS",
    "CollectedOutputs",
    "OutputBounds",
    "OutputError",
    "OutputErrorCode",
    "OutputFile",
    "OutputRefusal",
    "RefusedOutput",
    "check_usage",
    "collect_outputs",
    "read_output",
)

_STORE = "cell-outputs"
_COPY_BYTES = 1024 * 1024
_NAME_CHARACTERS_MAX = LIMITS.notebook_cell_outputs_name_characters_max
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@dataclass(frozen=True, slots=True)
class OutputBounds:
    entries_max: int
    bytes_max: int
    depth_max: int
    scratch_entries_max: int
    scratch_bytes_max: int


OUTPUT_BOUNDS = OutputBounds(
    entries_max=256,
    bytes_max=256 * 1024 * 1024,
    depth_max=8,
    scratch_entries_max=20_000,
    scratch_bytes_max=1024 * 1024 * 1024,
)


class OutputErrorCode(StrEnum):
    TOO_MANY_ENTRIES = "output_too_many_entries"
    TOO_MANY_BYTES = "output_too_many_bytes"
    SCRATCH_ENTRIES = "scratch_too_many_entries"
    SCRATCH_BYTES = "scratch_too_many_bytes"
    CHANGED = "output_changed_during_collection"
    UNREADABLE = "output_directory_unreadable"
    STORE_UNSAFE = "output_store_unsafe"
    STORE_WRITE = "output_store_write_failed"
    STORE_MISSING = "output_bytes_missing"
    STORE_CORRUPT = "output_bytes_corrupt"


_BOUNDS_CODES = frozenset({
    OutputErrorCode.TOO_MANY_ENTRIES, OutputErrorCode.TOO_MANY_BYTES,
    OutputErrorCode.SCRATCH_ENTRIES, OutputErrorCode.SCRATCH_BYTES,
})


class OutputError(ValueError):
    """Typed failure of the collector or its private store."""

    def __init__(self, code: OutputErrorCode, detail: str) -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code}: {detail}")

    @property
    def exceeds_bound(self) -> bool:
        return self.code in _BOUNDS_CODES


class OutputRefusal(StrEnum):
    """Why one entry of the output directory was not kept."""

    SYMLINK = "symlink"
    HARD_LINK = "hard_link"
    NOT_REGULAR = "not_regular"
    UNREADABLE = "unreadable"
    UNSAFE_NAME = "unsafe_name"
    TOO_DEEP = "too_deep"


@dataclass(frozen=True, slots=True)
class OutputFile:
    name: str
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class RefusedOutput:
    name: str
    reason: OutputRefusal


@dataclass(frozen=True, slots=True)
class CollectedOutputs:
    files: tuple[OutputFile, ...] = ()
    refused: tuple[RefusedOutput, ...] = ()


NO_OUTPUTS = CollectedOutputs()


@dataclass(frozen=True, slots=True)
class _Entry:
    name: str
    parent: int
    leaf: str
    info: os.stat_result


def _printable(name: str) -> str:
    return "".join(c if c.isprintable() else "?" for c in name.encode("utf-8", "replace").decode())[
        :_NAME_CHARACTERS_MAX
    ]


def _usage(directory: Path, entries_max: int, bytes_max: int) -> tuple[int, int]:
    """Count entries and bytes, stopping as soon as either bound is passed."""
    entries = total = 0
    pending = [directory]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as listing:
                for entry in listing:
                    # A running cell may remove what was just listed; it then holds no bytes.
                    with contextlib.suppress(FileNotFoundError):
                        info = entry.stat(follow_symlinks=False)
                        entries += 1
                        if stat.S_ISREG(info.st_mode):
                            total += info.st_size
                        elif stat.S_ISDIR(info.st_mode):
                            pending.append(Path(entry.path))
                    if entries > entries_max or total > bytes_max:
                        return entries, total
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise OutputError(
                OutputErrorCode.UNREADABLE, f"cannot measure written files, errno {exc.errno}"
            ) from exc
    return entries, total


def check_usage(outputs: Path, scratch: Path, bounds: OutputBounds = OUTPUT_BOUNDS) -> None:
    """Raise as soon as a running or finished cell has written more than its bounds."""
    entries, total = _usage(outputs, bounds.entries_max, bounds.bytes_max)
    if entries > bounds.entries_max:
        raise OutputError(OutputErrorCode.TOO_MANY_ENTRIES, f"more than {bounds.entries_max} output entries")
    if total > bounds.bytes_max:
        raise OutputError(OutputErrorCode.TOO_MANY_BYTES, f"more than {bounds.bytes_max} output bytes")
    entries, total = _usage(scratch, bounds.scratch_entries_max, bounds.scratch_bytes_max)
    if entries > bounds.scratch_entries_max:
        raise OutputError(
            OutputErrorCode.SCRATCH_ENTRIES, f"more than {bounds.scratch_entries_max} scratch entries"
        )
    if total > bounds.scratch_bytes_max:
        raise OutputError(OutputErrorCode.SCRATCH_BYTES, f"more than {bounds.scratch_bytes_max} scratch bytes")


def _entries(directory: int, prefix: str, depth: int, bounds: OutputBounds) -> Iterator[_Entry | RefusedOutput]:
    """Yield regular files with their open parent directory, and refusals for the rest."""
    for leaf in sorted(os.listdir(directory)):
        name = prefix + leaf
        info = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
        if len(name) > _NAME_CHARACTERS_MAX or _printable(name) != name or "\\" in name:
            yield RefusedOutput(_printable(name), OutputRefusal.UNSAFE_NAME)
        elif stat.S_ISLNK(info.st_mode):
            yield RefusedOutput(name, OutputRefusal.SYMLINK)
        elif stat.S_ISDIR(info.st_mode):
            if depth >= bounds.depth_max:
                yield RefusedOutput(name, OutputRefusal.TOO_DEEP)
                continue
            child = os.open(leaf, _DIRECTORY_FLAGS, dir_fd=directory)
            try:
                yield from _entries(child, name + "/", depth + 1, bounds)
            finally:
                os.close(child)
        elif not stat.S_ISREG(info.st_mode):
            yield RefusedOutput(name, OutputRefusal.NOT_REGULAR)
        elif info.st_nlink != 1:
            yield RefusedOutput(name, OutputRefusal.HARD_LINK)
        else:
            yield _Entry(name, directory, leaf, info)


def _store(owner: Path, *, create: bool) -> int:
    """Open the private output store by descriptor."""
    path = owner / _STORE
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir(path, 0o700)
    try:
        descriptor = os.open(path, _DIRECTORY_FLAGS)
    except FileNotFoundError as exc:
        raise OutputError(OutputErrorCode.STORE_MISSING, "private output store missing") from exc
    except OSError as exc:
        raise OutputError(OutputErrorCode.STORE_UNSAFE, "private output store unavailable") from exc
    info = os.fstat(descriptor)
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(descriptor)
        raise OutputError(OutputErrorCode.STORE_UNSAFE, "private output store requires mode 0700")
    return descriptor


def _keep(entry: _Entry, source: int, store: int) -> OutputFile:
    """Copy one file into the store under its digest."""
    temporary = f".incoming-{uuid4().hex}"
    digest, copied = hashlib.sha256(), 0
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(source, "rb") as stream:
        target = os.open(temporary, flags, 0o600, dir_fd=store)
        try:
            with os.fdopen(target, "wb") as sink:
                while chunk := stream.read(_COPY_BYTES):
                    copied += len(chunk)
                    digest.update(chunk)
                    sink.write(chunk)
                sink.flush()
                os.fsync(sink.fileno())
            if copied != entry.info.st_size:
                raise OutputError(OutputErrorCode.CHANGED, "output size changed during collection")
            os.replace(temporary, digest.hexdigest(), src_dir_fd=store, dst_dir_fd=store)
        except BaseException:
            os.unlink(temporary, dir_fd=store)
            raise
    return OutputFile(entry.name, copied, digest.hexdigest())


def collect_outputs(
    outputs: Path, scratch: Path, owner: Path, bounds: OutputBounds = OUTPUT_BOUNDS
) -> CollectedOutputs:
    """Keep a finished cell's regular files. The cell's process must have ended."""
    check_usage(outputs, scratch, bounds)
    files: list[OutputFile] = []
    refused: list[RefusedOutput] = []
    try:
        directory = os.open(outputs, _DIRECTORY_FLAGS)
    except OSError as exc:
        raise OutputError(OutputErrorCode.UNREADABLE, f"errno {exc.errno}") from exc
    try:
        store = _store(owner, create=True)
        try:
            for entry in _entries(directory, "", 1, bounds):
                if isinstance(entry, RefusedOutput):
                    refused.append(entry)
                    continue
                try:
                    source = os.open(
                        entry.leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=entry.parent
                    )
                except PermissionError:
                    refused.append(RefusedOutput(entry.name, OutputRefusal.UNREADABLE))
                    continue
                files.append(_keep(entry, source, store))
            os.fsync(store)
        finally:
            os.close(store)
    except OSError as exc:
        raise OutputError(OutputErrorCode.STORE_WRITE, f"errno {exc.errno}") from exc
    finally:
        os.close(directory)
    return CollectedOutputs(tuple(files), tuple(refused))


def read_output(owner: Path, output: OutputFile) -> bytes:
    """Return retained bytes only when they still match their recorded digest."""
    store = _store(owner, create=False)
    try:
        descriptor = os.open(output.sha256, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=store)
    except FileNotFoundError as exc:
        raise OutputError(OutputErrorCode.STORE_MISSING, "retained output bytes missing") from exc
    finally:
        os.close(store)
    with os.fdopen(descriptor, "rb") as stream:
        data = stream.read(output.size + 1)
    if len(data) != output.size or hashlib.sha256(data).hexdigest() != output.sha256:
        raise OutputError(OutputErrorCode.STORE_CORRUPT, "retained output bytes changed")
    return data
