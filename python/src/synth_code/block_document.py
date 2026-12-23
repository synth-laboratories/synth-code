"""The published document of a session's blocks, and its text form.

`refresh_session_panels` writes one file. The Mac app draws it, and every terminal draws it here: the Synth Code
terminal, `synth-code blocks show`, and a Rex pane that runs either. So one block has the same rows, view and
state on each of them.
"""
from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from time import sleep
from typing import Final

from .block_standing import BLOCK_STANDING, BlockState, Standing
from .block_store import VIEW_RESET, SurfaceId, block_id, restore
from .block_view import SELECTED, block_lines, heading, lost_line
from .blocks import Block, BlockCode, BlockId, BlockRefused, Stage, describe
from .client import Client
from .limits import LIMITS
from .terminal_output import print_text

__all__ = ["DOCUMENT", "BlockDocument", "DocumentLine", "LineKind", "documents", "show", "stamp"]

DOCUMENT: Final = "mac_pill_surfaces.json"


class LineKind(StrEnum):
    TITLE = "title"
    ROW = "row"
    SELECTED = "selected"
    DRAFT = "draft"
    NOTE = "note"


@dataclass(frozen=True, slots=True)
class DocumentLine:
    kind: LineKind
    text: str


@dataclass(frozen=True, slots=True)
class BlockDocument:
    """One block as every surface shows it. `block` is None when its saved view cannot be read."""

    id: BlockId
    title: str
    state: BlockState
    block: Block | None
    notes: tuple[str, ...] = ()

    def to_json(self) -> dict[str, object]:
        return {"id": self.id, "title": self.title, **self.state.to_json(),
                "block": None if self.block is None else describe(self.block), "notes": list(self.notes)}

    def lines(self, now: datetime) -> tuple[DocumentLine, ...]:
        title = self.title if self.block is None else heading(self.block)
        head = DocumentLine(LineKind.TITLE, f"{title} · {self.state.text(now)}")
        rows = () if self.block is None else tuple(
            DocumentLine(LineKind.SELECTED if text.startswith(SELECTED) else LineKind.ROW, text)
            for text in block_lines(self.block))
        lost = () if self.block is None else tuple(DocumentLine(LineKind.NOTE, text) for text in lost_line(self.block))
        draft = () if self.draft is None else (DocumentLine(LineKind.DRAFT, f"Draft · {self.draft}"),)
        return (head, *rows, *lost, *draft, *(DocumentLine(LineKind.NOTE, _note(note)) for note in self.notes))

    @property
    def draft(self) -> str | None:
        """The message the block proposes. The person adds it or dismisses it."""
        return None if self.block is None else self.block.view.draft


def _note(note: str) -> str:
    """A note is one line in words. The store keeps the code of the one it writes itself."""
    return "View reset · The saved one cannot be read" if note.startswith(VIEW_RESET) else note


def stamp(root: Path) -> tuple[int, int, int] | None:
    """Changes when the document does. The file is replaced, never written in place."""
    try:
        info = (root / DOCUMENT).stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def documents(root: Path) -> tuple[BlockDocument, ...]:
    """Every block that is shown now, in the order of the document."""
    try:
        descriptor = os.open(root / DOCUMENT, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return ()
    with os.fdopen(descriptor, encoding="utf-8") as saved:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("invalid_panel_snapshot")
        projection = json.load(saved)
    return tuple(_document(window) for window in projection["windows"]
                 if BLOCK_STANDING in window["content"]["payload"])


def _document(window: Mapping[str, Mapping[str, object]]) -> BlockDocument:
    content, title = window["content"], window["header"]["title"]
    surface, payload = SurfaceId(window["surface_id"]), content["payload"]
    state, notes = BlockState.decode(payload[BLOCK_STANDING]), tuple(content["diagnostics"])
    try:
        return BlockDocument(block_id(surface), title, state, restore(surface, title, payload), notes)
    except BlockRefused as refused:
        unread = BlockState(Standing.UNAVAILABLE)
        return BlockDocument(block_id(surface), title, unread, None, (*notes, str(refused)))


def _find(client: Client, wanted: BlockId) -> BlockDocument | None:
    from .surface_runtime import refresh_session_panels

    root = refresh_session_panels(client)
    return None if root is None else next((item for item in documents(root) if item.id == wanted), None)


def show(client: Client, wanted: BlockId, *, follow: bool, as_json: bool) -> str:
    """Draw one block as plain text. With `follow`, draw it again each time it changes, until it is removed."""
    def draw(document: BlockDocument) -> str:
        if as_json:
            return json.dumps(document.to_json(), ensure_ascii=True)
        return "\n".join(line.text for line in document.lines(datetime.now(UTC)))

    found = _find(client, wanted)
    if found is None:
        raise BlockRefused(BlockCode.BLOCK_MISSING, Stage.FIND, f"No block {wanted}")
    if not follow:
        return draw(found)
    drawn: str | None = None
    while found is not None:
        # The text also changes with the clock: "just now" does not stay.
        if (text := draw(found)) != drawn:
            if not as_json:
                print("\x1b[H\x1b[2J", end="")
            print_text(text)
            sys.stdout.flush()
            drawn = text
        sleep(LIMITS.block_look_seconds)
        found = _find(client, wanted)
    raise BlockRefused(BlockCode.BLOCK_REMOVED, Stage.FIND, f"{wanted} was removed")
