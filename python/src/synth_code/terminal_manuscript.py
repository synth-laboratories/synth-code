"""The macros of the open project's manuscript, for the formulas of the terminal's transcript.

They are read as the app reads them, through `notebook_paper.macro_sources`, on the terminal's own worker, so a frame
never waits. The person's client reads them: an agent gets no access by it.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path

from .edition import Feature, feature_available
from .math_macros import NO_MACROS, Scope, manuscript_scope

__all__ = ["ManuscriptMacros", "read_manuscript"]


def _has_owner_dir() -> bool:
    """Fast check for any candidate notebook owner directory before importing notebook modules."""
    if configured := os.environ.get("SYNTH_NOTEBOOK_STATE"):
        return Path(configured).expanduser().is_dir()
    home = Path.home()
    app = home / "Library" / "Application Support" / "Synth Code"
    data = Path(os.path.abspath(os.path.expanduser(os.environ.get("XDG_DATA_HOME") or str(home / ".local" / "share"))))
    candidates = (
        app / "Notebook",
        app / "notebook-profile",
        home / ".local" / "share" / "synth-code" / "notebook" / "state",
        data / "synth-code" / "notebook" / "state",
    )
    return any(path.is_dir() for path in candidates)


def read_manuscript(folder: Path) -> Scope:
    """What the one manuscript of FOLDER's project defines. Without a notebook or a readable manuscript, nothing."""
    if not feature_available(Feature.NOTEBOOK) or not _has_owner_dir():
        return NO_MACROS
    from .notebook_paper import PaperError, macro_sources
    from .notebook_project import ProjectError
    from .notebook_workspace import source_project
    from .rex_actions import RexActionRefused
    from .rex_notebook import notebook_of

    try:
        project, owner = notebook_of(folder)
        sources = macro_sources(source_project(project, owner))
    except (RexActionRefused, PaperError, ProjectError, OSError, ValueError):
        # The page of the paper says why it cannot be read. A formula that needs it keeps its LaTeX.
        return NO_MACROS
    return manuscript_scope(tuple(source["text"] for source in sources))


class ManuscriptMacros:
    """Reads the manuscript when the terminal opens and each time a turn begins or ends, which is when it changes."""

    def __init__(self, folder: Path | None) -> None:
        self._folder = folder
        self._read_at: tuple[str | None] | None = None
        self._reading: Future[Scope] | None = None

    def refresh(self, turn: str | None, submit: Callable[..., Future[Scope]]) -> Scope | None:
        """The macros of a read that has ended, or None. TURN is the one that runs now."""
        found = None
        if self._reading is not None:
            if not self._reading.done():
                return None
            found, self._reading = self._reading.result(), None
        if self._folder is not None and self._read_at != (turn,):
            self._read_at = (turn,)
            self._reading = submit(read_manuscript, self._folder)
        return found
