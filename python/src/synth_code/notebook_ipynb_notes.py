"""Note cells of a Jupyter notebook as blocks, and back.

A block holds at most `notebook_project_max_text` characters; a Jupyter cell has no such limit. A
longer note cell becomes consecutive blocks whose texts, put together, are the cell. Export puts
the parts together again while they are untouched and still follow each other. A part someone
edited, moved or left without its neighbour is exported as a cell of its own.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from .limits import LIMITS
from .notebook_outline import block_metadata
from .notebook_project import Block, new_id

__all__ = ("note_blocks", "note_runs", "split_note")

_PART: Final = "ipynb_part"
# Where a long text may be cut, best first. The marks stay with the text before the cut.
_BOUNDARIES: Final = (("\n\n", "\r\n\r\n"), ("\n",), (" ", "\t"))


@dataclass(frozen=True, slots=True)
class _Part:
    """Which part of which imported cell a block was made from."""

    notebook_sha256: str
    cell_index: int
    index: int
    text_sha256: str

    @classmethod
    def of(cls, block: Block) -> _Part | None:
        """None for a block that is no untouched part of a split cell."""
        metadata = block_metadata(block)
        part, provenance = metadata.get(_PART), metadata.get("ipynb_provenance")
        if not isinstance(part, dict) or not isinstance(provenance, dict):
            return None
        notebook, cell = provenance.get("notebook_sha256"), provenance.get("cell_index")
        index, text = part.get("index"), part.get("text_sha256")
        if not isinstance(notebook, str) or type(cell) is not int or type(index) is not int:
            return None
        return cls(notebook, cell, index, text) if text == _sha256(block.text) else None

    def follows(self, before: _Part) -> bool:
        same_cell = (self.notebook_sha256, self.cell_index) == (before.notebook_sha256, before.cell_index)
        return same_cell and self.index == before.index + 1


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _cut(text: str, start: int, end: int) -> int:
    """The last paragraph, line or word boundary in START..END, or END when there is none."""
    for marks in _BOUNDARIES:
        found = [at + len(mark) for mark in marks if (at := text.rfind(mark, start, end)) >= 0]
        if found:
            return max(found)
    return end


def split_note(text: str, limit: int = LIMITS.notebook_project_max_text) -> tuple[str, ...]:
    """TEXT in parts of at most LIMIT characters, which put together are TEXT."""
    parts: list[str] = []
    start = 0
    while len(text) - start > limit:
        cut = _cut(text, start, start + limit)
        parts.append(text[start:cut])
        start = cut
    return (*parts, text[start:])


def note_blocks(text: str, kind: str, provenance: Mapping[str, object]) -> Iterator[Block]:
    """The blocks of one imported note cell."""
    parts = split_note(text)
    for index, part in enumerate(parts):
        metadata: dict[str, object] = {"ipynb_provenance": dict(provenance), "ipynb_kind": kind}
        if len(parts) > 1:
            metadata[_PART] = {"index": index, "count": len(parts), "text_sha256": _sha256(part)}
        encoded = json.dumps(metadata, sort_keys=True, separators=(",", ":"), allow_nan=False)
        yield Block(id=new_id(), text=part, metadata=encoded)


def note_runs(blocks: Sequence[Block]) -> Iterator[tuple[Block, ...]]:
    """BLOCKS in order, one group for each cell to export."""
    run: list[Block] = []
    last: _Part | None = None
    for block in blocks:
        part = _Part.of(block)
        if run and not (part is not None and last is not None and part.follows(last)):
            yield tuple(run)
            run = []
        run.append(block)
        last = part
    if run:
        yield tuple(run)
