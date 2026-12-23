"""Find the files an owner approved and record which ones search cannot use."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import StrEnum
import os
from pathlib import Path

from core import Workspace
from index_limits import FILE_BYTES_MAX, SKIPPED_EXAMPLES_MAX, TOTAL_BYTES_MAX

__all__ = ["SUFFIXES", "ApprovedFile", "Skip", "Skipped", "approved_files", "is_granted", "root_of"]

SUFFIXES = frozenset(
    [
        ".bib",
        ".csv",
        ".json",
        ".jsonl",
        ".lean",
        ".log",
        ".md",
        ".ndjson",
        ".py",
        ".rst",
        ".tex",
        ".txt",
    ]
)
INSTALLED_CODE = frozenset({"__pycache__", "node_modules", "site-packages"})
CACHE_MARKER = "CACHEDIR.TAG"


class Skip(StrEnum):
    """Why an approved file or folder is not searchable."""

    CACHE_FOLDER = "cache_folder"
    FILE_TOO_LARGE = "file_too_large"
    INSTALLED_CODE_FOLDER = "installed_code_folder"
    NOT_UTF8 = "not_utf8"
    OLDER_TRACE = "older_trace"
    OVER_TOTAL_SIZE = "over_total_size"
    UNREADABLE = "unreadable"
    UNSUPPORTED_TYPE = "unsupported_type"


@dataclass(slots=True)
class Skipped:
    """Counts of what search leaves out, by reason, with a few names."""

    counts: Counter[Skip] = field(default_factory=Counter)
    examples: list[dict[str, str]] = field(default_factory=list)

    def add(self, reason: Skip, name: str, *, count: int = 1) -> None:
        self.counts[reason] += count
        if len(self.examples) < SKIPPED_EXAMPLES_MAX:
            self.examples.append({"path": name, "reason": reason})


@dataclass(frozen=True, slots=True)
class ApprovedFile:
    path: Path
    name: str
    size: int
    # Changes whenever the file does, including edits that restore its size and time.
    stamp: str

    @classmethod
    def of(cls, path: Path, name: str) -> ApprovedFile:
        found = path.stat()
        stamp = f"{found.st_size}:{found.st_mtime_ns}:{found.st_ctime_ns}:{found.st_ino}"
        return cls(path, name, found.st_size, stamp)


def root_of(w: Workspace, source: str) -> Path:
    """The source "." is the whole workspace; any other must pass its path check."""
    return w.root if source == "." else w.source(source)


def is_granted(w: Workspace, path: Path) -> bool:
    sources = w.rows("SELECT path FROM sources")
    return any(path.is_relative_to(root_of(w, row["path"])) for row in sources)


def files_below(w: Workspace, folder: Path, skipped: Skipped) -> Iterator[Path]:
    """Yield regular files at any depth in a stable order, never following links."""
    name = str(folder.relative_to(w.root))
    try:
        with os.scandir(folder) as found:
            entries = sorted(found, key=lambda entry: entry.name)
    except OSError:
        skipped.add(Skip.UNREADABLE, name)
        return
    if any(entry.name == CACHE_MARKER for entry in entries):
        skipped.add(Skip.CACHE_FOLDER, name)
        return
    for entry in entries:
        if entry.name.startswith("."):
            continue
        if entry.is_file(follow_symlinks=False):
            yield Path(entry.path)
        elif not entry.is_dir(follow_symlinks=False):
            continue
        elif entry.name in INSTALLED_CODE:
            skipped.add(Skip.INSTALLED_CODE_FOLDER, f"{name}/{entry.name}")
        else:
            yield from files_below(w, Path(entry.path), skipped)


def paths_of(w: Workspace, skipped: Skipped) -> Iterator[Path]:
    """Yield every path under an approved source once, even when sources overlap."""
    seen: set[Path] = set()
    for row in w.rows("SELECT path FROM sources ORDER BY path"):
        root = root_of(w, row["path"])
        if not root.exists():
            continue
        for path in [root] if root.is_file() else files_below(w, root, skipped):
            if path not in seen:
                seen.add(path)
                yield path


def approved_files(w: Workspace, skipped: Skipped) -> Iterator[ApprovedFile]:
    """Yield the approved text files that fit the size limits."""
    total = 0
    for path in paths_of(w, skipped):
        name = str(path.relative_to(w.root))
        if path.suffix.lower() not in SUFFIXES:
            skipped.add(Skip.UNSUPPORTED_TYPE, name)
            continue
        try:
            file = ApprovedFile.of(path, name)
        except OSError:
            skipped.add(Skip.UNREADABLE, name)
            continue
        if file.size > FILE_BYTES_MAX:
            skipped.add(Skip.FILE_TOO_LARGE, name)
        elif total + file.size > TOTAL_BYTES_MAX:
            skipped.add(Skip.OVER_TOTAL_SIZE, name)
        else:
            total += file.size
            yield file
