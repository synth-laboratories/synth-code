"""What a package would change, read from its files before any of them runs.

The package may have been written by an agent, so every line is untrusted text: control and
invisible characters are shown as escapes, and a diff too long to show says how much is missing.
"""

from __future__ import annotations

import difflib
import hashlib
import unicodedata
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from ..limits import LIMITS
from ..plugin_sdk.bundle import verify_bundle
from ..plugin_sdk.bundle_models import PackageError
from ..plugin_sdk.contracts import PluginManifest

__all__ = ("FileChange", "FileState", "PackageReview", "review_package")


class FileState(StrEnum):
    ADDED = "added"
    CHANGED = "changed"
    REMOVED = "removed"


@dataclass(frozen=True, slots=True)
class FileChange:
    path: str
    state: FileState
    lines: tuple[str, ...]
    lines_not_shown: int

    def to_dict(self) -> dict[str, object]:
        return {"path": self.path, "state": self.state.value, "lines_not_shown": self.lines_not_shown}


@dataclass(frozen=True, slots=True)
class PackageReview:
    """The files that differ from the installed version, and what the manifest declares."""

    files: tuple[FileChange, ...]
    declares: tuple[tuple[str, str], ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "files": [change.to_dict() for change in self.files],
            "declares": [{"label": label, "text": text} for label, text in self.declares],
            "rows": list(self.rows()),
        }

    def rows(self) -> Iterator[str]:
        """The review as every client shows it, one line each."""
        for label, text in self.declares:
            yield f"{label}: {text}"
        yield f"Files ({len(self.files)}): {', '.join(f'{change.path} {change.state.value}' for change in self.files) or 'none'}"
        for change in self.files:
            yield from change.lines
            if change.lines_not_shown:
                yield f"{change.path}: {change.lines_not_shown} lines not shown"


def review_package(candidate: Path, installed: Path | None) -> PackageReview:
    """Compare two packages by their verified contents. Neither is imported."""
    after = verify_bundle(candidate)
    before, declares = _installed_files(installed)
    room = LIMITS.plugin_review_diff_lines_max
    files = []
    for path in sorted({*before, *after.payload_files}):
        old, new = before.get(path), after.payload_files.get(path)
        if old == new:
            continue
        change = _change(path, old, new, room)
        room -= len(change.lines)
        files.append(change)
    if after.manifest is not None:
        declares = (*declares, *_declares(after.manifest))
    return PackageReview(tuple(files), declares)


def _installed_files(folder: Path | None) -> tuple[Mapping[str, bytes], tuple[tuple[str, str], ...]]:
    if folder is None:
        return {}, ()
    try:
        return verify_bundle(folder).payload_files, ()
    except PackageError:
        # There is no approved version to compare with, so every file is shown as new.
        return {}, (("Installed", "files changed on disk"),)


def _change(path: str, old: bytes | None, new: bytes | None, room: int) -> FileChange:
    state = FileState.ADDED if old is None else FileState.REMOVED if new is None else FileState.CHANGED
    before, after = _text(old), _text(new)
    if before is None or after is None:
        lines = [f"{side} {_size(data)}" for side, data in (("-", old), ("+", new)) if data is not None]
    else:
        lines = [line.rstrip("\n") for line in difflib.unified_diff(
            before.splitlines(keepends=True), after.splitlines(keepends=True), f"a/{path}", f"b/{path}"
        )]
    shown = tuple(_visible(line) for line in lines[:max(0, room)])
    return FileChange(_visible(path), state, shown, len(lines) - len(shown))


def _text(data: bytes | None) -> str | None:
    """The file as text, "" when there is none, or None when it is not text."""
    if data is None:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _size(data: bytes) -> str:
    return f"{len(data)} bytes · sha256 {hashlib.sha256(data).hexdigest()[:12]}"


def _visible(line: str) -> str:
    """Nothing a file says can move the cursor, reorder the text or hide in it."""
    return "".join(
        f"\\u{{{ord(char):x}}}" if unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp") and char != "\t" else char
        for char in line
    )


def _declares(manifest: PluginManifest) -> Iterator[tuple[str, str]]:
    grants = manifest.grants
    woken = sorted({role for trigger in manifest.triggers for role in trigger.target_roles}
                   | {role for agent in manifest.agents for role in agent.message_targets})
    rows = (
        ("Tools", [tool.id for tool in manifest.tools]),
        ("Services", [service.interface for service in manifest.services]),
        ("Skills", [skill.id for skill in manifest.skills]),
        ("Views", [view.id for view in manifest.views]),
        ("Triggers", [f"{trigger.id} on {trigger.event_type}" for trigger in manifest.triggers]),
        ("Wakes", woken),
        ("Depends on", [f"{need.package_id} {need.version_range}" for need in manifest.dependencies]),
        ("Needs", [f"{need.interface} {need.version_range}" for need in manifest.requires]),
        ("Seeds", [] if grants.max_seeds is None else [f"at most {grants.max_seeds}"]),
        ("Steps", [] if grants.max_steps is None else [f"at most {grants.max_steps}"]),
    )
    for label, values in rows:
        if values:
            yield label, _visible(", ".join(values))
    spend = "no maximum" if grants.max_compute_usd is None else f"at most ${grants.max_compute_usd:.2f}"
    yield "Compute", "off" if grants.compute_mode.value == "disabled" else f"{grants.compute_mode.value.replace('_', ' ')} · {spend}"
