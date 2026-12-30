"""A page and the link that names it, made together from the line a person writes in."""

from __future__ import annotations

import json
from dataclasses import replace

from .notebook_links import new_page_name, pages_named
from .notebook_outline import OutlineEditor, OutlineError, OutlineErrorCode, block_metadata
from .notebook_project import Page, new_id

__all__ = ["link_new_page"]


def link_new_page(editor: OutlineEditor, page_id: str, block_id: str, text: str, typed: str) -> Page:
    """Write TEXT, which links to the page TYPED, into a block and make that page, as one change.

    A page of that name that somebody made meanwhile is linked. No other link changes, but one in this block that
    kept the id of a page that is gone leads to the page that is made here.
    """
    same = pages_named(editor.snapshot, typed.strip())
    if len(same) > 1:
        raise OutlineError(OutlineErrorCode.CONFLICT, "more than one page has this title")
    name = same[0].title if same else new_page_name(editor.snapshot, typed)
    token = f"[[{typed.strip()}]]"
    if name is None or token not in text:
        raise OutlineError(OutlineErrorCode.PAGE_NAME, "no link to a page of this name")
    source = editor.page(page_id)
    block = next((item for item in source.blocks if item.id == block_id), None)
    if block is None:
        raise OutlineError(OutlineErrorCode.MISSING, "block")
    opened = same[0] if same else Page(new_id(), name, ())
    metadata = block_metadata(block)
    target = {"project_id": editor.snapshot.project_id, "target_id": opened.id}
    metadata["notebook_links"] = {**(metadata.get("notebook_links") or {}), token: target}
    bound = replace(block, metadata=json.dumps(metadata, sort_keys=True, separators=(",", ":")))
    linked = editor.authoring.edited(bound, text)
    changed = replace(source, blocks=tuple(linked if item.id == block_id else item for item in source.blocks))
    pages = tuple(changed if page.id == page_id else page for page in editor.snapshot.pages)
    editor.write_pages(pages if same else (*pages, opened))
    return opened
