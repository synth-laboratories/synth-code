"""How a view lives in a notebook block, and how review sees a view edit.

The block's text is the view's title and the rest sits under its ``view`` metadata, so a
rename in the ordinary editor renames the view.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from enum import StrEnum

from .limits import LIMITS
from .notebook_outline import block_metadata
from .notebook_project import Block, Page, new_id
from .notebook_views_codec import decode_view, encode_view, view_revision
from .notebook_views_schema import View, ViewError, ViewErrorCode, ViewStage
from .notebook_views_store import dump

__all__ = ("ViewEdit", "capture_edit", "find_view", "holds_view", "read_view", "review_text", "strict_json", "write_view")

_KEY = "view"
_METADATA_MAX = LIMITS.notebook_views_document_metadata_max


class ViewEdit(StrEnum):
    CREATE = "create"
    UPDATE = "update"


def holds_view(block: Block) -> bool:
    return _KEY in block_metadata(block)


def read_view(block: Block) -> View:
    stored = block_metadata(block).get(_KEY)
    if not isinstance(stored, dict) or "title" in stored:
        raise ViewError(ViewErrorCode.INVALID, ViewStage.DECODE, "block holds no view")
    return decode_view({**stored, "title": block.text})


def write_view(block: Block | None, view: View) -> Block:
    stored = encode_view(view)
    title = stored.pop("title")
    assert isinstance(title, str)
    base = Block(new_id(), title) if block is None else block
    metadata = dump({**block_metadata(base), _KEY: stored})
    if len(metadata) > _METADATA_MAX:
        raise ViewError(ViewErrorCode.TOO_LARGE, ViewStage.DECODE, "view does not fit in one block")
    return replace(base, text=title, metadata=metadata)


def find_view(pages: Sequence[Page], view_id: object) -> tuple[Page, Block, View]:
    for page in pages:
        for block in page.blocks:
            if block.id == view_id and holds_view(block):
                return page, block, read_view(block)
    raise ViewError(ViewErrorCode.MISSING, ViewStage.RESOLVE, "no view has this ID")


def strict_json(raw: str) -> object:
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate key")
        return result

    try:
        return json.loads(raw, object_pairs_hook=unique)
    except (ValueError, RecursionError) as exc:
        raise ViewError(
            ViewErrorCode.INVALID, ViewStage.DECODE, "view edit is not JSON", cause=type(exc).__name__
        ) from exc


def capture_edit(pages: Sequence[Page], target: str, after: str) -> tuple[str, Block | None, Block]:
    """Page, block before and block after. A new view joins the page of its target block."""
    edit = strict_json(after)
    if not isinstance(edit, dict) or edit.get("operation") not in {str(item) for item in ViewEdit}:
        raise ViewError(ViewErrorCode.INVALID, ViewStage.REVIEW, "view edit needs a create or update operation")
    if edit["operation"] == ViewEdit.CREATE:
        if set(edit) != {"operation", "view"}:
            raise ViewError(ViewErrorCode.INVALID, ViewStage.REVIEW, "invalid create fields")
        for page in pages:
            if any(block.id == target for block in page.blocks):
                return page.id, None, write_view(None, decode_view(edit["view"]))
        raise ViewError(ViewErrorCode.MISSING, ViewStage.REVIEW, "no block has this ID")
    if set(edit) != {"operation", "expected_revision", "view"}:
        raise ViewError(ViewErrorCode.INVALID, ViewStage.REVIEW, "invalid update fields")
    page, block, current = find_view(pages, target)
    if edit["expected_revision"] != view_revision(current):
        raise ViewError(ViewErrorCode.CHANGED, ViewStage.REVIEW, "view changed since it was read")
    return page.id, block, write_view(block, decode_view(edit["view"]))


def review_text(block: Mapping[str, object]) -> str:
    """One line per part, so a review shows what a view edit changes."""
    metadata = str(block["metadata"])
    text = str(block["text"])
    stored = json.loads(metadata).get(_KEY) if metadata else None
    if not isinstance(stored, dict):
        return text
    lines = [text]
    for part in ("sources", "controls", "blocks", "actions"):
        lines.extend(f"{part[:-1]} {_line(item)}" for item in stored.get(part, []))
    return "\n".join(lines)


def _line(item: Mapping[str, object]) -> str:
    return " · ".join(f"{key} {value if isinstance(value, str) else dump(value)}" for key, value in sorted(item.items()))
