"""Ctrl+G: edit the composer draft in the user's ``$VISUAL`` / ``$EDITOR`` (SYN-6453).

The draft is written to a temp file, curses is suspended while the editor owns the tty,
and the file is read back. Every failure keeps the draft and returns a typed status.
"""

from __future__ import annotations

import curses
import shlex
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

# Runs the editor argv to completion and returns its exit status.
EditorRunner = Callable[[Sequence[str]], int]
# Hands the tty to the editor for the duration of the ``with`` block.
Suspender = Callable[[], AbstractContextManager[None]]

EDITOR_VARIABLES = ("VISUAL", "EDITOR")
# The owner terminal runs with bracketed paste and SGR mouse reporting on (``view._run_curses``
# with ``mouse=True``). Left on, the editor would read mouse/paste escapes as typed text.
TTY_MODES_OFF = b"\x1b[?2004l\x1b[?1000l\x1b[?1006l"
TTY_MODES_ON = b"\x1b[?2004h\x1b[?1000h\x1b[?1006h"
DRAFT_SUFFIX = ".md"


class EditorStatus(Enum):
    EDITED = "edited"
    UNCHANGED = "unchanged"
    NO_EDITOR = "no_editor"
    LAUNCH_FAILED = "launch_failed"
    EDITOR_FAILED = "editor_failed"
    UNREADABLE = "unreadable"
    TOO_LARGE = "too_large"


_STATUS_TEXT = {
    EditorStatus.EDITED: "",
    EditorStatus.UNCHANGED: "Editor closed · draft unchanged",
    EditorStatus.NO_EDITOR: "Set $VISUAL or $EDITOR to edit the draft · draft kept",
    EditorStatus.LAUNCH_FAILED: "Editor could not start · draft kept",
    EditorStatus.EDITOR_FAILED: "Editor exited with an error · draft kept",
    EditorStatus.UNREADABLE: "Edited draft could not be read · draft kept",
    EditorStatus.TOO_LARGE: "Edited draft is over the send limit · draft kept",
}


@dataclass(frozen=True, slots=True)
class EditorOutcome:
    status: EditorStatus
    draft: str
    detail: str = ""

    def status_line(self) -> str:
        base = _STATUS_TEXT[self.status]
        return f"{base} ({self.detail})" if base and self.detail else base


def editor_command(environ: Mapping[str, str]) -> tuple[str, ...]:
    """The editor argv from ``$VISUAL`` then ``$EDITOR``; empty means none is configured."""
    for name in EDITOR_VARIABLES:
        if words := shlex.split(environ.get(name, "")):
            return tuple(words)
    return ()


@contextmanager
def curses_suspended(screen: curses.window, write: Callable[[bytes], object]) -> Iterator[None]:
    """Leave curses mode for a child that owns the tty, then restore and repaint."""
    curses.def_prog_mode()
    write(TTY_MODES_OFF)
    curses.endwin()
    try:
        yield
    finally:
        write(TTY_MODES_ON)
        curses.reset_prog_mode()
        screen.clearok(True)
        screen.refresh()


def edit_draft(
    draft: str,
    *,
    environ: Mapping[str, str],
    runner: EditorRunner,
    suspend: Suspender,
    byte_limit: int,
    temp_dir: Path | None = None,
) -> EditorOutcome:
    """Open ``draft`` in the configured editor; the returned draft is the original on failure."""
    command = editor_command(environ)
    if not command:
        return EditorOutcome(EditorStatus.NO_EDITOR, draft)
    with tempfile.TemporaryDirectory(prefix="synth-draft-", dir=temp_dir) as folder:
        path = Path(folder) / f"draft{DRAFT_SUFFIX}"
        try:
            path.write_text(draft, encoding="utf-8")
            with suspend():
                code = runner((*command, str(path)))
        except OSError as error:
            return EditorOutcome(EditorStatus.LAUNCH_FAILED, draft, error.strerror or type(error).__name__)
        if code != 0:
            return EditorOutcome(EditorStatus.EDITOR_FAILED, draft, f"exit {code}")
        try:
            # Universal-newline read: CRLF from Windows editors arrives as LF.
            edited = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            return EditorOutcome(EditorStatus.UNREADABLE, draft, type(error).__name__)
    # Editors add a final newline; a draft never ends in one the user did not type.
    if edited.endswith("\n") and not draft.endswith("\n"):
        edited = edited[:-1]
    if edited == draft:
        return EditorOutcome(EditorStatus.UNCHANGED, draft)
    if len(edited.encode()) > byte_limit:
        return EditorOutcome(EditorStatus.TOO_LARGE, draft, f"{len(edited.encode())} bytes")
    return EditorOutcome(EditorStatus.EDITED, edited)
