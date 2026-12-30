"""A disposable index of one bounded, already-authorized neighborhood selection."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import secrets
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from . import notebook_neighborhood
from .notebook_lock import let_go
from .notebook_project import NotebookProject
from .research_index import Assertion, IndexRecord, IndexSnapshot, IndexUnavailable, ResearchIndex, _legacy_generation

__all__ = ("selection_index",)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


_UNVERIFIED = "Legacy postings left in place. Verify the original private store, grant and selection before retrying."
_RETIRING_INTERRUPTED = (
    "Previous retirement was interrupted. Inspect and recover private .retiring-* entries before retrying."
)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _reject_leftover_retiring(dir_fd: int) -> None:
    """Fail closed when an interrupted retirement left private .retiring-* directories behind."""
    if any(entry.startswith(".retiring-") for entry in os.listdir(dir_fd)):
        raise IndexUnavailable(_RETIRING_INTERRUPTED)


def _directory(
    stack: ExitStack | None, name: Path | str, *, parent: int | None = None, private: bool = True
) -> int:
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & (0o077 if private else 0o022):
            raise IndexUnavailable(_UNVERIFIED)
    except BaseException:
        os.close(fd)
        raise
    if stack is not None:
        stack.callback(os.close, fd)
    return fd


@contextmanager
def _claimed(
    parent: int, name: str, expected: os.stat_result, data: bytes, *, private: str | None = None,
) -> Iterator[None]:
    """Move the named entry aside. Remove it only if it matches the open file."""
    private = private or ".retiring-" + secrets.token_hex(16)
    os.mkdir(private, 0o700, dir_fd=parent)
    retained = False
    try:
        with ExitStack() as stack:
            folder = _directory(stack, private, parent=parent)
            os.rename(name, "item", src_dir_fd=parent, dst_dir_fd=folder)
            retained = True
            try:
                # Rename can change ctime. Compare the still-open original's
                # identity and verified contents instead of trusting its name.
                info = os.stat("item", dir_fd=folder, follow_symlinks=False)
                if (
                    not os.path.samestat(expected, info)
                    or info.st_nlink != 1
                    or info.st_uid != expected.st_uid
                    or info.st_mode != expected.st_mode
                    or info.st_size != len(data)
                ):
                    raise IndexUnavailable(_UNVERIFIED)
                fd = os.open("item", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
                with os.fdopen(fd, "rb") as stream:
                    if not os.path.samestat(info, os.fstat(fd)) or stream.read(len(data) + 1) != data:
                        raise IndexUnavailable(_UNVERIFIED)
                yield
                current = os.stat("item", dir_fd=folder, follow_symlinks=False)
                if not os.path.samestat(info, current) or current.st_ctime_ns != info.st_ctime_ns:
                    raise IndexUnavailable(_UNVERIFIED)
                os.unlink("item", dir_fd=folder)
                retained = False
            except BaseException:
                # Never overwrite a second arrival. Preserve both for recovery.
                try:
                    os.link("item", name, src_dir_fd=folder, dst_dir_fd=parent, follow_symlinks=False)
                    os.unlink("item", dir_fd=folder)
                    retained = False
                except OSError as error:
                    raise IndexUnavailable("Retirement stopped. Preserve private .retiring-* entries for recovery.") from error
                raise
    finally:
        rmdir_error: OSError | None = None
        if not retained:
            try:
                os.rmdir(private, dir_fd=parent)
            except FileNotFoundError:
                pass
            except OSError as error:
                rmdir_error = error
        try:
            os.fsync(parent)
        except OSError as error:
            raise IndexUnavailable("Retirement interrupted. Check the private store before retrying.") from error
        if rmdir_error is not None:
            raise IndexUnavailable("Retirement interrupted. Preserve private .retiring-* entries for recovery.") from rmdir_error


class _NotebookIndex(ResearchIndex):
    """Only an explicit rebuild or discard may retire the old on-disk selection."""

    def __init__(
        self, owner: Path, scope: str, authorized: Callable[[], IndexSnapshot], library: Path | None, query: str | None
    ):
        super().__init__(
            owner / "derived-postings",
            scope,
            authorized=authorized,
            library=library,
            persistent=False,
            selected_query=query,
        )
        self._owner = owner
        try:
            self._identity = owner.lstat()
        except FileNotFoundError:
            self._identity = None

    def rebuild(self, *, watermark: int | None = None) -> bool:
        built = super().rebuild(watermark=watermark)
        if built:
            self.discard()
        return built

    def discard(self) -> None:
        # Never call the generic writer here. It creates directories and sweeps
        # pending files, neither of which is appropriate for a legacy store.
        try:
            with ExitStack() as stack:
                if self._identity is None:
                    if self._owner.exists():
                        raise IndexUnavailable(_UNVERIFIED)
                    return
                if not self._owner.is_absolute() or self._owner.resolve(strict=True) != self._owner:
                    raise IndexUnavailable(_UNVERIFIED)
                owner = _directory(stack, self._owner)
                if not os.path.samestat(self._identity, os.fstat(owner)):
                    raise IndexUnavailable(_UNVERIFIED)
                try:
                    root = _directory(stack, "derived-postings", parent=owner, private=False)
                    scope = _directory(None, self._directory.name, parent=root)
                except FileNotFoundError:
                    return
                try:
                    fcntl.flock(scope, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    _reject_leftover_retiring(scope)
                    try:
                        fd = os.open("active", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=scope)
                    except FileNotFoundError:
                        return
                    with os.fdopen(fd, "rb") as stream:
                        info = os.fstat(fd)
                        if (
                            not stat.S_ISREG(info.st_mode)
                            or info.st_uid != os.getuid()
                            or info.st_nlink != 1
                            or info.st_mode & 0o077
                        ):
                            raise IndexUnavailable(_UNVERIFIED)
                        view = self._view()
                        expected = _legacy_generation(view)
                        if info.st_size != len(expected) or stream.read(len(expected) + 1) != expected:
                            raise IndexUnavailable(_UNVERIFIED)
                        self._confirm(view)
                        current = os.stat("active", dir_fd=scope, follow_symlinks=False)
                        if (
                            not os.path.samestat(info, current)
                            or current.st_ctime_ns != info.st_ctime_ns
                            or not os.path.samestat(self._identity, self._owner.lstat())
                            or not os.path.samestat(
                                os.fstat(root), os.stat("derived-postings", dir_fd=owner, follow_symlinks=False)
                            )
                            or not os.path.samestat(
                                os.fstat(scope), os.stat(self._directory.name, dir_fd=root, follow_symlinks=False)
                            )
                        ):
                            raise IndexUnavailable(_UNVERIFIED)
                        with _claimed(scope, "active", info, expected):
                            self._confirm(view)
                finally:
                    let_go(scope)
        except BlockingIOError as error:
            raise IndexUnavailable("Legacy writer busy. Retry after it closes.") from error
        except (OSError, ValueError) as error:
            raise IndexUnavailable(_UNVERIFIED) from error


def selection_index(
    project: NotebookProject, owner: Path, action: str, params: dict[str, Any], *, library: Path | None = None
) -> ResearchIndex:
    """Keep notebook selection, ranking, grant checks and revision fencing authoritative."""
    if action not in ("search", "backlinks", "outgoing"):
        raise ValueError("unsupported index selection")
    request = dict(params)
    project_id = project.read().project_id
    scope = _digest([project_id, action, request])

    def authorized() -> IndexSnapshot:
        selection = notebook_neighborhood.handle(project, owner, action, request)
        if selection["project_id"] != project_id:
            raise PermissionError("notebook changed")
        revision = int(selection["revision"], 16) + 1
        groups: dict[str, list[Assertion]] = {}
        texts: dict[str, str] = {}
        for position, hit in enumerate(selection["hits"]):
            if action == "search":
                source = hit["target"] if "grant_id" in request else hit["block_id"]
            elif "source" in hit:
                source = hit["source"]
            else:
                source = hit["target"]
            assertions = groups.setdefault(source, [])
            texts[source] = hit.get("text", "")
            if action != "search":
                target = request["target"] if action == "backlinks" else hit.get("target")
                if target is None:
                    continue
                citation = json.dumps(hit.get("selector"), separators=(",", ":"))
                identity = hit.get("assertion_id", _digest([selection["revision"], position, hit]))
                assertions.append(Assertion(identity, target, hit.get("reason") or hit.get("kind", ""), citation))
        rows = tuple(
            IndexRecord(key, revision, texts[key], (("revision", selection["revision"]),), tuple(edges))
            for key, edges in groups.items()
        )
        return IndexSnapshot(scope, int(_digest(selection)[:16], 16), rows)

    # A grant can expire or be revoked while this process is gone. No notebook
    # selection, including a staged generation, may outlive its authorized read.
    return _NotebookIndex(owner, scope, authorized, library, request.get("query") if action == "search" else None)
