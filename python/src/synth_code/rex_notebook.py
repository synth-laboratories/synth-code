"""Capture into, search and open the owner's notebook from the Rex palette.

Actor, operation and authority: the person at the palette or a key, the notebook of the session's folder, and the
owner's own store. Every action here has `Gesture.PERSON`, so an agent, the command line, a hook and a replay are
refused before a note is read. No answer holds text of a note beyond the title that the person picked.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from secrets import token_hex
from typing import TYPE_CHECKING, Final

from .cells import clean_line
from .edition import EditionUnavailable, Feature, require_feature
from .known_notebooks import installed_owner, notebook_places
from .limits import LIMITS
from .omission import clip_chars
from .rex_actions import Item, RexActionRefused
from .rex_scope import Scope

if TYPE_CHECKING:
    from types import ModuleType

    from .notebook_project import NotebookProject

__all__ = ("HANDLERS", "note_items", "notebook_of", "page_items")

Values = Mapping[str, str | float | bool]
_STORE: Final = ".synth-notebook"
_STATE: Final = "SYNTH_NOTEBOOK_STATE"
_STAGE: Final = "notebook"


def _navigation() -> ModuleType:
    """The notebook of this edition. One without it has none of the notebook's modules."""
    try:
        return require_feature(Feature.NOTEBOOK)
    except EditionUnavailable as error:
        raise RexActionRefused("edition_unavailable", _STAGE, str(error)) from error


def _owners() -> list[Path]:
    """The owner's stores that exist: the one that was set, or else the app's own before older ones."""
    from .notebook_runtime import default_owner_dir

    if configured := os.environ.get(_STATE):
        return [Path(configured).absolute()]
    usual = (default_owner_dir(), installed_owner(Path.home(), os.environ), *notebook_places(Path.home(), {}).owners)
    return [path.resolve() for path in dict.fromkeys(usual) if path.is_dir()]


def _opened(scope: Scope) -> tuple[NotebookProject, Path]:
    return notebook_of(scope.owner().workspace)


def notebook_of(folder: Path) -> tuple[NotebookProject, Path]:
    """The notebook in a session's FOLDER, or the one that the owner linked to it."""
    _navigation()
    from .notebook_project import NotebookProject, ProjectError
    from .notebook_workspace import linked_notes

    folder = folder.resolve()
    owners = _owners()
    try:
        if os.path.lexists(folder / _STORE) and owners:
            return NotebookProject.open(folder), owners[0]
        for owner in owners:
            if (project := linked_notes(folder, owner)) is not None:
                return project, owner
    except (ProjectError, OSError, ValueError) as error:
        raise RexActionRefused("notebook_unreadable", _STAGE, "This folder's notebook could not be opened",
                               cause=str(error)) from error
    raise RexActionRefused("notebook_absent", _STAGE, "This folder has no notebook")


def _read(project: NotebookProject):
    from .notebook_project import ProjectError

    try:
        return project.read()
    except ProjectError as error:
        raise RexActionRefused(str(error.code), _STAGE, "This folder's notebook could not be read") from error


def _ask(scope: Scope, action: str, **params: object) -> dict[str, object]:
    navigation = _navigation()
    project, owner = _opened(scope)
    current = _read(project)
    reply = navigation.handle(project, owner, action, {"project_id": current.project_id, "revision": current.revision} | params)
    if code := reply.get("error"):
        raise RexActionRefused(str(code), _STAGE, f"The notebook refused to {action}: {str(code).replace('_', ' ')}")
    return reply


def _title(text: object) -> str:
    return clip_chars(clean_line(str(text)).strip(), LIMITS.rex_pick_choice_chars_max) or "Untitled"


def page_items(scope: Scope, _values: Values) -> tuple[Item, ...]:
    """Every page, for the person to pick from."""
    pages = _read(_opened(scope)[0]).pages
    return tuple(Item(page.id, _title(page.title)) for page in pages)


def note_items(scope: Scope, values: Values) -> tuple[Item, ...]:
    """The pages and blocks that hold the words, as Synth Code's own search orders them."""
    hits = _ask(scope, "search", query=values["query"])["results"]
    return tuple(Item(hit["target_id"], _title(hit["title"]), "" if hit["excerpt"] == hit["title"] else _title(hit["excerpt"]))
                 for hit in hits)


def _capture(scope: Scope, values: Values) -> dict[str, object]:
    reply = _ask(scope, "capture", text=values["text"], thread_id=scope.owner().run, capture_id=token_hex(16))
    return {"captured": reply["anchor"]["block_id"]}


def _open(scope: Scope, values: Values) -> dict[str, object]:
    # The current revision, not a pinned one: the person means the note as it is when the app shows it.
    reply = _ask(scope, "open", target_id=values["target"], revision=None)
    return {"opens": reply["anchor"]["block_id"] or reply["anchor"]["page_id"], "in": "Synth Code"}


HANDLERS: Final = {
    "synth_code_notebook_capture": _capture, "synth_code_notebook_search": _open, "synth_code_notebook_open": _open,
}
