"""Composer conveniences wired into the owner terminal: Ctrl+G, Ctrl+S and notifications.

``terminal.py`` keeps only call sites; the behaviour lives here and in ``external_editor``,
``history_search`` and ``notify`` (SYN-6453). Ctrl+R stays the reload chord.
"""

from __future__ import annotations

import curses
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .fault_words import failed_line
from .history_search import CTRL_S, HistoryFileInvalid, HistorySearch, PromptHistory
from .notify import DEFAULT_NOTIFY_MODE, Notifier, NotifyChange, notify_mode
from .paste_blob import PASTE_BYTES_MAX, DraftBlobs, PastedTextUnreadable, PasteRefusal
from .rex_protocol import scrub_osc7577_env
from .view import COMPOSER_BYTES_MAX

if TYPE_CHECKING:
    from .external_editor import EditorRunner

CTRL_G = 7


@dataclass(frozen=True, slots=True)
class ComposerChange:
    draft: str
    status_line: str
    editor_ran: bool = False


def run_editor(argv: Sequence[str]) -> int:
    """Run the editor on the real tty; ``OSError`` (missing binary) propagates as typed."""
    import subprocess

    return subprocess.run(list(argv), env=scrub_osc7577_env(), check=False).returncode


def write_tty(payload: bytes) -> None:
    os.write(sys.stdout.fileno(), payload)


class TerminalUx:
    def __init__(
        self,
        saved: Mapping[str, object],
        screen: curses.window,
        *,
        history_file: Path | None = None,
        journal_prompts: Callable[[], Sequence[str]] = tuple,
        environ: Mapping[str, str] = os.environ,
        runner: EditorRunner = run_editor,
        write=write_tty,
        blobs: DraftBlobs,
        suspend: Callable[[curses.window, Callable[[bytes], object]], AbstractContextManager[None]] | None = None,
    ):
        saved_mode = saved.get("notify")
        mode = notify_mode(saved_mode) if isinstance(saved_mode, str) else DEFAULT_NOTIFY_MODE
        self.notifier = Notifier(mode, write)
        self.warning = ""
        try:
            self.prompts = PromptHistory(history_file)
        except HistoryFileInvalid as error:
            # Keep the file for inspection; this session's prompts stay in memory.
            self.prompts, self.warning = PromptHistory(None), failed_line("History search uses this session only", error)
        self._journal_prompts = journal_prompts
        self._search = HistorySearch()
        self._screen = screen
        self._environ = environ
        self._runner = runner
        self._write = write
        self._blobs = blobs
        self._suspend = suspend

    def suspended(self) -> AbstractContextManager[None]:
        """Another program has the terminal until the block ends."""
        suspend = self._suspend
        if suspend is None:
            from .external_editor import curses_suspended

            suspend = curses_suspended
        return suspend(self._screen, self._write)

    def set_notify(self, change: NotifyChange) -> str:
        """Apply ``/notify MODE``; the caller saves the view. Returns the status row."""
        self.notifier.mode = change.mode
        return change.status_line

    def record_prompt(self, prompt: str) -> None:
        """A prompt was sent: save it for this workspace's history search."""
        self.prompts.record(prompt)

    def recall(self, parts: tuple[dict, ...], draft: str) -> ComposerChange:
        """An up-arrow recall of a message that carried a paste: its parts as a paste token.

        The history row shows blob parts as attachment markers; sending that text would send
        the marker, not the paste. A blob this run no longer holds is a visible typed
        refusal and the current draft stays.
        """
        rebuilt = self._blobs.recall(parts)
        if isinstance(rebuilt, PasteRefusal):
            return ComposerChange(draft, f"{rebuilt.message} · draft kept")
        return ComposerChange(rebuilt, "")

    def composer_key(self, key: object, draft: str) -> ComposerChange | None:
        """Handle Ctrl+G and Ctrl+S; ``None`` means the key is neither (and ends a search)."""
        if key == CTRL_S:
            found = self._search.step(self.prompts.searchable(self._journal_prompts()), draft)
            if (foreign := self._blobs.foreign(found.draft)) is not None:
                return ComposerChange(draft, f"{foreign.message} · draft kept")
            return ComposerChange(found.draft, found.status_line)
        self._search.end()
        if key != CTRL_G:
            return None
        # Paste tokens open as their full text and come back collapsed again when the
        # edited draft is over the composer limit.
        try:
            expanded = self._blobs.expand(draft)
        except PastedTextUnreadable as error:
            return ComposerChange(draft, failed_line("Draft kept", error))
        from .external_editor import EditorStatus, edit_draft

        outcome = edit_draft(
            expanded, environ=self._environ, runner=self._runner,
            suspend=self.suspended,
            byte_limit=PASTE_BYTES_MAX,
        )
        editor_ran = outcome.status is not EditorStatus.NO_EDITOR
        if outcome.status is not EditorStatus.EDITED:
            return ComposerChange(draft, outcome.status_line(), editor_ran=editor_ran)
        collapsed = self._blobs.collapse(outcome.draft, COMPOSER_BYTES_MAX)
        if isinstance(collapsed, PasteRefusal):
            return ComposerChange(draft, f"{collapsed.message} · draft kept", editor_ran=editor_ran)
        return ComposerChange(collapsed, outcome.status_line(), editor_ran=editor_ran)
