"""Puts a page back as it was in an earlier version. This is one more save, so the present page stays in the history.

Only the owner's app has it. The page comes back whole, with the names and the metadata of its lines. A claim, a
proposal or a reference that stands on a line keeps its name, and finds the line again when the line is back.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import Any

from .notebook_history import HistoryError, history_restore_preview
from .notebook_links import NotebookLinks
from .notebook_outline import OutlineEditor, OutlineErrorCode, today_title
from .notebook_page_access import end_restored_access, restored_access
from .notebook_project import NotebookProject, Page, ProjectError, ProjectErrorCode, ProjectSnapshot

__all__ = ("RestoreRefusal", "is_day", "restore_page", "restore_preview")

_PARAMS = frozenset({"page_id", "target_revision", "expected_current_revision", "approval_digest"})


class RestoreRefusal(StrEnum):
    PAGE_DELETED = "page_deleted"  # its own way back is Deleted pages
    LINES_AWAY = "lines_on_another_page"
    LINES_FROM = "lines_from_another_page"
    DAY_TAKEN = OutlineErrorCode.DAY_TAKEN.value
    NOT_SEEN = "preview_missing"


@dataclass(frozen=True, slots=True)
class _Restore:
    now: ProjectSnapshot
    then: ProjectSnapshot
    page: Page | None
    target: Page

    @classmethod
    def read(cls, project: NotebookProject, preview: Mapping[str, Any]) -> _Restore:
        now, then = project.revision(preview["current_revision"]), project.revision(preview["target_revision"])
        page_id = preview["page_id"]
        page = next((page for page in now.pages if page.id == page_id), None)
        return cls(now, then, page, next(page for page in then.pages if page.id == page_id))

    @property
    def renames(self) -> bool:
        return self.page is not None and self.page.title != self.target.title

    def blocked(self) -> dict[RestoreRefusal, int]:
        """What the restore would lose or double, and how many of each."""
        if self.page is None:
            return {RestoreRefusal.PAGE_DELETED: 1}
        others = [page for page in self.now.pages if page.id != self.page.id]
        counts = {
            RestoreRefusal.LINES_AWAY: len(_lines(self.target) & _lines(*others)),
            RestoreRefusal.LINES_FROM: len(
                _lines(self.page) & _lines(*(page for page in self.then.pages if page.id != self.page.id))),
            RestoreRefusal.DAY_TAKEN: int(
                self.renames and is_day(self.target.title) and self.target.title in [page.title for page in others]),
        }
        return {reason: count for reason, count in counts.items() if count}

    def links_lost(self) -> int:
        """Links of other pages to lines that go."""
        if self.page is None:
            return 0
        links = NotebookLinks(self.now)
        return sum(
            link.source.page_id != self.page.id
            for line in _lines(self.page) - _lines(self.target) for link in links.backlinks(line))

    def order_changed(self) -> bool:
        if self.page is None:
            return False
        both = _lines(self.page) & _lines(self.target)
        order = [[block.id for block in page.blocks if block.id in both] for page in (self.page, self.target)]
        return order[0] != order[1]

    def pages(self) -> tuple[Page, ...]:
        """Every page after the restore. When the name changes, a link keeps the page that it leads to now."""
        links = NotebookLinks(self.now) if self.renames else None
        return tuple(
            self.target if page.id == self.target.id
            else page if links is None
            else replace(page, blocks=tuple(OutlineEditor._bind(links, block) for block in page.blocks))
            for page in self.now.pages)


def is_day(title: str) -> bool:
    try:
        return today_title(date.fromisoformat(title)) == title
    except ValueError:
        return False


def restore_preview(project: NotebookProject, owner: Path, params: dict[str, Any]) -> dict[str, Any]:
    """What a restore would change, what stands against it and who would no longer read a line. Nothing is written."""
    preview = history_restore_preview(project, params)
    restore = _Restore.read(project, preview)
    return {
        **preview,
        "blocked": [{"reason": reason, "count": count} for reason, count in restore.blocked().items()],
        "order_changed": restore.order_changed(),
        "links_lost": restore.links_lost(),
        "lines_unshared": restored_access(project, owner, restore.now, restore.target),
    }


def restore_page(project: NotebookProject, owner: Path, params: dict[str, Any]) -> dict[str, Any]:
    """Save the page as it was, when this is the project and the version that the preview showed."""
    if not isinstance(params, dict) or set(params) != _PARAMS or any(not isinstance(v, str) for v in params.values()):
        raise HistoryError("invalid_params", f"a restore needs {sorted(_PARAMS)}")
    seen = params["approval_digest"]
    preview = history_restore_preview(project, {key: params[key] for key in _PARAMS - {"approval_digest"}})
    if seen != preview["approval_digest"]:
        raise HistoryError(RestoreRefusal.NOT_SEEN, "the preview of this restore was not seen")
    restore = _Restore.read(project, preview)
    for reason, count in restore.blocked().items():
        raise HistoryError(reason, f"{count} in the way of the restore")
    now = restore.now
    answer = {"page_id": restore.target.id, "previous_revision": now.revision}
    if restore.page == restore.target:
        return {**answer, "revision": now.revision}
    # First, so that a write that fails leaves an agent with less and never with more.
    end_restored_access(project, owner, now, restore.target)
    try:
        saved = project.save(now.revision, title=now.title, pages=restore.pages())
    except ProjectError as error:
        if error.code is not ProjectErrorCode.CONFLICT:
            raise
        raise HistoryError("concurrent_edit", "project changed after history was inspected") from error
    return {**answer, "revision": saved.revision}


def _lines(*pages: Page) -> set[str]:
    return {block.id for page in pages for block in page.blocks}
