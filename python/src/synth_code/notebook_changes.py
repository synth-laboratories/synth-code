"""An explicit, read-only comparison of one saved file against its local Git blob."""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import stat
from pathlib import Path

from .limits import LIMITS
from .notebook_review import _MAX_TEXT_BYTES, _native_read
from .project_git import GitRead, GitRefused, GitStage, ProjectRepository, opened

__all__ = ("compare",)

_ID = re.compile(rb"[a-f0-9]{40}(?:[a-f0-9]{24})?")
_LIMIT_LINES = LIMITS.notebook_changes_limit_lines
_GIT_SECONDS = LIMITS.notebook_git_object_seconds
_GIT_NO_SYMLINK_PATHS = (
    "objects",
    "objects/info",
    "objects/pack",
    "refs",
    "HEAD",
    "packed-refs",
    "config",
)


def _validate_git_dir(root: Path) -> Path:
    git = root / ".git"
    try:
        info = git.lstat()
    except OSError as exc:
        raise ValueError("no_local_git_history") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("no_local_git_history")
    if os.path.lexists(git / "commondir") or os.path.lexists(git / "objects" / "info" / "alternates"):
        raise ValueError("unsafe_git_repository")
    for rel in _GIT_NO_SYMLINK_PATHS:
        candidate = git / rel
        if os.path.lexists(candidate) and candidate.is_symlink():
            raise ValueError("unsafe_git_repository")
    return git


def _git(repository: ProjectRepository, command: GitRead, *args: str) -> bytes:
    reply = repository.read(command, *args, seconds=_GIT_SECONDS, bytes_max=_MAX_TEXT_BYTES)
    if reply.status or reply.truncated:
        raise ValueError("git_object_unavailable")
    return reply.output


def _committed(root: Path, path: str) -> tuple[str, str | None, str]:
    """The commit at HEAD, and the blob and text of ``path`` in it (None and "" when absent)."""
    with opened(root) as repository:
        commit = _git(repository, GitRead.HEAD_COMMIT).strip()
        if not _ID.fullmatch(commit):
            raise ValueError("invalid_commit")
        record = _git(repository, GitRead.TREE_ENTRY, commit.decode(), "--", path)
        if not record:
            return commit.decode(), None, ""
        header, separator, name = record.partition(b"\t")
        if not separator or name != path.encode() + b"\0":
            raise ValueError("unsupported_git_path")
        mode, kind, oid = header.split()
        if mode not in (b"100644", b"100755") or kind != b"blob" or not _ID.fullmatch(oid):
            raise ValueError("unsupported_git_object")
        blob = oid.decode()
        size = _git(repository, GitRead.OBJECT_SIZE, blob).strip()
        if not size.isdigit() or not 0 <= int(size) <= _MAX_TEXT_BYTES:
            raise ValueError("git_blob_too_large")
        raw = _git(repository, GitRead.BLOB, blob)
    if len(raw) != int(size) or b"\0" in raw:
        raise ValueError("invalid_git_blob")
    return commit.decode(), blob, raw.decode()


def compare(root: Path, path: str) -> dict:
    canonical_root = root.resolve(strict=True)
    current = _native_read(canonical_root, path)["text"]
    _validate_git_dir(canonical_root)
    try:
        commit, blob, previous = _committed(canonical_root, path)
    except GitRefused as refused:
        unsafe = refused.stage in (GitStage.LOCATE, GitStage.SETTINGS)
        raise ValueError("unsafe_git_repository" if unsafe else "git_unavailable") from refused
    left, right = [value.splitlines(keepends=True) for value in (previous, current)]
    if max(len(left), len(right)) > _LIMIT_LINES:
        raise ValueError("file_too_long_for_review")
    diff = difflib.unified_diff(
        left, right, fromfile="HEAD/" + path if blob else "/dev/null", tofile=path, n=3
    )
    return {
        "status": "untracked" if not blob else "modified" if previous != current else "unchanged",
        "commit": commit,
        "path": path,
        "base": blob,
        "digest": hashlib.sha256(current.encode()).hexdigest(),
        "lines": [line.removesuffix("\n") for line in diff],
    }
