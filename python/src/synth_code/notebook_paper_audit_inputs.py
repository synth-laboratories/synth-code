"""What the paper audit reads beside the TeX: experiment runs and Lean names. Nothing unread stays unsaid."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .limits import LIMITS
from .notebook_paper import _MAX_SOURCE, _MAX_TOTAL
from .notebook_project import NotebookProject, _open_root
from .notebook_theory_source import TheoryError, declarations

__all__ = ("RUN_STORE", "Unchecked", "UncheckedCode", "experiment_run_inputs", "lean_catalog")

RUN_STORE = "experiment runs"
_MAX_LEAN_FILES = LIMITS.notebook_paper_audit_max_lean_files
_MAX_DEPTH = LIMITS.notebook_paper_audit_max_lean_depth


class UncheckedCode(StrEnum):
    TEX_NOT_TEXT = "tex_not_text"
    BIB_NOT_TEXT = "bib_not_text"
    BIB_ENTRIES_LEFT = "bib_entries_left"
    INPUT_UNREADABLE = "input_unreadable"
    RUN_STORE_UNSAFE = "run_store_unsafe"
    RUN_STORE_UNREADABLE = "run_store_unreadable"
    RUN_MALFORMED = "run_malformed"
    ASSUMPTIONS_NOT_RECORDED = "assumptions_not_recorded"
    LEAN_UNREADABLE = "lean_unreadable"
    LEAN_MALFORMED = "lean_malformed"
    LEAN_TOO_LARGE = "lean_too_large"
    LEAN_FILES_LEFT = "lean_files_left"
    WRITERS_UNREADABLE = "writers_unreadable"


@dataclass(slots=True)
class Unchecked:
    """Each thing the audit could not check, once, in the order it was met."""

    _items: dict[tuple[UncheckedCode, str], None] = field(default_factory=dict)

    def add(self, code: UncheckedCode, target: str) -> None:
        self._items[code, target] = None

    def has(self, *codes: UncheckedCode) -> bool:
        return any(code in codes for code, _ in self._items)

    def wire(self) -> list[dict[str, str]]:
        return [{"code": code.value, "target": target} for code, target in self._items]


def experiment_run_inputs(owner: Path, project_id: str, unchecked: Unchecked) -> dict[str, dict[str, Any]]:
    """Empty and nothing unchecked means that this project has no run."""
    database = owner / "experiments.sqlite"
    try:
        meta = database.lstat()
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_uid != os.getuid():
        unchecked.add(UncheckedCode.RUN_STORE_UNSAFE, RUN_STORE)
        return {}
    try:
        conn = sqlite3.connect(
            f"file:{quote(str(database), safe='/:')}?mode=ro",
            uri=True,
            timeout=LIMITS.notebook_database_wait_seconds,
        )
        try:
            rows = conn.execute("SELECT action, metadata FROM runs WHERE project=?", (project_id,)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        unchecked.add(UncheckedCode.RUN_STORE_UNREADABLE, RUN_STORE)
        return {}
    runs: dict[str, dict[str, Any]] = {}
    for action, metadata in rows:
        try:
            run = json.loads(metadata)
        except (ValueError, TypeError):
            run = None
        if isinstance(run, dict):
            runs[action] = run
        else:
            unchecked.add(UncheckedCode.RUN_MALFORMED, action)
    return runs


def lean_catalog(project: NotebookProject, unchecked: Unchecked) -> set[str]:
    """Every declared name in the project's own Lean files. Links are never followed."""
    names: set[str] = set()
    count = total = 0

    def read(fd: int, name: str, path: str) -> bytes | None:
        nonlocal total
        try:
            file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(file_fd, "rb") as stream:
                meta = os.fstat(stream.fileno())
                if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                    unchecked.add(UncheckedCode.LEAN_UNREADABLE, path)
                    return None
                raw = stream.read(_MAX_SOURCE + 1) if meta.st_size <= _MAX_SOURCE else None
        except OSError:
            unchecked.add(UncheckedCode.LEAN_UNREADABLE, path)
            return None
        if raw is None or len(raw) > _MAX_SOURCE or total + len(raw) > _MAX_TOTAL:
            unchecked.add(UncheckedCode.LEAN_TOO_LARGE, path)
            return None
        total += len(raw)
        return raw

    def visit(fd: int, prefix: str, depth: int) -> bool:
        """False once the limit on files is reached, so that the walk ends there."""
        nonlocal count
        with os.scandir(fd) as entries:
            ordered = sorted(entries, key=lambda item: item.name)
        for entry in ordered:
            if entry.name.startswith(".") or entry.is_symlink():
                continue
            path = prefix + entry.name
            if entry.is_dir(follow_symlinks=False):
                if depth >= _MAX_DEPTH:
                    unchecked.add(UncheckedCode.LEAN_FILES_LEFT, path)
                    continue
                try:
                    child = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=fd)
                except OSError:
                    unchecked.add(UncheckedCode.LEAN_UNREADABLE, path)
                    continue
                try:
                    if not visit(child, path + "/", depth + 1):
                        return False
                finally:
                    os.close(child)
            elif entry.name.endswith(".lean"):
                if count >= _MAX_LEAN_FILES:
                    unchecked.add(UncheckedCode.LEAN_FILES_LEFT, path)
                    return False
                count += 1
                if (raw := read(fd, entry.name, path)) is None:
                    continue
                try:
                    names.update(declaration.name for declaration in declarations(path, raw))
                except TheoryError:
                    unchecked.add(UncheckedCode.LEAN_MALFORMED, path)
        return True

    with _open_root(project.root) as root_fd:
        visit(root_fd, "", 0)
    return names
