"""Ctrl+S reverse search over past prompts, saved per workspace (SYN-6453).

The first Ctrl+S takes the current draft as the query and recalls the newest prompt that
contains it (case-insensitive); each further Ctrl+S steps to the next older match. Any
other key ends the search and keeps the recalled text as the draft.

Ctrl+S is free because ``view._run_curses`` clears IXON, so the tty does not treat it as
XOFF flow control (Ctrl+R stays reload, owner decision). Prompts persist per workspace in
``<state>/prompt-history/<sha256(workspace)>.json`` beside the saved views, newest last,
keeping ``LIMITS.prompt_history_entries_max``.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from .limits import LIMITS
from .paste_blob import readable_draft

CTRL_S = 19
HISTORY_FOLDER = "prompt-history"


class SearchStatus(Enum):
    FOUND = "found"
    NO_MATCH = "no_match"
    NO_HISTORY = "no_history"


@dataclass(frozen=True, slots=True)
class SearchResult:
    status: SearchStatus
    draft: str
    status_line: str


@dataclass(frozen=True, slots=True)
class _Active:
    query: str
    index: int


class HistorySearch:
    def __init__(self) -> None:
        self._active: _Active | None = None

    @property
    def active(self) -> bool:
        return self._active is not None

    def end(self) -> None:
        self._active = None

    def step(self, entries: Sequence[str], draft: str) -> SearchResult:
        """One Ctrl+S press: start a search from ``draft`` or move to the next older match."""
        if not entries:
            return SearchResult(SearchStatus.NO_HISTORY, draft, "No prompt history yet")
        active = self._active or _Active(draft, len(entries))
        needle = active.query.casefold()
        for index in range(active.index - 1, -1, -1):
            # Match what the owner sees: a paste token's digests are not searchable text.
            if needle in readable_draft(entries[index]).casefold():
                self._active = _Active(active.query, index)
                text = entries[index]
                return SearchResult(SearchStatus.FOUND, text, f"History search: {active.query!r} · Ctrl+S older")
        self._active = active
        return SearchResult(SearchStatus.NO_MATCH, draft, f"History search: {active.query!r} · no older match")


class HistoryFileInvalid(ValueError):
    """The saved prompt history is not a JSON list of strings."""


def history_path(state: Path, workspace: str | Path) -> Path:
    digest = hashlib.sha256(str(Path(workspace).resolve()).encode()).hexdigest()
    return state / HISTORY_FOLDER / f"{digest}.json"


class PromptHistory:
    """Prompts sent from one workspace, across runs. ``path=None`` keeps them in memory only
    (no workspace is attached, so there is nowhere per-workspace to save them)."""

    def __init__(self, path: Path | None):
        self._path = path
        self.entries: list[str] = []
        if path is not None and path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as error:
                raise HistoryFileInvalid(f"Prompt history {path.name} is not JSON · {error}") from error
            if not isinstance(loaded, list) or not all(isinstance(item, str) for item in loaded):
                raise HistoryFileInvalid(f"Prompt history {path.name} is not a list of strings")
            self.entries = loaded[-LIMITS.prompt_history_entries_max:]

    def record(self, prompt: str) -> None:
        if not prompt.strip():
            return
        if prompt in self.entries:
            self.entries.remove(prompt)
        self.entries.append(prompt)
        del self.entries[:-LIMITS.prompt_history_entries_max]
        if self._path is None:
            return
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = self._path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.entries), encoding="utf-8")
        os.replace(temp, self._path)

    def searchable(self, journal_entries: Sequence[str]) -> list[str]:
        """Saved prompts, then this run's journal prompts not already saved; newest last."""
        saved = set(self.entries)
        return [*self.entries, *(entry for entry in journal_entries if entry not in saved)]
