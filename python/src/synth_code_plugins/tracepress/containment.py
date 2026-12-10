"""Symlink-safe (``O_NOFOLLOW``) path containment and deterministic trace discovery."""

from __future__ import annotations

import errno
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .contracts import (
    DEFAULT_LIMITS,
    AnalysisLimits,
    TracePressError,
    TracePressErrorCode,
)

__all__ = (
    "DiscoveredTarget",
    "discover_targets",
    "open_contained_file",
    "resolve_root",
)

_SKIP_DIR_NAMES = frozenset({"__pycache__", ".git", ".venv", "node_modules"})
_SKIP_GENERIC_JSON = frozenset({"manifest.json", "config.json"})
_TRACE_SUFFIXES = (".jsonl", ".ndjson", ".json")


@dataclass(frozen=True, slots=True)
class DiscoveredTarget:
    """One deterministically resolved target entry beneath the analysis scope root."""

    rel_path: str
    trial_id: str | None = None
    grader_evidence_ref: str | None = None
    missing: bool = False


def resolve_root(root_dir: Path) -> tuple[Path, Path]:
    """Validate ``root_dir`` exists as a directory and return ``(absolute, resolved)``."""
    try:
        resolved = root_dir.resolve(strict=True)
    except OSError as exc:
        raise TracePressError(
            TracePressErrorCode.FILE_NOT_FOUND, str(root_dir), f"root_dir unavailable: {exc}"
        ) from exc
    if not resolved.is_dir():
        raise TracePressError(
            TracePressErrorCode.INVALID_SCOPE, str(root_dir), "root_dir must be a directory"
        )
    return root_dir.absolute(), resolved


def _relative_parts(root_abs: Path, root_resolved: Path, target: Path | str) -> tuple[str, ...]:
    raw_str = str(target)
    if not raw_str or "\x00" in raw_str:
        raise TracePressError(
            TracePressErrorCode.PATH_OUTSIDE_ROOT, repr(raw_str), "empty or NUL byte in path"
        )
    candidate = Path(raw_str)
    if candidate.is_absolute():
        rel: Path | None = None
        for base in (root_abs, root_resolved):
            if candidate.is_relative_to(base):
                rel = candidate.relative_to(base)
                break
        if rel is None:
            raise TracePressError(
                TracePressErrorCode.PATH_OUTSIDE_ROOT,
                raw_str,
                f"path escapes scope root {root_resolved}",
            )
    else:
        rel = candidate
    parts = rel.parts
    if parts == (".",):
        return ()
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise TracePressError(
            TracePressErrorCode.PATH_OUTSIDE_ROOT,
            raw_str,
            "relative traversal segments ('..') are forbidden",
        )
    return parts


def _errno_to_error(exc: OSError, subject: str) -> TracePressError:
    if exc.errno in (errno.ELOOP, errno.EMLINK):
        return TracePressError(
            TracePressErrorCode.SYMLINK_REFUSED, subject, "symlink traversal refused (O_NOFOLLOW)"
        )
    if exc.errno == errno.ENOENT:
        return TracePressError(TracePressErrorCode.FILE_NOT_FOUND, subject, "path not found")
    if exc.errno == errno.ENOTDIR:
        return TracePressError(
            TracePressErrorCode.NOT_REGULAR_FILE, subject, "intermediate segment is not a directory"
        )
    return TracePressError(TracePressErrorCode.INVALID_SCOPE, subject, f"cannot open path: {exc}")


def _open_dir_parts(root_resolved: Path, parts: tuple[str, ...], subject: str) -> int:
    dir_fd = os.open(root_resolved, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
    except OSError as exc:
        os.close(dir_fd)
        raise _errno_to_error(exc, subject) from exc
    return dir_fd


def open_contained_file(root_dir: Path, target: Path | str) -> tuple[Any, os.stat_result, str]:
    """Open a regular file inside ``root_dir`` with ``O_NOFOLLOW`` on every component."""
    root_abs, root_resolved = resolve_root(root_dir)
    parts = _relative_parts(root_abs, root_resolved, target)
    if not parts:
        raise TracePressError(
            TracePressErrorCode.NOT_REGULAR_FILE, str(target), "target resolves to scope root dir"
        )
    rel_posix = "/".join(parts)
    dir_fd = _open_dir_parts(root_resolved, parts[:-1], rel_posix)
    try:
        file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError as exc:
        raise _errno_to_error(exc, rel_posix) from exc
    finally:
        os.close(dir_fd)
    stream = os.fdopen(file_fd, "rb")
    try:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise TracePressError(
                TracePressErrorCode.NOT_REGULAR_FILE, rel_posix, "target must be a regular file"
            )
    except BaseException:
        stream.close()
        raise
    return stream, st, rel_posix


def _list_dir_entries(root_resolved: Path, parts: tuple[str, ...]) -> list[tuple[str, bool, bool]]:
    subject = "/".join(parts) or "."
    dir_fd = _open_dir_parts(root_resolved, parts, subject)
    rows: list[tuple[str, bool, bool]] = []
    try:
        with os.scandir(dir_fd) as entries:
            for entry in entries:
                if entry.is_symlink():
                    raise TracePressError(
                        TracePressErrorCode.SYMLINK_REFUSED,
                        f"{subject}/{entry.name}",
                        "symlink entry inside trace directory refused",
                    )
                rows.append(
                    (
                        entry.name,
                        entry.is_dir(follow_symlinks=False),
                        entry.is_file(follow_symlinks=False),
                    )
                )
    finally:
        os.close(dir_fd)
    rows.sort(key=lambda item: item[0])
    return rows


def _collect_harbor_trial(
    root_resolved: Path, trial_parts: tuple[str, ...], trial_id: str, add: Any
) -> None:
    entries = _list_dir_entries(root_resolved, trial_parts)
    names = {name for name, _, is_file in entries if is_file}
    dirs = {name for name, is_dir, _ in entries if is_dir}
    prefix = "/".join(trial_parts)
    grader_ref = f"{prefix}/result.json" if "result.json" in names else None
    if grader_ref is not None:
        add(DiscoveredTarget(grader_ref, trial_id=trial_id, grader_evidence_ref=grader_ref))
    candidates = ("trajectory.json", "trajectory.jsonl", "trajectory.ndjson")
    for candidate in candidates:
        if candidate in names:
            add(DiscoveredTarget(f"{prefix}/{candidate}", trial_id=trial_id, grader_evidence_ref=grader_ref))
    if "agent" in dirs:
        agent_entries = _list_dir_entries(root_resolved, (*trial_parts, "agent"))
        agent_files = {name for name, _, is_file in agent_entries if is_file}
        for candidate in candidates:
            if candidate in agent_files:
                add(
                    DiscoveredTarget(
                        f"{prefix}/agent/{candidate}",
                        trial_id=trial_id,
                        grader_evidence_ref=grader_ref,
                    )
                )


def discover_targets(
    root_dir: Path,
    targets: tuple[Path, ...],
    *,
    limits: AnalysisLimits = DEFAULT_LIMITS,
) -> tuple[DiscoveredTarget, ...]:
    """Expand file/directory targets beneath ``root_dir`` deterministically without symlinks."""
    root_abs, root_resolved = resolve_root(root_dir)
    discovered: list[DiscoveredTarget] = []
    seen: set[str] = set()

    def _add(item: DiscoveredTarget) -> None:
        if item.rel_path in seen:
            return
        if len(discovered) >= limits.max_files:
            raise TracePressError(
                TracePressErrorCode.TOO_MANY_FILES,
                item.rel_path,
                f"discovered traces exceed max_files={limits.max_files}",
            )
        seen.add(item.rel_path)
        discovered.append(item)

    def _walk_dir(parts: tuple[str, ...]) -> None:
        entries = _list_dir_entries(root_resolved, parts)
        names = {name for name, _, _ in entries}
        dirs = [name for name, is_dir, _ in entries if is_dir and name not in _SKIP_DIR_NAMES]
        files = [name for name, _, is_file in entries if is_file]
        prefix = f"{'/'.join(parts)}/" if parts else ""
        if "manifest.json" in names and ("traces" in dirs or "facts" in dirs):
            if "traces" in dirs:
                for name, _, is_file in _list_dir_entries(root_resolved, (*parts, "traces")):
                    if is_file and name.endswith(".atif.json"):
                        _add(DiscoveredTarget(f"{prefix}traces/{name}"))
            if "facts" in dirs:
                for name, _, is_file in _list_dir_entries(root_resolved, (*parts, "facts")):
                    if is_file and name == "timeline.jsonl":
                        _add(DiscoveredTarget(f"{prefix}facts/{name}"))
            return
        if "result.json" in names and dirs:
            _add(DiscoveredTarget(f"{prefix}result.json"))
            for trial in dirs:
                _collect_harbor_trial(root_resolved, (*parts, trial), trial, _add)
            return
        for name in files:
            if name.endswith(_TRACE_SUFFIXES) and name not in _SKIP_GENERIC_JSON:
                _add(DiscoveredTarget(f"{prefix}{name}"))
        for sub in dirs:
            _walk_dir((*parts, sub))

    for target in targets:
        parts = _relative_parts(root_abs, root_resolved, target)
        if not parts:
            _walk_dir(())
            continue
        rel_posix = "/".join(parts)
        parent_fd = _open_dir_parts(root_resolved, parts[:-1], rel_posix)
        try:
            st = os.lstat(parts[-1], dir_fd=parent_fd)
        except FileNotFoundError:
            _add(DiscoveredTarget(rel_posix, missing=True))
            continue
        except OSError as exc:
            raise _errno_to_error(exc, rel_posix) from exc
        finally:
            os.close(parent_fd)
        if stat.S_ISLNK(st.st_mode):
            raise TracePressError(TracePressErrorCode.SYMLINK_REFUSED, rel_posix, "symlink refused")
        if stat.S_ISDIR(st.st_mode):
            _walk_dir(parts)
        elif stat.S_ISREG(st.st_mode):
            _add(DiscoveredTarget(rel_posix))
        else:
            raise TracePressError(TracePressErrorCode.NOT_REGULAR_FILE, rel_posix, "not regular file")
    discovered.sort(key=lambda item: item.rel_path)
    return tuple(discovered)
