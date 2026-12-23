"""Stage and verify the canonical Harbor task used by the paid AR launcher."""

from __future__ import annotations

import errno
import os
import re
import shutil
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from time import monotonic

__all__ = [
    "HarborBindingError",
    "stage_harbor_workspace",
    "verify_harbor_workspace",
]

_TASK = "craftax-classic-rust-policy-v1"
_CANONICAL_COMMIT = "011c000f266598affc68dea700883bb1aa992681"
_CANONICAL_SHA256 = "0667f65966c7eaecb843f01e633328753353d014867cdc0b698f1e6f75edf7ef"
_INPUTS = frozenset({"instruction.md", "task.toml", "environment", "tests"})
_MAX_DEPTH = 16
_MAX_ENTRIES = 2048
_MAX_BYTES = 32 * 1024 * 1024
_MAX_SECONDS = 5
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_WORKSPACE = re.compile(rf"harbor/([a-f0-9]{{64}})/{_TASK}", re.ASCII)


class HarborBindingError(ValueError):
    """A refusal before the Harbor task or its builder can execute."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@contextmanager
def _directory(path: str | Path, *, parent: int | None = None) -> Iterator[int]:
    descriptor = os.open(path, _DIRECTORY_FLAGS, dir_fd=parent)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _changed() -> HarborBindingError:
    return HarborBindingError(
        "hillclimb_harbor_task_changed", "Harbor task bytes or layout changed"
    )


def _identity(metadata: os.stat_result) -> tuple[int, ...]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_mode,
        metadata.st_nlink,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _inventory(directory: int, *, source: bool) -> list[str]:
    if source:
        # Never enumerate or read solution, results, or adjacent checkout inputs.
        return sorted(_INPUTS)
    with os.scandir(directory) as entries:
        names = []
        for entry in entries:
            if len(names) >= _MAX_ENTRIES:
                raise HarborBindingError(
                    "hillclimb_harbor_task_too_large",
                    "Harbor task exceeds its entry limit",
                )
            names.append(entry.name)
    return sorted(names)


def _copy_file(
    directory: int, name: str, metadata: os.stat_result, destination: int | None
) -> bytes:
    with os.fdopen(os.open(name, _FILE_FLAGS, dir_fd=directory), "rb") as stream:
        if _identity(os.fstat(stream.fileno())) != _identity(metadata):
            raise _changed()
        data = stream.read(metadata.st_size)
        if (
            len(data) != metadata.st_size
            or stream.read(1)
            or _identity(os.fstat(stream.fileno())) != _identity(metadata)
        ):
            raise _changed()
        if destination is not None:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            mode = 0o755 if metadata.st_mode & 0o111 else 0o644
            with os.fdopen(
                os.open(name, flags, mode, dir_fd=destination), "wb"
            ) as staged:
                staged.write(data)
                os.fchmod(staged.fileno(), mode)
    return sha256(data).digest()


def _snapshot(
    root: int, *, source: bool = False, destination: int | None = None
) -> str:
    digest = sha256(b"synth-code:harbor-task:v1\0")
    entries_seen = 0
    bytes_seen = 0
    deadline = monotonic() + _MAX_SECONDS

    def visit(directory: int, relative: tuple[str, ...], target: int | None) -> None:
        nonlocal entries_seen, bytes_seen
        before = _identity(os.fstat(directory))
        names = _inventory(directory, source=source and not relative)
        if not relative and set(names) != _INPUTS:
            raise _changed()
        for name in names:
            path = (*relative, name)
            entries_seen += 1
            if (
                entries_seen > _MAX_ENTRIES
                or len(path) > _MAX_DEPTH
                or monotonic() >= deadline
            ):
                raise HarborBindingError(
                    "hillclimb_harbor_task_too_large",
                    "Harbor task exceeds its scan limits",
                )
            encoded = "/".join(path).encode("utf-8")
            digest.update(len(encoded).to_bytes(4, "big"))
            digest.update(encoded)
            metadata = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISDIR(metadata.st_mode):
                digest.update(b"D")
                with _directory(name, parent=directory) as child:
                    if _identity(os.fstat(child)) != _identity(metadata):
                        raise _changed()
                    if target is None:
                        visit(child, path, None)
                    else:
                        os.mkdir(name, dir_fd=target)
                        with _directory(name, parent=target) as new_child:
                            visit(child, path, new_child)
            elif stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1:
                executable = bool(metadata.st_mode & 0o111)
                if not source and stat.S_IMODE(metadata.st_mode) != (
                    0o755 if executable else 0o644
                ):
                    raise _changed()
                digest.update(b"X" if executable else b"F")
                bytes_seen += metadata.st_size
                if bytes_seen > _MAX_BYTES:
                    raise HarborBindingError(
                        "hillclimb_harbor_task_too_large",
                        "Harbor task exceeds its byte limit",
                    )
                digest.update(_copy_file(directory, name, metadata, target))
            else:
                raise HarborBindingError(
                    "hillclimb_harbor_task_unsafe",
                    "Harbor task contains a link or special file",
                )
        if before != _identity(os.fstat(directory)):
            raise _changed()

    visit(root, (), destination)
    return digest.hexdigest()


def _verify_digest(state: Path, digest: str) -> None:
    try:
        with (
            _directory(state) as scope,
            _directory("harbor", parent=scope) as store,
            _directory(digest, parent=store) as parent,
            _directory(_TASK, parent=parent) as task,
        ):
            snapshot = _snapshot(task)
    except OSError as error:
        raise HarborBindingError(
            "hillclimb_harbor_task_unavailable",
            "Stage the canonical Harbor task in this pack scope",
        ) from error
    if snapshot != digest:
        raise _changed()


def verify_harbor_workspace(state: Path, target: Mapping[str, object]) -> Path:
    """Verify the approved target address and the entire private task snapshot."""
    workspace = target.get("workspace")
    match = _WORKSPACE.fullmatch(workspace) if isinstance(workspace, str) else None
    if target.get("kind") != "harbor" or match is None or match[1] != _CANONICAL_SHA256:
        raise HarborBindingError(
            "hillclimb_harbor_task_unapproved",
            "AR requires the canonical content-addressed Craftax Harbor workspace",
        )
    _verify_digest(state, match[1])
    return state / workspace


def stage_harbor_workspace(source: Path, state: Path) -> str:
    """Stage only the canonical task bytes from an operator-selected checkout."""
    if source.name != _TASK:
        raise HarborBindingError(
            "hillclimb_harbor_task_unapproved", f"Select the {_TASK} task directory"
        )
    try:
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _directory(state) as scope:
            try:
                os.mkdir("harbor", mode=0o700, dir_fd=scope)
            except FileExistsError:
                pass
            with _directory("harbor", parent=scope) as store:
                actual = _stage_task(source, state, store)
        workspace = f"harbor/{actual}/{_TASK}"
        verify_harbor_workspace(state, {"kind": "harbor", "workspace": workspace})
    except OSError as error:
        raise HarborBindingError(
            "hillclimb_harbor_task_unavailable",
            "Could not stage the canonical Harbor task",
        ) from error
    return workspace


def _stage_task(source: Path, state: Path, store: int) -> str:
    stage = ".stage-" + token_hex(16)
    os.mkdir(stage, mode=0o700, dir_fd=store)
    try:
        with (
            _directory(stage, parent=store) as temporary,
            _directory(source) as source_root,
        ):
            os.mkdir(_TASK, dir_fd=temporary)
            with _directory(_TASK, parent=temporary) as target:
                actual = _snapshot(source_root, source=True, destination=target)
        if actual != _CANONICAL_SHA256:
            raise HarborBindingError(
                "hillclimb_harbor_task_unapproved",
                f"Task inputs must match Cybernetics commit {_CANONICAL_COMMIT}",
            )
        try:
            os.rename(stage, actual, src_dir_fd=store, dst_dir_fd=store)
        except OSError as error:
            if error.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                raise
            # A concurrent stage may have published the same address first.
            _verify_digest(state, actual)
        return actual
    finally:
        shutil.rmtree(stage, dir_fd=store, onexc=_cleanup_stage)


def _cleanup_stage(_operation: object, _path: str, error: BaseException) -> None:
    if not isinstance(error, FileNotFoundError):
        raise error
