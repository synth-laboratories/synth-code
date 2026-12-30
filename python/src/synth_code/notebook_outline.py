"""Local outline editing and question promotion (SUB-868)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any

from synth_code.notebook_authorship import AUTHORSHIP_KEY, Authoring, joined, with_authors
from synth_code.notebook_links import LinkState, NotebookLinks, pages_named
from synth_code.notebook_outline_ops import (
    MovePosition,
    compute_bulk_delete,
    compute_bulk_indent,
    compute_bulk_move,
    compute_bulk_outdent,
    compute_move_block,
    format_markdown_outline,
)
from synth_code.notebook_project import (
    Block,
    NotebookProject,
    Page,
    ProjectSnapshot,
    new_id,
)

from .limits import LIMITS

__all__ = [
    "MovePosition",
    "OutlineEditor",
    "OutlineError",
    "OutlineErrorCode",
    "block_metadata",
    "today_title",
]

_MAX_DEPTH = LIMITS.notebook_outline_max_depth
_MAX_BLOCKS = LIMITS.notebook_outline_max_blocks
_MAX_HISTORY = LIMITS.notebook_outline_max_history
_PLAIN_METADATA = frozenset(
    {"parent_id", "collapsed", "notebook_links", "author", "created_at", "roam_author", "roam_created_at_ms"}
    | {AUTHORSHIP_KEY}
)


class OutlineErrorCode(StrEnum):
    """Which rule of an outline a request breaks. The app shows the code as words, so each one names its rule."""

    MISSING = "missing_outline_target"
    CONFLICT = "outline_conflict"
    LIMIT = "outline_limit"
    # What is stored does not read as an outline.
    BLOCK_DATA = "unreadable_block_data"
    PARENT_DATA = "unreadable_parent_of_a_block"
    APART_FROM_PARENT = "block_apart_from_its_parent"
    BLOCK_TWICE = "block_twice_on_one_page"
    # A step that has no place to go.
    PAGE_NAME = "page_name_missing"
    CARET = "caret_outside_the_block"
    NO_NEXT = "no_next_block_to_merge"
    ABOVE_CHANGED = "another_block_is_above"
    NO_PREVIOUS = "no_block_above_to_nest_under"
    TOP_LEVEL = "block_already_at_the_top_level"
    NOT_SIBLING = "blocks_have_different_parents"
    INTO_ITSELF = "block_cannot_go_into_itself"
    MOVE_PLACE = "unknown_place_for_a_move"
    NO_SELECTION = "no_blocks_selected"
    NO_HISTORY = "no_edit_to_restore"
    DAY_TAKEN = "the_day_has_another_page"
    PASTED_LEVEL = "pasted_line_skips_a_level"
    PASTED_SCRIPT = "pasted_text_has_a_script"
    PASTED_ACTIVE = "pasted_text_has_active_content"
    PASTED_NOTHING = "pasted_text_is_empty"
    PASTE_PLACE = "no_block_to_paste_under"
    ATTACHMENT = "unknown_question_attachment"
    NOT_QUESTION = "block_is_not_a_question"


class OutlineError(ValueError):
    def __init__(self, code: OutlineErrorCode, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


def today_title(day: date | None = None) -> str:
    return (day if day is not None else datetime.now().astimezone().date()).isoformat()


def block_metadata(block: Block) -> dict[str, Any]:
    if not block.metadata:
        return {}
    try:
        value = json.loads(block.metadata)
    except (ValueError, RecursionError) as exc:
        raise OutlineError(OutlineErrorCode.BLOCK_DATA, "invalid block metadata") from exc
    if not isinstance(value, dict):
        raise OutlineError(OutlineErrorCode.BLOCK_DATA, "expected block metadata object")
    return value


def _metadata_update(block: Block, **changes: Any) -> Block:
    data = block_metadata(block)
    data.update(changes)
    return replace(block, metadata=json.dumps(data, sort_keys=True, separators=(",", ":")))


def _capture(text: str, parent_id: str | None, *, author: str | None = None) -> Block:
    return _metadata_update(
        Block(new_id(), text),
        parent_id=parent_id,
        created_at=datetime.now(UTC).isoformat(),
        author=author,
    )


def _question(
    original: Block,
    author: str | None,
    assumptions: Sequence[str] = (),
    subquestions: Sequence[str] = (),
    possible_answers: Sequence[str] = (),
    contrary_evidence: Sequence[str] = (),
    change_conditions: Sequence[str] = (),
) -> dict[str, Any]:
    provenance = block_metadata(original)
    return {
        "status": "open",
        "assumptions": list(assumptions),
        "author": provenance.get("roam_author", provenance.get("author")) or author,
        "created_at": provenance.get(
            "roam_created_at_ms",
            provenance.get("created_at", datetime.now(UTC).isoformat()),
        ),
        "promoted_at": datetime.now(UTC).isoformat(),
        "subquestions": list(subquestions),
        "possible_answers": list(possible_answers),
        "contrary_evidence": list(contrary_evidence),
        "change_conditions": list(change_conditions),
        "attachments": [],
    }


def _joined(left: Block, right: Block, authoring: Authoring) -> Block:
    """LEFT with RIGHT's text, references and page bindings. A question or a widget is never joined away."""
    kept, gone = block_metadata(left), block_metadata(right)
    if gone.keys() - _PLAIN_METADATA:
        raise OutlineError(OutlineErrorCode.CONFLICT, "the joined block has research metadata")
    bindings = {**(gone.get("notebook_links") or {}), **(kept.get("notebook_links") or {})}
    if any(bindings[token] != target for token, target in (gone.get("notebook_links") or {}).items()):
        raise OutlineError(OutlineErrorCode.CONFLICT, "one title is bound to two pages")
    merged = replace(left, references=tuple(dict.fromkeys((*left.references, *right.references))))
    merged = with_authors(merged, joined(authoring.said(left), authoring.said(right)))
    return _metadata_update(merged, notebook_links=bindings) if bindings else merged


def _parent(block: Block) -> str | None:
    parent = block_metadata(block).get("parent_id")
    if parent is not None and not isinstance(parent, str):
        raise OutlineError(OutlineErrorCode.PARENT_DATA, "invalid parent identity")
    return parent


def _depths(blocks: Sequence[Block]) -> dict[str, int]:
    if len(blocks) > _MAX_BLOCKS:
        raise OutlineError(OutlineErrorCode.LIMIT, "too many outline blocks")
    trail: list[str] = []
    depths: dict[str, int] = {}
    for block in blocks:
        parent = _parent(block)
        if parent is None:
            trail.clear()
        else:
            if parent not in trail:
                raise OutlineError(OutlineErrorCode.APART_FROM_PARENT, "noncontiguous or missing parent")
            while trail[-1] != parent:
                trail.pop()
        if block.id in depths:
            raise OutlineError(OutlineErrorCode.BLOCK_TWICE, "duplicate block")
        depth = len(trail)
        if depth > _MAX_DEPTH:
            raise OutlineError(OutlineErrorCode.LIMIT, "outline depth")
        depths[block.id] = depth
        trail.append(block.id)
    return depths


def _subtree_end(blocks: Sequence[Block], index: int) -> int:
    depths = _depths(blocks)
    depth = depths[blocks[index].id]
    end = index + 1
    while end < len(blocks) and depths[blocks[end].id] > depth:
        end += 1
    return end


class OutlineEditor:
    """A revision-fenced editor. Persist every change and keep bounded session undo/redo."""

    def __init__(
        self, project: NotebookProject, *, change_id: str | None = None, authoring: Authoring | None = None
    ) -> None:
        """With a CHANGE_ID the editor makes one change, and the project can say later whether it was made.

        AUTHORING says who writes. Without it nothing written here counts as anybody's.
        """
        self.project = project
        self.authoring = authoring or Authoring()
        self._change_id = change_id
        self.snapshot = project.read()
        for page in self.snapshot.pages:
            _depths(page.blocks)
        self._undo: list[ProjectSnapshot] = []
        self._redo: list[ProjectSnapshot] = []

    def today(self, day: date | None = None) -> Page:
        title = today_title(day)
        groups = [page for page in self.snapshot.pages if page.title == title]
        if len(groups) > 1:
            raise OutlineError(OutlineErrorCode.CONFLICT, "multiple daily pages")
        if groups:
            return groups[0]
        return self.create_page(title)

    def capture_today(
        self, text: str, day: date | None = None, *, author: str | None = None
    ) -> Block:
        title = today_title(day)
        matches = [page for page in self.snapshot.pages if page.title == title]
        if len(matches) > 1:
            raise OutlineError(OutlineErrorCode.CONFLICT, "multiple daily pages")
        if matches:
            return self.append_block(matches[0].id, text, author=author)
        block = self.authoring.new(_capture(text, None, author=author))
        self._save((*self.snapshot.pages, Page(new_id(), title, (block,))))
        return block

    def capture_plot_question(
        self,
        *,
        title: str,
        identity: str,
        text: str,
        selection: dict[str, Any],
    ) -> tuple[str, str]:
        """Add a question and the exact plotted range in a single fenced save."""
        daily = [page for page in self.snapshot.pages if page.title == title]
        if len(daily) > 1:
            raise OutlineError(OutlineErrorCode.CONFLICT, "multiple daily pages")
        page = daily[0] if daily else Page(new_id(), title, ())
        block = self.authoring.new(replace(_capture(text, None), id=identity))
        question = _question(block, None)
        question["attachments"].append(
            {
                "kind": "experiment",
                "reference": "cell:" + selection["action_id"],
            }
        )
        block = _metadata_update(block, question=question, plot_selection=selection)
        if len(block.metadata) > 65536:
            raise OutlineError(OutlineErrorCode.LIMIT, "plot selection too large")
        if daily:
            self._replace_page(replace(page, blocks=(*page.blocks, block)))
        else:
            self._save((*self.snapshot.pages, replace(page, blocks=(block,))))
        return page.id, block.id

    def create_page(self, title: str) -> Page:
        if not title.strip():
            raise OutlineError(OutlineErrorCode.PAGE_NAME, "empty page title")
        page = Page(new_id(), title, ())
        self._save((*self.snapshot.pages, page))
        return page

    def create_linked_page(self, page_id: str, block_id: str, token: str) -> Page:
        """The page that a link of a block names and that is not there yet, as one change of the project.

        A link that names a page which is gone keeps the id of that page. The link of this block is bound to the
        page that opens, because a person asked for it here. No other block changes.
        """
        source = self.page(page_id)
        index = self._index(source, block_id)
        links = NotebookLinks(self.snapshot)
        link = next((item for item in links.links_from(block_id) if item.token == token), None)
        if link is None or link.kind != "page" or link.state is not LinkState.MISSING:
            raise OutlineError(OutlineErrorCode.CONFLICT, "link does not wait for a page")
        title = links.reading(link, len(token))
        if not title:
            raise OutlineError(OutlineErrorCode.PAGE_NAME, "empty page title")
        same = pages_named(self.snapshot, title)
        if len(same) > 1:
            raise OutlineError(OutlineErrorCode.CONFLICT, "more than one page has this title")
        opened = same[0] if same else Page(new_id(), title, ())
        pages = self.snapshot.pages if same else (*self.snapshot.pages, opened)
        block = source.blocks[index]
        bindings = block_metadata(block).get("notebook_links") or {}
        if token in bindings or "|" in token:
            target = {"project_id": self.snapshot.project_id, "target_id": opened.id}
            bound = _metadata_update(block, notebook_links={**bindings, token: target})
            changed = replace(source, blocks=(*source.blocks[:index], bound, *source.blocks[index + 1 :]))
            pages = tuple(changed if page.id == page_id else page for page in pages)
        self._save(pages)
        return opened

    def write_pages(self, pages: Sequence[Page]) -> None:
        """Make PAGES the pages of the notebook, as one change that one undo takes back."""
        self._save(pages)

    def rename_page(self, page_id: str, title: str) -> Page:
        if not title.strip():
            raise OutlineError(OutlineErrorCode.PAGE_NAME, "empty page title")
        self.page(page_id)
        # Resolve old title tokens before the rename becomes visible.
        links = NotebookLinks(self.snapshot)
        pages = tuple(
            replace(
                page,
                title=title if page.id == page_id else page.title,
                blocks=tuple(self._bind(links, block) for block in page.blocks),
            )
            for page in self.snapshot.pages
        )
        self._save(pages)
        return self.page(page_id)

    def delete_page(self, page_id: str) -> None:
        """Take a page out of the project. Its revision keeps it, and the change that did it can be taken back.

        A link to it is bound to it first, so it reads as missing and never leads to a later page of that name.
        """
        self.page(page_id)
        links = NotebookLinks(self.snapshot)
        sources = {link.source.block_id for link in links.backlinks(page_id)}
        self._save(
            tuple(
                replace(page, blocks=tuple(self._bind(links, b) if b.id in sources else b for b in page.blocks))
                for page in self.snapshot.pages
                if page.id != page_id
            )
        )

    def page(self, page_id: str) -> Page:
        for page in self.snapshot.pages:
            if page.id == page_id:
                return page
        raise OutlineError(OutlineErrorCode.MISSING, "page")

    def append_block(
        self,
        page_id: str,
        text: str,
        *,
        parent_id: str | None = None,
        author: str | None = None,
    ) -> Block:
        page = self.page(page_id)
        block = self.authoring.new(_capture(text, parent_id, author=author))
        index = len(page.blocks)
        if parent_id is not None:
            index = _subtree_end(page.blocks, self._index(page, parent_id))
        self._replace_page(
            replace(page, blocks=(*page.blocks[:index], block, *page.blocks[index:]))
        )
        return block

    def capture_at(
        self, page_id: str, text: str, *, target_id: str | None, position: MovePosition | str
    ) -> Block:
        """TEXT as one new block at a place of a page, in one save. Without a target it is the last block."""
        if target_id is None:
            return self.append_block(page_id, text)
        page = self.page(page_id)
        block = self.authoring.new(_capture(text, None))
        self._replace_page(
            replace(page, blocks=compute_move_block((*page.blocks, block), block.id, target_id, position))
        )
        return block

    def edit_text(self, page_id: str, block_id: str, text: str) -> Block:
        page = self.page(page_id)
        index = self._index(page, block_id)
        block = self.authoring.edited(page.blocks[index], text)
        self._replace_block(page, index, block)
        return block

    def split_block(
        self,
        page_id: str,
        block_id: str,
        offset: int,
        *,
        edited_text: str | None = None,
    ) -> Block:
        page = self.page(page_id)
        index = self._index(page, block_id)
        original = page.blocks[index]
        if edited_text is not None:
            original = self.authoring.edited(original, edited_text, offset)
        if not 0 <= offset <= len(original.text):
            raise OutlineError(OutlineErrorCode.CARET, "caret offset")
        end = _subtree_end(page.blocks, index)
        left_said, right_said = self.authoring.said(original).split(offset)
        left = with_authors(original, left_said)
        right = _metadata_update(
            Block(new_id(), original.text[offset:]), parent_id=_parent(original)
        )
        provenance = {
            key: value
            for key, value in block_metadata(original).items()
            if key in {"author", "created_at", "roam_author", "roam_created_at_ms"}
        }
        right = _metadata_update(right, **provenance)
        # A moved title token still points to the same page after a rename.
        bindings = block_metadata(original).get("notebook_links")
        if bindings:
            right = _metadata_update(right, notebook_links=bindings)
        right = with_authors(right, right_said)
        blocks = (
            *page.blocks[:index],
            left,
            *page.blocks[index + 1 : end],
            right,
            *page.blocks[end:],
        )
        self._replace_page(replace(page, blocks=blocks))
        return right

    def merge_next(self, page_id: str, block_id: str) -> Block:
        page = self.page(page_id)
        index = self._index(page, block_id)
        end = _subtree_end(page.blocks, index)
        left = page.blocks[index]
        if end == len(page.blocks) or _parent(page.blocks[end]) != _parent(left):
            raise OutlineError(OutlineErrorCode.NO_NEXT, "no next sibling")
        right = page.blocks[end]
        right_end = _subtree_end(page.blocks, end)
        children = tuple(
            _metadata_update(block, parent_id=left.id) if _parent(block) == right.id else block
            for block in page.blocks[end + 1 : right_end]
        )
        merged = _joined(left, right, self.authoring)
        blocks = (
            *page.blocks[:index],
            merged,
            *page.blocks[index + 1 : end],
            *children,
            *page.blocks[right_end:],
        )
        self._replace_page(replace(page, blocks=blocks))
        return merged

    def join_above(
        self, page_id: str, block_id: str, above_id: str, *, edited_text: str | None = None
    ) -> Block:
        """Put a block's text after the block shown above it. Its children keep their order and depth."""
        page = self.page(page_id)
        blocks = page.blocks
        index, above_index = self._index(page, block_id), self._index(page, above_id)
        above = blocks[above_index]
        above_end = _subtree_end(blocks, above_index)
        folded = block_metadata(above).get("collapsed") is True
        if index != above_index + 1 and not (folded and index == above_end):
            raise OutlineError(OutlineErrorCode.ABOVE_CHANGED, "the block above is another one")
        block = blocks[index]
        if edited_text is not None:
            block = self.authoring.edited(block, edited_text)
        end = _subtree_end(blocks, index)
        merged = _joined(above, block, self.authoring)
        depths = _depths(blocks)
        keeper = above
        while depths[keeper.id] > depths[block.id]:
            keeper = blocks[self._index(page, _parent(keeper) or "")]
        if keeper is above and (end > index + 1 or _parent(block) == above.id):
            # What was on the page stays on it: a fold opens for new children, or comes along with them.
            has_children = above_end > above_index + 1
            merged = _metadata_update(
                merged,
                collapsed=not has_children and block_metadata(block).get("collapsed") is True,
            )
        children = tuple(
            _metadata_update(child, parent_id=keeper.id) if _parent(child) == block.id else child
            for child in blocks[index + 1 : end]
        )
        self._replace_page(
            replace(
                page,
                blocks=(*blocks[:above_index], merged, *blocks[above_index + 1 : index], *children, *blocks[end:]),
            )
        )
        return merged

    def delete_block(self, page_id: str, block_id: str) -> None:
        page = self.page(page_id)
        index = self._index(page, block_id)
        end = _subtree_end(page.blocks, index)
        self._replace_page(replace(page, blocks=(*page.blocks[:index], *page.blocks[end:])))

    def set_collapsed(self, page_id: str, block_id: str, collapsed: bool) -> Block:
        page = self.page(page_id)
        index = self._index(page, block_id)
        block = _metadata_update(page.blocks[index], collapsed=collapsed)
        self._replace_block(page, index, block)
        return block

    def visible_blocks(self, page_id: str, *, zoom_id: str | None = None) -> tuple[Block, ...]:
        page = self.page(page_id)
        depths = _depths(page.blocks)
        start, end = 0, len(page.blocks)
        if zoom_id is not None:
            start = self._index(page, zoom_id)
            end = _subtree_end(page.blocks, start)
        result = []
        hidden_below = None
        for block in page.blocks[start:end]:
            depth = depths[block.id]
            if hidden_below is not None and depth > hidden_below:
                continue
            hidden_below = None
            result.append(block)
            if block_metadata(block).get("collapsed") is True and block.id != zoom_id:
                hidden_below = depth
        return tuple(result)

    def indent(self, page_id: str, block_id: str) -> Block:
        page = self.page(page_id)
        index = self._index(page, block_id)
        parent = _parent(page.blocks[index])
        for previous in reversed(page.blocks[:index]):
            if _parent(previous) == parent:
                block = _metadata_update(page.blocks[index], parent_id=previous.id)
                self._replace_block(page, index, block)
                return block
            if previous.id == parent:
                break
        raise OutlineError(OutlineErrorCode.NO_PREVIOUS, "no previous sibling")

    def outdent(self, page_id: str, block_id: str) -> Block:
        page = self.page(page_id)
        index = self._index(page, block_id)
        end = _subtree_end(page.blocks, index)
        parent_id = _parent(page.blocks[index])
        if parent_id is None:
            raise OutlineError(OutlineErrorCode.TOP_LEVEL, "root block")
        parent_index = self._index(page, parent_id)
        parent_end = _subtree_end(page.blocks, parent_index)
        block = _metadata_update(page.blocks[index], parent_id=_parent(page.blocks[parent_index]))
        blocks = (
            *page.blocks[:index],
            *page.blocks[end:parent_end],
            block,
            *page.blocks[index + 1 : end],
            *page.blocks[parent_end:],
        )
        self._replace_page(replace(page, blocks=blocks))
        return block

    def move(self, page_id: str, block_id: str, *, after_id: str) -> None:
        page = self.page(page_id)
        index = self._index(page, block_id)
        end = _subtree_end(page.blocks, index)
        anchor = self._index(page, after_id)
        if index <= anchor < end or _parent(page.blocks[index]) != _parent(page.blocks[anchor]):
            raise OutlineError(OutlineErrorCode.NOT_SIBLING, "move requires another sibling")
        subtree = page.blocks[index:end]
        remaining = (*page.blocks[:index], *page.blocks[end:])
        target = next(position for position, block in enumerate(remaining) if block.id == after_id)
        destination = _subtree_end(remaining, target)
        self._replace_page(
            replace(
                page,
                blocks=(*remaining[:destination], *subtree, *remaining[destination:]),
            )
        )

    def move_block(
        self,
        page_id: str,
        block_id: str,
        *,
        target_id: str,
        position: MovePosition | str,
    ) -> Block:
        page = self.page(page_id)
        updated = compute_move_block(page.blocks, block_id, target_id, position)
        self._replace_page(replace(page, blocks=updated))
        current = self.page(page_id)
        return current.blocks[self._index(current, block_id)]

    def bulk_indent(self, page_id: str, block_ids: Sequence[str]) -> tuple[Block, ...]:
        page = self.page(page_id)
        updated = compute_bulk_indent(page.blocks, block_ids)
        self._replace_page(replace(page, blocks=updated))
        return self.page(page_id).blocks

    def bulk_outdent(self, page_id: str, block_ids: Sequence[str]) -> tuple[Block, ...]:
        page = self.page(page_id)
        updated = compute_bulk_outdent(page.blocks, block_ids)
        self._replace_page(replace(page, blocks=updated))
        return self.page(page_id).blocks

    def bulk_move(
        self,
        page_id: str,
        block_ids: Sequence[str],
        *,
        target_id: str,
        position: MovePosition | str,
    ) -> tuple[Block, ...]:
        page = self.page(page_id)
        updated = compute_bulk_move(page.blocks, block_ids, target_id, position)
        self._replace_page(replace(page, blocks=updated))
        return self.page(page_id).blocks

    def bulk_delete(self, page_id: str, block_ids: Sequence[str]) -> tuple[str, ...]:
        page = self.page(page_id)
        remaining, removed = compute_bulk_delete(page.blocks, block_ids)
        self._replace_page(replace(page, blocks=remaining))
        return removed

    def format_markdown_outline(self, page_id: str, block_ids: Sequence[str]) -> str:
        return format_markdown_outline(self.page(page_id).blocks, block_ids)

    @property
    def undo_depth(self) -> int:
        return len(self._undo)

    @property
    def redo_depth(self) -> int:
        return len(self._redo)

    def paste_outline(self, page_id: str, lines: str) -> tuple[Block, ...]:
        page = self.page(page_id)
        added: list[Block] = []
        parents: list[str] = []
        # Only a line end starts a block. Other separators, as text copied from a web page has, stay in its text:
        # counted as line ends they broke the nesting the app had just made.
        for line in lines.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            if not line.strip(" \t"):
                continue
            body = line.lstrip("\t")
            depth = len(line) - len(body)
            if depth > _MAX_DEPTH:
                raise OutlineError(OutlineErrorCode.LIMIT, "outline depth")
            if depth > len(parents):
                raise OutlineError(OutlineErrorCode.PASTED_LEVEL, "invalid pasted nesting")
            body = body.removeprefix("- ")
            parent_id = parents[depth - 1] if depth else None
            block = _capture(body, parent_id)
            added.append(block)
            parents[depth:] = [block.id]
            if len(added) + len(page.blocks) > _MAX_BLOCKS:
                raise OutlineError(OutlineErrorCode.LIMIT, "too many pasted blocks")
        if added:
            added = list(self.authoring.pasted(added))
            self._replace_page(replace(page, blocks=(*page.blocks, *added)))
        return tuple(added)

    def promote_question(
        self,
        page_id: str,
        block_id: str,
        *,
        assumptions: Sequence[str] = (),
        subquestions: Sequence[str] = (),
        possible_answers: Sequence[str] = (),
        contrary_evidence: Sequence[str] = (),
        change_conditions: Sequence[str] = (),
        author: str | None = None,
    ) -> Block:
        page = self.page(page_id)
        index = self._index(page, block_id)
        original = page.blocks[index]
        if "question" in block_metadata(original):
            return original
        question = _question(
            original,
            author,
            assumptions,
            subquestions,
            possible_answers,
            contrary_evidence,
            change_conditions,
        )
        promoted = _metadata_update(original, question=question)
        self._replace_block(page, index, promoted)
        return promoted

    def attach_question_work(
        self, page_id: str, block_id: str, *, kind: str, reference: str
    ) -> Block:
        if kind not in {"proof", "experiment", "contrary", "failed"} or not reference:
            raise OutlineError(OutlineErrorCode.ATTACHMENT, "invalid research attachment")
        page = self.page(page_id)
        index = self._index(page, block_id)
        original = page.blocks[index]
        question = block_metadata(original).get("question")
        if not isinstance(question, dict) or not isinstance(question.get("attachments"), list):
            raise OutlineError(OutlineErrorCode.NOT_QUESTION, "question attachment target")
        attachment = {"kind": kind, "reference": reference}
        if attachment in question["attachments"]:
            return original
        question["attachments"].append(attachment)
        updated = _metadata_update(original, question=question)
        self._replace_block(page, index, updated)
        return updated

    def undo(self) -> ProjectSnapshot:
        return self._restore(self._undo, self._redo)

    def redo(self) -> ProjectSnapshot:
        return self._restore(self._redo, self._undo)

    def _restore(
        self, source: list[ProjectSnapshot], target: list[ProjectSnapshot]
    ) -> ProjectSnapshot:
        if not source:
            raise OutlineError(OutlineErrorCode.NO_HISTORY, "empty edit history")
        previous = source[-1]
        current = self.snapshot
        self.snapshot = self.project.save(
            current.revision, title=previous.title, pages=previous.pages
        )
        source.pop()
        self._remember(target, current)
        return self.snapshot

    @staticmethod
    def _remember(history: list[ProjectSnapshot], snapshot: ProjectSnapshot) -> None:
        history.append(snapshot)
        if len(history) > _MAX_HISTORY:
            history.pop(0)

    @staticmethod
    def _index(page: Page, block_id: str) -> int:
        for index, block in enumerate(page.blocks):
            if block.id == block_id:
                return index
        raise OutlineError(OutlineErrorCode.MISSING, "block")

    def _replace_block(self, page: Page, index: int, block: Block) -> None:
        self._replace_page(
            replace(page, blocks=(*page.blocks[:index], block, *page.blocks[index + 1 :]))
        )

    def _replace_page(self, page: Page) -> None:
        _depths(page.blocks)
        self._save(
            tuple(page if current.id == page.id else current for current in self.snapshot.pages)
        )

    @staticmethod
    def _bind(links: NotebookLinks, block: Block) -> Block:
        bound = links.bind(block.id)
        if (
            "notebook_links" not in block_metadata(block)
            and not block_metadata(bound)["notebook_links"]
        ):
            return block
        return bound

    def _save(self, pages: Sequence[Page]) -> None:
        current = self.snapshot
        if tuple(pages) == current.pages:
            return
        # Persist resolved IDs on the edit that created a link. A later duplicate
        # title or external rename must not make it point to another page.
        original = {block.id: block for page in current.pages for block in page.blocks}
        changed = {
            block.id
            for page in pages
            for block in page.blocks
            if original.get(block.id) != block
            and (
                any(mark in block.text for mark in ("[[", "#", "::"))
                or "notebook_links" in block_metadata(block)
            )
        }
        if changed:
            links = NotebookLinks(replace(current, pages=tuple(pages)))
            pages = tuple(
                replace(
                    page,
                    blocks=tuple(
                        self._bind(links, block) if block.id in changed else block
                        for block in page.blocks
                    ),
                )
                for page in pages
            )
        self.snapshot = self.project.save(
            current.revision, title=current.title, pages=pages, change_id=self._change_id
        )
        self._remember(self._undo, current)
        self._redo.clear()
