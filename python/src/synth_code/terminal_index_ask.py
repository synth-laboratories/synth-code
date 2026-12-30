"""The question and answer view inside the terminal's Index panel."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from .commands import INDEX_OPERATIONS, AskFiles
from .research_ask import (
    AskOutcome,
    AskRefusal,
    AskResult,
    ClosestPassage,
    Quote,
    RefusalText,
    ask,
    place,
    refusal_text,
)
from .research_index_text import shows
from .research_lite import ResearchLiteClient, ResearchLiteError
from .research_process import RESEARCH_STOP_SECONDS, CallStopped, StoppableCall
from .terminal_automations import _append_wrapped, _fit_ellipsis

__all__ = ["IndexAskView", "typed_command"]

_BUSY = "Index is still reading your files for the last question"
# `run` gives up after RESEARCH_STOP_SECONDS and says so. Leaving waits a little longer to hear it.
_LEAVE_SECONDS = RESEARCH_STOP_SECONDS + 5


def typed_command(text: str) -> str | None:
    """The `/index` command in TEXT, the text of the panel's search; None for words to search for.

    `/` opens the search, so a person who types `/index ask Why?` over the panel leaves `index ask Why?` here.
    """
    words = text.strip().removeprefix("/").split(maxsplit=2)
    if len(words) < 2 or words[0] != "index" or words[1] not in INDEX_OPERATIONS:
        return None
    return f"/{' '.join(words)}"


def _ask_files(workspace: Path, environ: Mapping[str, str], request: AskFiles, call: StoppableCall) -> AskResult:
    return ask(ResearchLiteClient(workspace, environ=environ), request.question, request.source, call=call)


class IndexAskView:
    """One question at a time. A model reads the files, so it runs on a worker, not the screen."""

    def __init__(self) -> None:
        self.visible = False
        self.request: AskFiles | None = None
        self.result: AskResult | None = None
        self.refusal: RefusalText | None = None
        self.stopped = False
        self.selected = 0
        self._queued = False
        self._pending: Future[AskResult] | None = None
        self._call: StoppableCall | None = None
        self._stopping = False

    @property
    def busy(self) -> bool:
        return self._queued or self._pending is not None

    @property
    def citations(self) -> tuple[Quote | ClosestPassage, ...]:
        return () if self.result is None else (self.result.evidence or self.result.closest)

    def start(self, request: AskFiles) -> str:
        """Queue a question for the next `poll`; return a notice when one is still running."""
        self.visible = True
        if self.busy:
            return _BUSY
        self.request, self.result, self.refusal, self.selected, self._queued = request, None, None, 0, True
        self.stopped = self._stopping = False
        return ""

    def stop(self) -> None:
        """Stop the question and return at once; `poll` reports the end."""
        if self._queued:
            self._queued, self.stopped = False, True
        elif self._call is not None:
            self._stopping = True
            self._call.stop()

    def leave(self) -> None:
        """Stop the question and wait until its processes are gone, because the terminal is closing."""
        self.stop()
        error = None if self._pending is None else self._pending.exception(_LEAVE_SECONDS)
        if isinstance(error, ResearchLiteError) and error.code == AskRefusal.STOP_UNCONFIRMED:
            raise error

    def poll(self, submit: Callable[..., Future[Any]], workspace: Path | None, environ: Mapping[str, str]) -> bool:
        """Send the queued question or collect its reply; return whether the view changed."""
        if self._queued and workspace is not None:
            self._queued, self._call = False, StoppableCall()
            self._pending = submit(_ask_files, workspace, dict(environ), self.request, self._call)
            return True
        if self._pending is None or not self._pending.done():
            return False
        done, self._pending, self._call = self._pending, None, None
        try:
            self.result = done.result()
        except CallStopped:
            self.stopped = True
        except ResearchLiteError as error:
            self.refusal = refusal_text(error)
        return True

    def status_row(self) -> str:
        """What `[a]` does now, for the search screen behind this view."""
        return "Reading your files…" if self.busy else "a ask a question"

    def rows(self, width: int, *, focused: bool) -> list[tuple[str, str]]:
        rows = [("brand", _fit_ellipsis("Index · Ask", width))]
        if self.request is not None:
            _append_wrapped(rows, "muted", self.request.question, width)
        if self.refusal is not None:
            _append_wrapped(rows, "task-failed", self.refusal.happened, width)
            _append_wrapped(rows, "detail", self.refusal.next_step, width)
        elif self.stopped:
            _append_wrapped(rows, "muted", "Stopped. Index had not finished reading, so there is no result.", width)
        elif self.result is None:
            _append_wrapped(rows, "task-running", "Stopping…" if self._stopping else "Reading your files…", width)
        else:
            self._append_result(rows, self.result, width, focused=focused)
        _append_wrapped(rows, "muted", " · ".join([*(["Enter open"] if self.citations else []), *(["Esc stop"] if self.busy else ["a ask", "Esc back"])]), width)
        return rows

    def _append_result(self, rows: list[tuple[str, str]], result: AskResult, width: int, *, focused: bool) -> None:
        match result.outcome:
            case AskOutcome.ANSWERED:
                _append_wrapped(rows, "detail", result.answer or "", width)
                _append_wrapped(rows, "muted", "Quotes from your files", width)
            case AskOutcome.NO_ANSWER:
                _append_wrapped(rows, "task-done", "The passages read do not state this." if result.passages_unread else "Your files do not state this.", width)
                read = f"{result.passages_read} passage{'' if result.passages_read == 1 else 's'} read{f', {result.passages_unread} more not read' if result.passages_unread else ''}."
                _append_wrapped(rows, "muted", f"{read} Closest:" if result.closest else read, width)
            case AskOutcome.NO_MATCH:
                _append_wrapped(rows, "task-done", "No shared file has words from this question, so nothing was read.", width)
                _append_wrapped(rows, "detail", "Use other words, or run /index add PATH to share more files.", width)
        for number, cited in enumerate(self.citations):
            chosen = number == self.selected
            style = "selection" if chosen and focused else "detail"
            _append_wrapped(rows, style, f"{'› ' if chosen else '  '}{place(cited.ref, cited.line)}", width)
            text = f"“{' '.join(cited.quote.split())}”" if isinstance(cited, Quote) else cited.heading
            for line in (text, shows(cited.shows)):
                if line:
                    _append_wrapped(rows, "muted", line, width, indent="    ")
