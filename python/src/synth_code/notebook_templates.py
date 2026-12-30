"""Templates as Roam keeps them: a line tagged `roam/templates`, whose children are what is inserted."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, replace

from .limits import LIMITS
from .notebook_authorship import AUTHORSHIP_KEY
from .notebook_limited import cut_text
from .notebook_links import NotebookLinks
from .notebook_outline import OutlineEditor, OutlineError, OutlineErrorCode, block_metadata
from .notebook_outline_paste import ParsedPasteBlock, build_pasted_blocks
from .notebook_project import Block

__all__ = ["Template", "insert_template", "templates"]

_PAGE = "roam/templates"
_COPIED = ("collapsed", "notebook_links", AUTHORSHIP_KEY)


@dataclass(frozen=True, slots=True)
class Template:
    block_id: str
    name: str
    lines: tuple[Block, ...]


def _under(blocks: Sequence[Block], top: Block) -> tuple[Block, ...]:
    """The lines below TOP. A page keeps a line after its parent."""
    known = {top.id}
    lines = []
    for block in blocks:
        if block_metadata(block).get("parent_id") in known:
            known.add(block.id)
            lines.append(block)
    return tuple(lines)


def _name(index: NotebookLinks, block: Block) -> str | None:
    """The words of the line without its tag, or None when it has no tag."""
    for link in index.links_from(block.id):
        # The tag counts whether or not its page is there, as it does for a graph from Roam.
        if link.kind == "page" and index.reading(link, len(link.token)).casefold() == _PAGE:
            text = index.reading_text(block.id, LIMITS.notebook_excerpt_chars)
            name = " ".join(text.replace("#" + _PAGE, " ").replace(_PAGE, " ").split())
            return cut_text(name, LIMITS.notebook_title_chars)
    return None


def templates(index: NotebookLinks) -> tuple[Template, ...]:
    """What can be inserted, in the order of the notebook. A tagged line with no name or no children is only a line."""
    found = []
    for page in index.snapshot.pages:
        for block in page.blocks:
            if _PAGE not in block.text.casefold():
                continue
            name = _name(index, block)
            if name and (lines := _under(page.blocks, block)):
                found.append(Template(block.id, name, lines))
    return tuple(found)


def insert_template(
    editor: OutlineEditor, page_id: str, template_id: str, *, anchor_id: str | None, inside: bool
) -> Block:
    """Put the lines of a template after a line, or as its last children, as one change. Returns the first of them.

    Every line gets its own id. A name that is bound to a page stays bound to it. An empty line at the caret gives
    its place to the template.
    """
    index = NotebookLinks(editor.snapshot)
    template = next((item for item in templates(index) if item.block_id == template_id), None)
    if template is None:
        raise OutlineError(OutlineErrorCode.MISSING, "template")
    depths = {template.block_id: -1}
    parsed = []
    for line in template.lines:
        depths[line.id] = depths[block_metadata(line)["parent_id"]] + 1
        parsed.append(ParsedPasteBlock(text=line.text, depth=depths[line.id]))
    page = editor.page(page_id)
    blocks, created = build_pasted_blocks(page.blocks, parsed, anchor_block_id=anchor_id, as_children=inside)
    copies = {}
    for made, line in zip(created, template.lines, strict=True):
        metadata = block_metadata(made)
        metadata |= {key: value for key, value in block_metadata(line).items() if key in _COPIED}
        copies[made.id] = replace(made, metadata=json.dumps(metadata, sort_keys=True, separators=(",", ":")))
    anchor = next((block for block in page.blocks if block.id == anchor_id), None)
    gives_way = (
        anchor is not None
        and not inside
        and not anchor.text.strip()
        and "question" not in block_metadata(anchor)
        and not _under(page.blocks, anchor)
        and not index.backlinks(anchor.id)
    )
    kept = (copies.get(block.id, block) for block in blocks if not (gives_way and block.id == anchor_id))
    editor._replace_page(replace(page, blocks=tuple(kept)))
    return copies[created[0].id]
