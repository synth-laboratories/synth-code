"""The program of a Rex pane: a comparison, a question, a search result, or a block that the person's script drives.

The pane draws the same record as every other display and keeps no state of its own. A script runs only where it
runs for the terminal, in the confined host. A message goes to the open terminal of the same run through its private
folder, never through Rex as typed text, and only the person sends it.
"""
from __future__ import annotations

import curses
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Final, Protocol, TypeAlias, assert_never

from ..block_document import BlockDocument
from ..block_window import span
from ..blocks import BlockId
from ..cells import cell_width, clean_line, fit_cells, graphemes, render_char
from ..commands import Command
from ..labels import refusal_words
from ..limits import LIMITS
from ..panel_request import Handed, PanelUnavailable, hand_draft
from ..terminal_blocks import EMPTY, Blocks, OpenBlocks, blocks_handler
from ..terminal_ground import ask_ground
from ..terminal_palette import palette
from ..transcript_markdown import one_line_formulas
from ..ui_worker import PENDING, CallKind, Done, Failed, UiJob, UiWorker
from ..view import InputDecoder, InputEventKind, TerminalInput, decode_batch, is_composer_text, run_curses
from . import excerpt, owner, panels
from .state import Session
from .storage import key as digest

__all__ = ["CardPane", "ExcerptPane", "Loop", "Mark", "Paint", "Pane", "Piece", "ScriptPane", "View", "pane_for", "show", "waking"]

_ENTER: Final = (10, 13)
_LOOK_MS: Final = 500
_NOT_ADDED: Final[Mapping[Handed, str]] = {
    Handed.NO_TERMINAL: "Not added · No open terminal", Handed.TOO_LONG: "Not added · Too long",
    Handed.NOT_TAKEN: "Not added · Terminal busy",
}


@dataclass(frozen=True, slots=True)
class Mark:
    """One searched word in a line."""

    start: int
    end: int


@dataclass(frozen=True, slots=True)
class Piece:
    """One line of the pane and its colour role in the terminal's own palette."""

    text: str
    role: str
    marks: tuple[Mark, ...] = ()


# Puts one picture on a screen of this many columns and lines.
Paint: TypeAlias = Callable[[tuple[Piece, ...], int, int], None]


@dataclass(frozen=True, slots=True)
class View:
    """The part of a panel that a pane asks for: lines for the panel itself, and the first one when the pane pages."""

    height: int
    first: int | None = None


class Pane(Protocol):
    worker: UiWorker

    def view(self, height: int) -> View: ...
    def draw(self, frame: Mapping[str, object], width: int, height: int) -> list[Piece]: ...
    def message(self) -> str | None: ...
    def added(self) -> None: ...
    def press(self, key: int | str, suspend: Callable[[], AbstractContextManager[None]]) -> None: ...
    def chord(self, stroke: str) -> None: ...
    def back(self) -> bool: ...
    @property
    def keeps_enter(self) -> bool:
        """Enter belongs to the pane now, not to the message."""
        ...


_ROLES: Final[Mapping[excerpt.Part, str]] = {
    excerpt.Part.SOURCE: "muted", excerpt.Part.STATE: "muted", excerpt.Part.NAME: "detail", excerpt.Part.TEXT: "detail",
    excerpt.Part.HIT: "detail", excerpt.Part.SCORE: "detail", excerpt.Part.GAP: "blank",
}
_BY_KEY: Final = {keys: act for act, (keys, _) in excerpt.KEYS.items() if len(keys) == 1}


@dataclass(slots=True)
class ExcerptPane:
    session: Session
    name: str
    worker: UiWorker | None = None
    note: str = ""
    _frame: Mapping[str, object] = field(default_factory=dict)

    def view(self, height: int) -> View:
        return View(height)

    def draw(self, frame: Mapping[str, object], width: int, height: int) -> list[Piece]:
        if frame["frame"] != self._frame.get("frame"):
            self._frame = frame
        requested = frame["requested"]
        labels, parts = requested["labels"], requested.get("parts", {})
        marks: dict[int, list[Mark]] = {}
        for row, start, end in requested.get("marks", ()):
            marks.setdefault(row, []).append(Mark(start, end))
        drawn = []
        for row, text in enumerate(labels):
            part = parts.get(str(row))
            role = _ROLES[excerpt.Part(part)] if part else "brand" if row == 0 else "muted"
            drawn.append(Piece(text, role, tuple(marks.get(row, ()))))
        if self.note:
            drawn = [*drawn[:max(0, height - 1)], Piece(self.note, "error")]
        return drawn

    def _offers(self, act: excerpt.Act) -> bool:
        return act in self._frame.get("actions", ())

    def _command(self, act: excerpt.Act) -> dict:
        size = self._frame["requested"]
        return panels.command(self.session, panels.Command(
            action=act.value, block=self.name, epoch=self._frame["epoch"], frame=self._frame["frame"],
            width=size["width"], height=size["height"]))

    def message(self) -> str | None:
        """What Enter adds: the words on screen, while they still stand in the file."""
        return self._command(excerpt.Act.ADD)["text"] if self._offers(excerpt.Act.ADD) else None

    def added(self) -> None:
        self.note = ""

    def press(self, key: int | str, suspend: Callable[[], AbstractContextManager[None]]) -> None:
        act = _BY_KEY.get(chr(key) if isinstance(key, int) and 0 <= key < 0x110000 else key)
        act = {curses.KEY_DOWN: excerpt.Act.NEXT, curses.KEY_UP: excerpt.Act.PREVIOUS}.get(key, act)
        if act is None or not self._offers(act):
            return
        self.note = ""
        match act:
            case excerpt.Act.NEXT | excerpt.Act.PREVIOUS | excerpt.Act.SEARCH_AGAIN:
                self._command(act)
            case excerpt.Act.OPEN_FILE:
                path, line = excerpt.file_of(self.session.local, excerpt.Excerpt.of(self._frame["excerpt"]))
                with suspend():
                    command, sealed = excerpt.pager(path, line)
                    subprocess.run(command, check=False, cwd=path.parent, env={**os.environ, **sealed})
            case excerpt.Act.ADD:
                return
            case _:
                assert_never(act)

    def chord(self, stroke: str) -> None:
        return

    def back(self) -> bool:
        return False

    @property
    def keeps_enter(self) -> bool:
        return False


class Decision(StrEnum):
    """What a person records on a comparison. Each has its key."""

    KEEP = "keep"
    REJECT = "reject"
    RETEST = "retest"


_DECIDE: Final[Mapping[str, Decision]] = {"k": Decision.KEEP, "r": Decision.REJECT, "t": Decision.RETEST}
_DELETE: Final = (8, 127, curses.KEY_BACKSPACE, curses.KEY_DC)
_CARD_ROWS: Final = 5  # the smallest viewport that can be attested


@dataclass(frozen=True, slots=True)
class _Reason:
    """A decision that waits for its reason, on the comparison that was on screen when it began."""

    decision: Decision
    ref: Mapping[str, object]
    text: str = ""


@dataclass(slots=True)
class CardPane:
    """A comparison or a question. An answer and a decision go through `owner.execute`, as from the terminal and the Mac app."""

    session: Session
    name: str
    worker: UiWorker | None = None
    note: str = ""
    _frame: Mapping[str, object] = field(default_factory=dict)
    _first: int = 0
    _page: int = 1
    _low: bool = False  # no line is left for the pane's own words, so it takes no answer it cannot show
    _marked: tuple[str, int] | None = None  # a choice belongs to one question
    _reason: _Reason | None = None

    @property
    def _choices(self) -> Sequence[str]:
        return self._frame["question"]["choices"] if self._offers("answer") else ()

    @property
    def _mark(self) -> int | None:
        return self._marked[1] if self._marked and self._choices and self._marked[0] == self._frame["question"]["id"] else None

    def _offers(self, act: str) -> bool:
        return act in self._frame.get("actions", ())

    def _keys(self) -> str:
        if self._choices:
            return f"1–{len(self._choices)} choose · Enter answer"
        decide = " · ".join(f"{stroke} {decision}" for stroke, decision in _DECIDE.items()) if self._offers("decide") else ""
        return " · ".join(filter(None, (decide, "Enter add retest to message" if self._offers("retest") else "")))

    def _below(self, room: int) -> list[Piece]:
        """The pane's own lines under the panel, at most ROOM of them."""
        if room < 1:
            return []
        if self.note:
            return [*self._below(room - 1), Piece(self.note, "error")]
        if self._reason is not None:
            return [Piece(f"{self._reason.decision.capitalize()} · Reason · {self._reason.text}▏", "brand")]
        keys = [Piece(line, "muted")] if (line := self._keys()) and room > bool(self._choices) else []
        rows, mark = room - len(keys), self._mark
        shown = span(len(self._choices), rows, max(0, (mark or 0) - max(0, rows - 2)))
        listed = [Piece(f"{'›' if at == mark else ' '} {at + 1}  {clean_line(one_line_formulas(self._choices[at]))}",
                        "selection" if at == mark else "detail") for at in range(shown.first, shown.end)]
        return [*listed, *([Piece(f"  {shown.more}", "muted")] if shown.more and rows > len(listed) else []), *keys]

    def view(self, height: int) -> View:
        return View(height - len(self._below(height - _CARD_ROWS)), self._first)

    def draw(self, frame: Mapping[str, object], width: int, height: int) -> list[Piece]:
        self._frame, self._low = frame, height <= _CARD_ROWS
        if self._reason is not None and (not self._offers("decide") or frame["ref"] != self._reason.ref):
            self._reason, self.note = None, "Comparison changed"
        self._first, end, _ = frame["requested"].get("window", (0, 0, 0))
        self._page = max(1, end - self._first)
        card = [Piece(text, "brand" if row == 0 else "detail") for row, text in enumerate(frame["requested"]["labels"])]
        return [*card, *(Piece(_tail(piece.text, width - 1), piece.role) if self._reason else piece
                         for piece in self._below(height - _CARD_ROWS))]

    def message(self) -> str | None:
        """What Enter adds on an unmatched comparison: the cases that still lack a score."""
        if not self._offers("retest"):
            return None
        size = self._frame["requested"]
        return panels.command(self.session, panels.Command(
            action="retest", block=self.name, epoch=self._frame["epoch"], frame=self._frame["frame"],
            width=size["width"], height=size["height"]))["text"]

    def added(self) -> None:
        self.note = ""

    def press(self, key: int | str, suspend: Callable[[], AbstractContextManager[None]]) -> None:
        self.note = ""
        text = chr(key) if isinstance(key, int) and 32 <= key < 127 else key
        if self._reason is not None and not self._low:
            self._write(self._reason, key, text)
        elif key in _ENTER and not self._low:
            self._answer()
        elif (first := self._paged(key)) is not None:
            self._first = max(0, first)
        elif self._low:
            return
        elif self._choices:
            self._choose(key, text)
        elif self._offers("decide") and text in _DECIDE:
            self._reason = _Reason(_DECIDE[text], self._frame["ref"])
        elif key in (curses.KEY_UP, curses.KEY_DOWN):
            self._first = max(0, self._first + (1 if key == curses.KEY_DOWN else -1))

    def _paged(self, key: int | str) -> int | None:
        total = self._frame["requested"].get("window", (0, 0, 0))[2]
        return {curses.KEY_NPAGE: self._first + self._page, curses.KEY_PPAGE: self._first - self._page,
                curses.KEY_HOME: 0, curses.KEY_END: total}.get(key)

    def _choose(self, key: int | str, text: int | str) -> None:
        count, mark = len(self._choices), self._mark
        if key in (curses.KEY_UP, curses.KEY_DOWN):
            step = 1 if key == curses.KEY_DOWN else -1
            at = (0 if step > 0 else count - 1) if mark is None else min(max(mark + step, 0), count - 1)
        elif isinstance(text, str) and text in map(str, range(1, count + 1)):
            at = int(text) - 1
        else:
            return
        self._marked = self._frame["question"]["id"], at

    def _answer(self) -> None:
        if (mark := self._mark) is None:
            return
        question = self._frame["question"]
        owner.execute(self.session.local, "answer", {
            "question": question["id"], "epoch": question["epoch"], "operation": digest([question["id"], mark + 1]),
            "choice": question["choices"][mark]})
        self._marked = None

    def _write(self, reason: _Reason, key: int | str, text: int | str) -> None:
        if key in _ENTER:
            if reason.text.strip():
                owner.execute(self.session.local, "decide", {
                    "ref": dict(reason.ref), "action": reason.decision.value, "reason": reason.text.strip()})
                self._reason = None
        elif key in _DELETE:
            self._reason = replace(reason, text=reason.text[:-1])
        elif isinstance(text, str) and text.isprintable() and len((reason.text + text).encode()) <= LIMITS.decision_reason_bytes:
            self._reason = replace(reason, text=reason.text + text)

    def chord(self, stroke: str) -> None:
        return

    def back(self) -> bool:
        held = self._reason is not None or self._mark is not None
        self._reason = self._marked = None
        self.note = ""
        return held

    @property
    def keeps_enter(self) -> bool:
        return self._reason is not None or bool(self._choices)


def _tail(text: str, room: int) -> str:
    """The end of a line that is being written, so that the cursor stays on the screen."""
    kept = text
    while cell_width(kept) > room:
        kept = kept[1:]
    return kept


@dataclass(slots=True)
class ScriptPane:
    """The terminal's own pane for a block, so its rows, keys, message and errors are the same ones."""

    session: Session
    document: str
    worker: UiWorker | None = None
    note: str = ""
    _blocks: Blocks | None = None
    _sent: tuple[BlockId, str] | None = None

    def _open(self) -> Blocks | None:
        if self._blocks is None:
            result = blocks_handler(Command("blocks", "", None), self.session.client)
            if isinstance(result, OpenBlocks):
                self._blocks = result.pane
                self._blocks.worker = self.worker
                self._blocks.index = next((at for at, item in enumerate(result.pane.shown) if item.id == self.document), 0)
        return self._blocks

    def view(self, height: int) -> View:
        return View(height)

    def draw(self, frame: Mapping[str, object], width: int, height: int) -> list[Piece]:
        if (blocks := self._open()) is None:
            return [Piece(EMPTY, "muted")]
        rows = [Piece(str(row.content), str(row.style)) for row in blocks.rows(width, height - bool(self.note))]
        if blocks.finished:
            blocks.stay()
        return [*rows, *([Piece(self.note, "error")] if self.note else [])]

    @property
    def shown(self) -> BlockDocument | None:
        """The block on screen. Left, Right and Tab change which one that is."""
        return None if self._blocks is None else self._blocks.current

    def message(self) -> str | None:
        text = None if self._blocks is None else self._blocks.message
        if text is not None and self.shown is not None:
            self._sent = self.shown.id, text
        return text

    def added(self) -> None:
        self.note = ""
        if self._blocks is not None and self._sent is not None:
            self._blocks.taken(*self._sent)  # the block forgets the message that is in the box now, and no newer one
            self._sent = None

    def press(self, key: int | str, suspend: Callable[[], AbstractContextManager[None]]) -> None:
        if self._blocks is not None and (key not in _ENTER or self.keeps_enter):
            self.note = ""
            self._blocks.press(key)

    def back(self) -> bool:
        return self._blocks is not None and self._blocks.back()

    @property
    def keeps_enter(self) -> bool:
        return self._blocks is not None and self._blocks.typing

    def chord(self, stroke: str) -> None:
        if self._blocks is not None:
            self._blocks.chord(stroke)


def pane_for(session: Session, name: str) -> Pane:
    row = panels._block(session.snapshot()[1], name)
    match row["panel"]:
        case "excerpt":
            return ExcerptPane(session, name)
        case "script":
            return ScriptPane(session, row["document"])
        case _:
            return CardPane(session, name)


@dataclass(slots=True)
class Loop:
    """One pane on one terminal. A slow engine or Rex keeps the last picture and says `Reconnecting`."""

    session: Session
    name: str
    pane: Pane
    child: str
    passing: Callable[[Exception], bool]
    previous: str | None = None
    _drawn: tuple[object, ...] = ()
    _slow_since: float | None = None
    _sending: UiJob[Handed] | None = None

    def run(self, screen) -> None:
        keys = TerminalInput(sys.stdin.fileno())
        decoder = InputDecoder(script_keys=True)
        try:
            styles = palette(reported=ask_ground(keys))
            curses.curs_set(0)
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.pane.worker = UiWorker(lambda fn, *args, **kwargs: waking(pool.submit(fn, *args, **kwargs), keys.wake))
                while self._turn(screen, keys, decoder, styles):
                    pass
        finally:
            keys.close()

    def _turn(self, screen, keys: TerminalInput, decoder: InputDecoder, styles: Mapping[str, int]) -> bool:
        if (size := keys.window_size()) is not None and size != screen.getmaxyx():
            curses.resize_term(*size)
            screen.clearok(True)  # what was drawn for the old size may stand anywhere
            self._drawn = ()
        height, width = screen.getmaxyx()
        width, height = min(width, 200), min(height, 80)
        if width >= 20 and height >= 5 and not self.show(
                lambda pieces, wide, high: _paint(screen, pieces, styles, wide, high), width, height):
            return False
        keys.poll(min(filter(None, (_LOOK_MS, decoder.timeout_ms(time.monotonic())))))
        events = decode_batch(keys, decoder, time.monotonic) if keys.buf else (
            [(late, 0)] if (late := decoder.on_timeout(time.monotonic())) else [])
        for kind, stroke in events:
            match kind:
                case InputEventKind.EOF | InputEventKind.INTERRUPT | InputEventKind.DETACH:
                    return False
                case InputEventKind.CHORD:
                    self.chord(stroke)
                case InputEventKind.KEY:
                    self.key(screen, stroke)
                case InputEventKind.ESC:
                    self.back()
                case _:
                    continue
        return True

    def _look(self, width: int, height: int) -> tuple[View, Mapping[str, object], tuple[Piece, ...]]:
        """The panel and the pane's own lines. What the panel offers decides how many lines are left for it, so look twice."""
        self._sent()
        view, seen = self.pane.view(height), None
        while True:
            frame = panels.inspect(self.session, self.name, width=width, height=view.height, first=view.first)
            pieces = tuple(self.pane.draw(frame, width, height))
            if seen is not None or (wanted := self.pane.view(height)) == view:
                return view, frame, pieces
            view, seen = wanted, view

    def show(self, paint: Paint, width: int, height: int) -> bool:
        """Draw what stands now and attest it. False when the panel is gone."""
        try:
            try:
                view, frame, pieces = self._look(width, height)
            except ValueError as error:
                if str(error) == "block_missing":
                    return False
                raise
            if (pieces, width, height) != self._drawn:
                paint(pieces, width, height)
                self._drawn = (pieces, width, height)
            self.previous = frame["frame"]
            try:
                panels.present(self.session, self.name, "rex", frame["frame"], width, view.height, display=self.child,
                               first=view.first)
            except ValueError as error:
                if str(error) != "redraw_required":
                    raise
            self._slow_since = None
        except (OSError, ValueError) as error:
            now = time.monotonic()
            self._slow_since = now if self._slow_since is None else self._slow_since
            if not self.passing(error) or now - self._slow_since >= LIMITS.rex_panel_reconnect_seconds:
                raise
            paint((*self._drawn[0][:height - 1], Piece("Reconnecting", "muted")) if self._drawn
                  else (Piece("Reconnecting", "muted"),), width, height)
            self._drawn = ()
        return True

    def chord(self, stroke: str) -> None:
        self._act(lambda: self.pane.chord(stroke))

    def back(self) -> None:
        self.pane.back()
        self._drawn = ()

    def key(self, screen, stroke: int | str) -> None:
        key = stroke
        if isinstance(stroke, str) and not is_composer_text(stroke):
            if not stroke.isascii():
                return
            key = ord(stroke)
        if key not in _ENTER or self.pane.keeps_enter:
            self._act(lambda: self.pane.press(key, lambda: _suspended(screen)))
            self._drawn = ()
        elif self._sending is None:
            self._act(self._send)

    def _send(self) -> None:
        if (text := self.pane.message()) is not None:
            client = self.session.client
            self._sending = self.pane.worker.submit(CallKind.DAEMON, hand_draft, client.state, client.run, text)

    def _sent(self) -> None:
        """The message is in the box, or it is still here and the pane says why."""
        if self._sending is None or (outcome := self._sending.outcome()) is PENDING:
            return
        self._sending = None
        match outcome:
            case Done(value=Handed.ADDED):
                self.pane.added()
            case Done(value=handed):
                self.pane.note = _NOT_ADDED[handed]
            case Failed(cause=cause):
                self.pane.note = _NOT_ADDED[Handed.NO_TERMINAL] if isinstance(cause, PanelUnavailable) else f"Not added · {cause}"

    def leave(self) -> None:
        """This display shows the panel no longer."""
        if self.previous is not None:
            with suppress(ValueError, OSError):
                panels.detach(self.session, self.name, self.previous)

    def _act(self, act: Callable[[], None]) -> None:
        """A key that the panel refuses leaves the panel as it is and says so in one line."""
        try:
            act()
        except (OSError, ValueError) as error:
            self.pane.note = refusal_words(str(error)).capitalize()


def waking(future: Future, wake: Callable[[], None]) -> Future:
    future.add_done_callback(lambda _future: wake())
    return future


@contextmanager
def _suspended(screen) -> Iterator[None]:
    """Another program has the terminal until the block ends. This pane never asked for the mouse, so it gets none back."""
    curses.def_prog_mode()
    os.write(sys.stdout.fileno(), b"\x1b[?2004l")
    curses.endwin()
    try:
        yield
    finally:
        os.write(sys.stdout.fileno(), b"\x1b[?2004h")
        curses.reset_prog_mode()
        screen.clearok(True)


def _advance(text: str) -> int:
    """The cells curses moves by. It counts each code point, so a joined emoji is wider for it than on the screen."""
    return sum(render_char(char)[1] for char in text)


def _within(text: str, room: int) -> str:
    """TEXT without the end that curses would put on the next line."""
    if _advance(text) <= room:
        return text
    kept = ""
    for cluster, _ in graphemes(text):
        if _advance(kept + cluster) > room:
            break
        kept += cluster
    return kept


def _paint(screen, pieces: tuple[Piece, ...], styles: Mapping[str, int], width: int, height: int) -> None:
    screen.erase()
    for y, piece in enumerate(pieces[:height]):
        plain, at, x = styles.get(piece.role, 0), 0, 0
        parts = []
        for mark in piece.marks:
            parts += [(piece.text[at:mark.start], plain), (piece.text[mark.start:mark.end], styles.get("brand", 0) | curses.A_BOLD)]
            at = mark.end
        for text, attributes in (*parts, (piece.text[at:], plain)):
            if fitted := _within(fit_cells(text, max(0, width - 1 - x)), width - 1 - x):
                screen.addstr(y, x, fitted, attributes)
                x += _advance(fitted)
        if piece.role == "selection":  # the chosen row is one band, as it is in the terminal
            screen.addstr(y, x, " " * max(0, width - 1 - x), plain)
    screen.refresh()


def show(session: Session, name: str, child: str, passing: Callable[[Exception], bool]) -> None:
    loop = Loop(session, name, pane_for(session, name), child, passing)
    try:
        run_curses(loop.run, state_dir=session.client.state)
    except KeyboardInterrupt:
        return
    finally:
        loop.leave()
