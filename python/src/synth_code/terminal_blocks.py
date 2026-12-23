"""One focused block in the owner terminal: `/blocks` opens it, and it has the keys while it is open.

The pane draws the document that `refresh_session_panels` publishes and never keeps rows of its own. A key
that the pane shows runs the person's script on the UI worker. Pasted text never arrives here: the terminal's
decoder gives it as paste events, which no mode receives. A draft goes into the message only on the person's
Enter, and the block forgets it then.
"""
from __future__ import annotations

import curses
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from secrets import token_hex
from time import monotonic
from typing import Final, TypeAlias, assert_never

from .block_document import BlockDocument, LineKind, documents, stamp
from .block_keys import BoundKey, chord
from .block_lua import ScriptReport, check, press_key
from .block_store import BlockStore, surface_id
from .blocks import CALL_SCHEMA, Block, BlockId, BlockRefused, MethodName, visible
from .cells import fit_cells
from .client import Client, bound_workspace
from .commands import Command, Overlay
from .limits import LIMITS
from .panel_script_sources import ScriptStamp, gather, script_stamp
from .render_types import Row
from .surface_graph import ActorKind, SurfaceRecord
from .surface_runtime import refresh_session_panels
from .transcript_wrap import wrap_text
from .ui_worker import PENDING, CallKind, Done, UiJob, UiWorker, WorkerBusy

__all__ = ["Blocks", "OpenBlocks", "PanelNames", "blocks_handler", "open_row"]

EMPTY: Final = "No blocks · Ask for a table or a chart"
_STYLE = {LineKind.TITLE: "brand", LineKind.ROW: "detail", LineKind.SELECTED: "selection", LineKind.DRAFT: "detail",
          LineKind.NOTE: "error"}
_ENTER: Final = (10, 13)
# The key a Mac calls Delete, and the key every other keyboard calls Delete.
_DELETE: Final = (8, 127, curses.KEY_BACKSPACE, curses.KEY_DC)
_DRAFT_KEYS: Final = "Enter add to message · Delete dismiss"


@dataclass(frozen=True, slots=True)
class _Press:
    keys: str


@dataclass(frozen=True, slots=True)
class _Step:
    """Select the row after or before the selected one."""

    block: BlockId
    by: int


@dataclass(frozen=True, slots=True)
class _DropDraft:
    """Take this proposed message off the block. A newer one stays: the person has not seen it."""

    block: BlockId
    text: str


@dataclass(frozen=True, slots=True)
class _Look:
    """Publish what the agent wrote since the last document, and load the script again when it was edited."""

    edited: bool


_Act: TypeAlias = _Press | _Step | _DropDraft | _Look


@dataclass(frozen=True, slots=True)
class _Result:
    """What one act left to show. `report` is there when the scripts were loaded again."""

    notes: tuple[str, ...] = ()
    report: ScriptReport | None = None


def _call(blocks: BlockStore, block: Block, method: MethodName, **args: str) -> None:
    blocks.call(surface_id(block.id), {
        "schema": CALL_SCHEMA, "call_id": token_hex(8), "data_revision": block.data_revision,
        "method": method.value, "args": args,
    }, actor=ActorKind.HUMAN)


def _step(blocks: BlockStore, act: _Step) -> None:
    block = blocks.read(act.block)
    rows = visible(block)
    if not rows:
        return
    places = {row.id: place for place, row in enumerate(rows)}
    at = places.get(block.view.selected)
    place = (0 if act.by > 0 else len(rows) - 1) if at is None else (at + act.by) % len(rows)
    _call(blocks, block, MethodName.SELECT, row=rows[place].id)


def _drop_draft(blocks: BlockStore, act: _DropDraft) -> None:
    block = blocks.read(act.block)
    if block.view.draft == act.text:
        _call(blocks, block, MethodName.DROP_DRAFT)


def _written(state: Path) -> tuple[int, int] | None:
    """Changes when the runtime writes its journal."""
    try:
        info = (state / "journal.sqlite-wal").stat()
    except FileNotFoundError:
        return None
    return info.st_mtime_ns, info.st_size


def _run(client: Client, act: _Act) -> _Result:
    """Apply one key on the UI worker. The document on disk holds the result before this returns."""
    notes: list[str] = []

    def call(blocks: BlockStore) -> None:
        try:
            match act:
                case _Press(keys=keys):
                    found = gather(bound_workspace(client))
                    notes.extend(item.note() for item in press_key(blocks, keys, found).diagnostics)
                case _Step():
                    _step(blocks, act)
                case _DropDraft():
                    _drop_draft(blocks, act)
                case _Look():
                    pass
                case _:
                    assert_never(act)
        except BlockRefused as refused:
            notes.append(str(refused))

    root = refresh_session_panels(client, call=call)
    if isinstance(act, _Look) and act.edited:
        report = check(gather(bound_workspace(client)), root)
        return _Result(_notes(report), report)
    return _Result(tuple(notes))


def _notes(report: ScriptReport) -> tuple[str, ...]:
    return tuple(item.note() for item in report.diagnostics)


def _wrapped(text: str, width: int) -> list[str]:
    """At most the lines a short pane can give a proposed message. The message box shows all of it."""
    lines = [part for line in text.splitlines() for part in wrap_text(line, max(1, width))]
    kept = lines[:LIMITS.block_draft_lines]
    if len(lines) > len(kept):
        kept[-1] = fit_cells(kept[-1], max(1, width - 2)) + " …"
    return kept


@dataclass(frozen=True, slots=True)
class _Parts:
    """What one block has to show: its table, whose first `head` lines are no rows, a message, and what went wrong."""

    table: tuple[Row, ...]
    head: int
    draft: tuple[Row, ...]
    errors: tuple[Row, ...]

    @property
    def least(self) -> int:
        """The lines that a key's name never takes: the title, one row, the message and the errors."""
        return min(LIMITS.block_kept_lines, len(self.table)) + len(self.draft) + len(self.errors)


def _parts(document: BlockDocument, notes: tuple[str, ...], width: int) -> _Parts:
    table: list[Row] = []
    draft: list[Row] = []
    wrong: list[str] = []
    for line in document.lines(datetime.now(UTC)):
        match line.kind:
            case LineKind.DRAFT:
                draft = [*(Row(_STYLE[line.kind], text) for text in _wrapped(line.text, width)), Row("muted", _DRAFT_KEYS)]
            case LineKind.NOTE:
                wrong.append(line.text)
            case LineKind.TITLE | LineKind.ROW | LineKind.SELECTED:
                table.append(Row(_STYLE[line.kind], line.text))
            case _:
                assert_never(line.kind)
    # The block and the last key can both name the same failure.
    errors = [Row(_STYLE[LineKind.NOTE], text) for note in dict.fromkeys((*wrong, *notes))
              for text in wrap_text(note, max(1, width))]
    rows = 0 if document.block is None else len(visible(document.block))
    return _Parts(tuple(table), max(1, len(table) - rows), tuple(draft), tuple(errors))


def _window(parts: _Parts, room: int) -> list[Row]:
    """The lines of the table that fit. A selected row further down takes the place of the rows above it."""
    table = parts.table
    chosen = next((at for at, row in enumerate(table) if row.style == _STYLE[LineKind.SELECTED]), None)
    if chosen is None or chosen < room or room < 2:
        return list(table[:room])
    head = parts.head if parts.head < room else 1
    return [*table[:head], *table[chosen + 1 - (room - head):chosen + 1]]


def _shortened(draft: tuple[Row, ...], room: int, width: int) -> tuple[Row, ...]:
    """The first lines of a proposed message, and its keys while there are two lines."""
    if len(draft) <= room or room <= 0:
        return draft[:max(0, room)]
    said = max(1, room - 1)
    last = draft[said - 1]
    if said < len(draft) - 1:
        last = Row(last.style, fit_cells(str(last.content), max(1, width - 2)) + " …")
    return (*draft[:said - 1], last, *draft[-1:][:room - said])


def _drawn(parts: _Parts, room: int, width: int) -> list[Row]:
    """The rows first, then the message the block proposes with its two keys, then what went wrong."""
    # A long table gives way first. Its title and one row stay, so a message always stands beside the row it is about.
    said = len(parts.draft) + len(parts.errors)
    drawn = _window(parts, max(room - said, min(LIMITS.block_kept_lines, len(parts.table), room - bool(said)), 1))
    left = room - len(drawn)
    errors = parts.errors[:max(left - len(parts.draft), min(1, left - bool(parts.draft)), 0)]
    draft = _shortened(parts.draft, left - len(errors), width)
    spare = left - len(draft) - len(errors)
    for group in (draft, errors):
        if group and spare > 0:
            drawn, spare = [*drawn, Row("blank", "")], spare - 1
        drawn = [*drawn, *group]
    return drawn[:room]


@dataclass(slots=True)
class Blocks:
    client: Client
    root: Path
    workspace: Path
    shown: tuple[BlockDocument, ...]
    report: ScriptReport
    worker: UiWorker | None = None
    index: int = 0
    notes: tuple[str, ...] = ()
    outcome: str = "Viewed blocks"
    # A command opened the pane, so its line in the talk says how the pane ended. A panel's row has no such line.
    by_command: bool = True
    _keys: dict[str, BoundKey] = field(default_factory=dict)
    _stamp: tuple[int, int, int] | None = None
    _script: ScriptStamp = ()
    _job: UiJob[_Result] | None = None
    _waiting: deque[_Act] = field(default_factory=deque)
    _seen: tuple[int, int] | None = None
    _looked: float = 0.0
    _looking: bool = False
    _act: _Act | None = None
    _adding: bool = False

    @property
    def finished(self) -> bool:
        """The draft is in the message and off the block, so the message has the keys."""
        return self._adding and self._job is None and not self._waiting

    @property
    def current(self) -> BlockDocument | None:
        return self.shown[self.index % len(self.shown)] if self.shown else None

    @property
    def message(self) -> str | None:
        """What Enter adds to the message now."""
        offered = self.shown and not self._adding and not self._choosing
        return self.shown[self.index % len(self.shown)].draft if offered else None

    @property
    def _choosing(self) -> bool:
        """A key that can choose another row is on its way, so the message on screen may no longer be the one meant."""
        return any(isinstance(act, _Step | _Press) for act in (self._act, *self._waiting))

    def taken(self, block: BlockId, text: str) -> None:
        """TEXT of BLOCK is in the message now, so the block stops proposing it. A newer one stays."""
        self._submit(_DropDraft(block, text))
        self._adding, self.outcome = True, "Added to message"

    def stay(self) -> None:
        """A display of its own keeps the block after its message went to the terminal."""
        self._adding = False

    def rows(self, width: int, height: int) -> list[Row]:
        """The document as it is now, and only the script keys that fit are live."""
        self._settle()
        self._look()
        self._reload()
        if not self.shown:
            self._keys = {}
            return [Row("muted", EMPTY)]
        self.index %= len(self.shown)
        document = self.shown[self.index]
        room = max(0, height - 1)
        parts = _parts(document, self.notes, width)
        keys = self.report.keys[:max(0, room - parts.least)]
        self._keys = {key.keys: key for key in keys}
        drawn = _drawn(parts, max(1, room - len(keys)), width)
        if keys and len(drawn) + len(keys) < room:
            drawn.append(Row("blank", ""))
        return [*drawn, *(Row("muted", key.text()) for key in keys)]

    def press(self, key: int | str) -> str | None:
        """One plain key: the pane's own. A script never receives it. The text that goes into the message, or None."""
        if not self.shown:
            return None
        here = self.shown[self.index % len(self.shown)]
        match key:
            case curses.KEY_UP | curses.KEY_DOWN:
                self._submit(_Step(here.id, -1 if key == curses.KEY_UP else 1))
            case curses.KEY_LEFT | curses.KEY_RIGHT | 9:
                self.index += -1 if key == curses.KEY_LEFT else 1
            case _ if (text := self.message) is not None and key in _ENTER:
                self.taken(here.id, text)
                return text
            case _ if (text := self.message) is not None and key in _DELETE:
                self._submit(_DropDraft(here.id, text))
        return None

    def chord(self, stroke: str) -> None:
        """One Alt chord. It reaches the script only when the pane shows it."""
        if (keys := chord(stroke)) in self._keys:
            self._submit(_Press(keys))

    def _submit(self, act: _Act) -> None:
        assert self.worker is not None  # `terminal_modes.open_mode` gives it before the first frame.
        if self._job is not None:
            # A held arrow key must not outlive the hand that holds it.
            if len(self._waiting) < LIMITS.block_keys_waiting:
                self._waiting.append(act)
            return
        self._act, self._looking = act, isinstance(act, _Look)
        try:
            self._job = self.worker.submit(CallKind.DAEMON, _run, self.client, act)
        except WorkerBusy as busy:
            self._act = None
            self.notes = (str(busy),)

    def _settle(self) -> None:
        if self._job is None:
            return
        outcome = self._job.outcome()
        if outcome is PENDING:
            return
        self._job = self._act = None
        if not isinstance(outcome, Done):
            self.notes = (str(outcome),)
        elif not self._looking or outcome.value.report is not None:
            self.notes, self.report = outcome.value.notes, outcome.value.report or self.report
        if self.notes and not self._looking:
            self._adding = False  # The block still proposes the message, and the note says why.
        if self._waiting:
            self._submit(self._waiting.popleft())

    def _look(self) -> None:
        """Ask for the agent's new rows, but never ahead of a key."""
        now = monotonic()
        if self._job is not None or now - self._looked < LIMITS.block_look_seconds:
            return
        self._looked, written, script = now, _written(self.client.state), script_stamp(self.workspace)
        if written != self._seen or script != self._script:
            edited, self._seen, self._script = script != self._script, written, script
            self._submit(_Look(edited))

    def _reload(self) -> None:
        now = stamp(self.root)
        if now == self._stamp:
            return
        self._stamp, self.shown = now, documents(self.root)


class PanelNames:
    """Which panels the bar names. One that the person opened in this terminal is known, so its name leaves the bar."""

    def __init__(self) -> None:
        self._opened: set[str] = set()

    def unopened(self, panels: Iterable[SurfaceRecord], mode: object) -> tuple[SurfaceRecord, ...]:
        """PANELS without those that were open here, in MODE or before it."""
        if isinstance(mode, Blocks) and mode.shown:
            self._opened.add(surface_id(mode.shown[mode.index % len(mode.shown)].id))
        return tuple(panel for panel in panels if panel.surface_id not in self._opened)


@dataclass(frozen=True, slots=True)
class OpenBlocks(Overlay):
    """`/blocks` opened its pane. A client without a key loop shows ``text``."""

    pane: Blocks


def blocks_handler(command: Command, client: Client) -> Overlay | OpenBlocks:
    """`/blocks [ID]`: this session's blocks, with the keys the person's script bound."""
    if client.viewer is not None:
        raise ValueError("Blocks require the owner terminal")
    root = refresh_session_panels(client)
    shown = () if root is None else documents(root)
    if root is None or not shown:
        return Overlay(EMPTY)
    names = [document.id for document in shown]
    if command.rest and command.rest not in names:
        raise ValueError(f"No block {command.rest} · {', '.join(names)}")
    workspace = bound_workspace(client)
    saved = script_stamp(workspace)
    report = check(gather(workspace), root)
    index = names.index(command.rest) if command.rest else 0
    text = "\n".join(line.text for line in shown[index].lines(datetime.now(UTC)))
    pane = Blocks(client, root, workspace, shown, report, index=index, notes=_notes(report), _script=saved)
    return OpenBlocks(text, pane)


def open_row(panel: str, client: Client) -> Overlay | OpenBlocks:
    """The pane of the panel whose row in the talk was opened."""
    result = blocks_handler(Command("blocks", panel), client)
    if isinstance(result, OpenBlocks):
        result.pane.by_command = False
    return result
