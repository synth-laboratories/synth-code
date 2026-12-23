"""Takes one change back and leaves what was written after it."""

from __future__ import annotations

from typing import Any

from .notebook_outline import block_metadata
from .notebook_project import Block, Page, ProjectSnapshot

__all__ = ["StepChanged", "take_back"]

_LINKS = "notebook_links"


class StepChanged(ValueError):
    """What the change left is not there any more."""


def _said(block: Block | None) -> Any:
    """What a person put in the line. Where its links lead is worked out again by itself."""
    if block is None:
        return None
    return block.text, {key: value for key, value in block_metadata(block).items() if key != _LINKS}


def _shape(page: Page) -> list[tuple[str, Any]]:
    return [(block.id, block_metadata(block).get("parent_id")) for block in page.blocks]


def _page(now: Page, before: Page, after: Page) -> Page:
    if before == after:
        return now
    if before.title != after.title and now.title != after.title:
        raise StepChanged(now.id)
    moved = _shape(before) != _shape(after)
    if moved and _shape(now) != _shape(after):
        raise StepChanged(now.id)
    old, new, held = ({block.id: block for block in page.blocks} for page in (before, after, now))
    for name in old.keys() | new.keys():
        if _said(old.get(name)) != _said(new.get(name)) and _said(held.get(name)) != _said(new.get(name)):
            raise StepChanged(now.id)
    blocks = []
    for block in (before if moved else now).blocks:
        here, was, became = held.get(block.id), old.get(block.id, block), new.get(block.id)
        # The line is as the change left it, though something else may have worked out its links anew since.
        undone = here is None or here == became or _said(was) != _said(became)
        blocks.append(was if undone else here)
    return Page(now.id, before.title if before.title != after.title else now.title, tuple(blocks))


def take_back(now: ProjectSnapshot, before: ProjectSnapshot, after: ProjectSnapshot) -> tuple[Page, ...]:
    """The pages of NOW without the change from BEFORE to AFTER. All of it goes, or StepChanged is raised."""
    old, new = ({page.id: page for page in snapshot.pages} for snapshot in (before, after))
    pages = []
    for page in now.pages:
        was, became = old.get(page.id), new.get(page.id)
        if was is not None and became is not None:
            pages.append(_page(page, was, became))
        elif became is None:
            if was is not None:
                raise StepChanged(page.id)
            pages.append(page)
        elif page.title != became.title or [_said(b) for b in page.blocks] != [_said(b) for b in became.blocks]:
            raise StepChanged(page.id)
    held = {page.id for page in now.pages}
    for place, page in enumerate(before.pages):
        if page.id in new and page.id not in held:
            if page != new[page.id]:
                raise StepChanged(page.id)
        elif page.id not in new:
            pages.insert(place, page)
    if any(page.id not in held and page.id not in old for page in after.pages):
        raise StepChanged(now.project_id)
    return tuple(pages)
