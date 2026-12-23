"""What one review of a Codex turn shows Advisor: a bounded brief and pins of changed files.

Actor: a Codex turn, whose text and paths are another program's words. Operation: read and hash a
file. Resource: files of this Mac. Authority: the folders in the agreement the person confirmed.
A path outside them, a link, a hidden or credential file is left out and counted, never followed.
"""
from __future__ import annotations

import json
import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ..codex_turn_notes import ReviewPoint
from ..credential_files import credential_file
from ..limits import LIMITS
from .codex_app_server import ChangedPath, CodexFault, CodexThread, CodexUnavailable, ItemsView, Turn
from .pairing import FilePin
from .storage import digest

__all__ = ("Evidence", "gather")


@dataclass(frozen=True, slots=True)
class Evidence:
    brief: str
    files: tuple[FilePin, ...]


def _wire_bytes(text: str) -> int:
    """TEXT as the runtime counts it: inside its JSON question to Advisor."""
    return len(json.dumps(text, ensure_ascii=False).encode()) - 2


def _cut(text: str, room: int) -> str:
    """The start of TEXT in at most ROOM bytes, with an ellipsis when something is left out."""
    text = "".join(char if char.isprintable() or char in "\n\t" else " " for char in text).strip()
    if _wire_bytes(text) <= room:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        low, high = (middle, high) if _wire_bytes(text[:middle] + "…") <= room else (low, middle - 1)
    return text[:low].rstrip() + "…"


def _place(path: str, workspace: Path, roots: Sequence[Path]) -> tuple[int, str] | None:
    """(root, relative path) of the first granted folder that holds PATH, by name only."""
    whole = Path(os.path.normpath(workspace / path))
    for index, root in enumerate(roots):
        if whole != root and whole.is_relative_to(root):
            return index, whole.relative_to(root).as_posix()
    return None


def _content(root: Path, relative: str) -> bytes | None:
    """The bytes of one ordinary file under ROOT. No link is followed on the way. None: not such a file."""
    folder = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        *above, name = relative.split("/")
        for part in above:
            below = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
            os.close(folder)
            folder = below
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder), "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
            data = handle.read(LIMITS.codex_turn_file_bytes + 1)
            return data if len(data) <= LIMITS.codex_turn_file_bytes else None
    finally:
        os.close(folder)


def _pin(changed: ChangedPath, workspace: Path, roots: Sequence[Path]) -> FilePin | None:
    """None: gone, a link, unreadable, hidden, or a name no file can have. The caller counts it as left out."""
    try:
        if (place := _place(changed.path, workspace, roots)) is None:
            return None
        root, relative = place
        if credential_file(relative) is not None or credential_file(str(roots[root] / relative)) is not None:
            return None
        content = _content(roots[root], relative)
        return None if content is None else FilePin(root=root, path=relative, sha256=digest(content))
    except (OSError, ValueError):
        return None


def _files(codex: CodexThread, turn: Turn, roots: Sequence[Path] | None) -> tuple[tuple[FilePin, ...], str]:
    """Pins of what TURN changed, and in words what is not among them."""
    if roots is None:
        return (), "Changed files not listed."
    if not roots:
        return (), ""
    try:
        paths, whole = codex.changed_paths(turn.identity)
    except CodexUnavailable as error:
        if error.fault is not CodexFault.TOO_LARGE:
            raise
        return (), "Changed files not read: the list is too large."
    # A file changed twice is one file, and its last change says whether it still exists.
    last = {change.path: change for change in paths}
    present = [change for change in last.values() if not change.removed]
    pins = {(pin.root, pin.path): pin for change in present
            if (pin := _pin(change, codex.bound.workspace, roots)) is not None}
    kept = tuple(pins[place] for place in sorted(pins)[:LIMITS.codex_turn_files])
    left_out = len(present) - len(kept)
    words = [f"Changed files not shared: {left_out}."] if left_out else []
    return kept, " ".join([*words, *([] if whole else ["More files were changed than were listed."])])


def gather(codex: CodexThread, turn: Turn, point: ReviewPoint, roots: Sequence[Path] | None) -> Evidence | None:
    """None: a newer turn is there already, so a review of TURN would be out of date."""
    try:
        read = codex.newest_turn(ItemsView.SUMMARY)
    except CodexUnavailable as error:
        if error.fault is not CodexFault.TOO_LARGE:
            raise
        said = "The text of this turn is too large to read here."
    else:
        if read is None or read.identity != turn.identity:
            return None
        said = (read.asked if point is ReviewPoint.KICKOFF else read.answered) or ""
    files, missing = _files(codex, turn, roots) if point is ReviewPoint.DRAFT_READY else ((), "")
    room = LIMITS.codex_turn_brief_bytes - (_wire_bytes(missing) + 2 if missing else 0)
    return Evidence("\n".join(filter(None, (missing, _cut(said, room) or "This turn has no text."))), files)
