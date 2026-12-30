"""Which agent access was given for a notebook in another folder than the one that is open.

A copy keeps the notebook's identity, and the owner's private store is one for all notebooks. Access and
what agents asked for belong to the folder where the person gave the access, so a copy, and a notebook that
was moved outside the app, starts with none of it. This module only narrows: it never gives access.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from .limits import LIMITS
from .notebook_project import NotebookProject

__all__ = ("GRANTED_HERE", "Elsewhere", "elsewhere", "same_folder")

# For a query that already names the project and the root, in this order.
GRANTED_HERE: Final = "grant_id IN (SELECT id FROM grants WHERE project=? AND root=?)"


@dataclass(frozen=True, slots=True)
class Elsewhere:
    """GRANTS were given for another folder. AGENTS hold only such grants."""

    grants: frozenset[str] = frozenset()
    agents: frozenset[str] = frozenset()


def same_folder(one: str, other: Path) -> bool:
    return os.path.realpath(one) == os.path.realpath(other)


def elsewhere(project: NotebookProject, owner: Path) -> Elsewhere:
    """The grants of this notebook's identity that were given for another folder."""
    database = owner / "notebook-access.sqlite"
    if not database.is_file():
        return Elsewhere()
    project_id = project.read().project_id
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True,
                                 timeout=LIMITS.notebook_database_wait_seconds)) as connection:
        rows = connection.execute("SELECT id,agent,root FROM grants WHERE project=?", (project_id,)).fetchall()
    here = {agent for _, agent, root in rows if same_folder(root, project.root)}
    away = [(grant, agent) for grant, agent, root in rows if not same_folder(root, project.root)]
    return Elsewhere(frozenset(grant for grant, _ in away), frozenset(agent for _, agent in away) - here)
