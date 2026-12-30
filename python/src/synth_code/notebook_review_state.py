"""What a review compares: its errors, and the state of a block without the record of who wrote it."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, replace
from enum import StrEnum
from typing import Any

from .notebook_authorship import AuthoredText, with_authors, without_authors
from .notebook_project import Block, Page

__all__ = (
    "ReviewError", "ReviewErrorCode", "block_state", "block_wire", "find_block", "find_page", "is_state", "put_block",
    "without_record",
)


class ReviewErrorCode(StrEnum):
    INVALID = "invalid_review"
    MISSING = "missing_review_target"
    CONFLICT = "review_target_changed"
    REFUSED = "review_grant_refused"
    RECOVERY = "review_recovery_required"
    STORAGE = "review_storage_error"
    LIMIT = "review_limit_exceeded"
    UNDO_CONCURRENT_EDIT = "review_undo_concurrent_edit_refused"
    REWRITE = "review_rewrite_refused"


class ReviewError(ValueError):
    def __init__(self, code: ReviewErrorCode, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def find_page(pages: Sequence[Page], page_id: str) -> Page:
    for page in pages:
        if page.id == page_id:
            return page
    raise ReviewError(ReviewErrorCode.MISSING, "review page")


def find_block(pages: Sequence[Page], block_id: str) -> tuple[Page, Block]:
    for page in pages:
        for block in page.blocks:
            if block.id == block_id:
                return page, block
    raise ReviewError(ReviewErrorCode.MISSING, "review block")


def block_wire(block: Block) -> dict[str, Any]:
    """A block as a review keeps and compares it. A review is about words, so who wrote them does not make it stale."""
    result = asdict(without_authors(block))
    result["references"] = list(block.references)
    return result


def block_state(pages: Sequence[Page], edit: Mapping[str, Any]) -> dict[str, Any]:
    if edit["before"]["block"] is None:
        page = find_page(pages, edit["after"]["page"])
        identifier = edit["after"]["block"]["id"]
        for candidate_page in pages:
            for block in candidate_page.blocks:
                if block.id == identifier:
                    return {"page": candidate_page.id, "block": block_wire(block)}
        return {"page": page.id, "block": None}
    page, block = find_block(pages, edit["target"])
    return {"page": page.id, "block": block_wire(block)}


def without_record(stored: Mapping[str, Any]) -> Mapping[str, Any]:
    """A stored state as this version compares it. Reviews made by 0.0.7 hold the record of the writers as well."""
    if (block := stored.get("block")) is None:
        return stored
    metadata = without_authors(Block(block["id"], "", metadata=block["metadata"])).metadata
    return {**stored, "block": {**block, "metadata": metadata}}


def is_state(live: Mapping[str, Any], stored: Mapping[str, Any]) -> bool:
    """Whether a target is as a review holds it."""
    return live == stored or live == without_record(stored)


def put_block(
    pages: tuple[Page, ...], page_id: str, block_id: str, wire: Mapping[str, Any] | None, said: AuthoredText | None
) -> tuple[Page, ...]:
    """The pages with the block as WIRE has it and as SAID records it, in its place or last. Without WIRE it is gone."""
    updated = None
    if wire is not None:
        updated = Block(wire["id"], wire["text"], tuple(wire["references"]), wire["metadata"])
        if said is not None:
            updated = with_authors(updated, said)
    result = []
    for page in pages:
        if page.id != page_id:
            result.append(page)
            continue
        found = any(block.id == block_id for block in page.blocks)
        blocks = [updated if block.id == block_id else block for block in page.blocks]
        if not found:
            blocks.append(updated)
        result.append(replace(page, blocks=tuple(block for block in blocks if block is not None)))
    return tuple(result)
