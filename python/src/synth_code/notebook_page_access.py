"""Ends what agents may do with a page that the owner deletes, or with lines of an earlier version (SUB-868).

A grant names blocks, and an agent may read each at the revision its owner approved. So a block that left
the project has to leave the grants too. A page that is restored later is shared again only by its owner.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from . import notebook_access as access
from . import notebook_connection as connections
from .notebook_project import NotebookProject, Page, ProjectError, ProjectSnapshot

__all__ = ("end_page_access", "end_restored_access", "restored_access")


def end_page_access(project: NotebookProject, owner: Path, page: Page) -> None:
    """Take the blocks of PAGE out of every grant of this notebook, and end the runs that have no other block."""
    gone = {block.id for block in page.blocks}
    if gone:
        _take(project, owner, lambda _: gone)


def restored_access(project: NotebookProject, owner: Path, now: ProjectSnapshot, page: Page) -> int:
    """How many lines of PAGE, as it is to come back, some run loses."""
    lost = _not_readable(project, now, page)
    with access._transaction(project, owner) as db:
        rows = _live(db, project, now)
    return len({line for row in rows for line in lost(row["revision"]) & json.loads(row["targets"]).keys()})


def end_restored_access(project: NotebookProject, owner: Path, now: ProjectSnapshot, page: Page) -> None:
    """Take out of each grant the lines of PAGE that would come back with words its agent may not read now."""
    _take(project, owner, _not_readable(project, now, page))


def _not_readable(project: NotebookProject, now: ProjectSnapshot, page: Page) -> Callable[[str], set[str]]:
    """The lines whose words in PAGE a grant does not reach: it reads a line that is there, as it is or as approved."""
    present = _texts(now)

    def lost(approved: str) -> set[str]:
        try:
            shared = _texts(project.revision(approved))
        except ProjectError:
            shared = {}  # Nobody reads a version that is not there.
        return {
            block.id for block in page.blocks
            if block.id not in present or block.text not in (present[block.id], shared.get(block.id))
        }

    return lost


def _texts(snapshot: ProjectSnapshot) -> dict[str, str]:
    return {block.id: block.text for page in snapshot.pages for block in page.blocks}


def _live(db: sqlite3.Connection, project: NotebookProject, snapshot: ProjectSnapshot) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT id,targets,revision FROM grants WHERE project=? AND root=? AND revoked=0 AND expires>?",
        (snapshot.project_id, str(project.root), time.time()),
    ).fetchall()


def _take(project: NotebookProject, owner: Path, gone: Callable[[str], set[str]]) -> None:
    """Take blocks out of the grants of this notebook. GONE names them for the revision a grant was approved at."""
    snapshot, now, ended = project.read(), time.time(), []
    with access._transaction(project, owner) as db:
        for row in _live(db, project, snapshot):
            held, lines = json.loads(row["targets"]), gone(row["revision"])
            left = {target: kind for target, kind in held.items() if target not in lines}
            if left == held:
                continue
            db.execute("UPDATE grants SET targets=? WHERE id=?", (json.dumps(left, sort_keys=True), row["id"]))
            if "block" not in left.values():
                # The files that went with the page go with it.
                db.execute("UPDATE grants SET expires=MIN(expires,?) WHERE id=?", (now, row["id"]))
                ended.append(row["id"])
    connections.end_of_grants(project, owner, ended)
