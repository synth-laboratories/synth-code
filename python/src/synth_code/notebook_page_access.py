"""Ends what agents may do with a page that the owner deletes (SUB-868).

A grant names blocks, and an agent may read each at the revision its owner approved. So a block that left
the project has to leave the grants too. A page that is restored later is shared again only by its owner.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import notebook_access as access
from . import notebook_connection as connections
from .notebook_project import NotebookProject, Page

__all__ = ("end_page_access",)


def end_page_access(project: NotebookProject, owner: Path, page: Page) -> None:
    """Take the blocks of PAGE out of every grant of this notebook, and end the runs that have no other block."""
    gone = {block.id for block in page.blocks}
    if not gone:
        return
    snapshot, now, ended = project.read(), time.time(), []
    with access._transaction(project, owner) as db:
        rows = db.execute(
            "SELECT id,targets FROM grants WHERE project=? AND root=? AND revoked=0 AND expires>?",
            (snapshot.project_id, str(project.root), now),
        ).fetchall()
        for row in rows:
            held = json.loads(row["targets"])
            left = {target: kind for target, kind in held.items() if target not in gone}
            if left == held:
                continue
            db.execute("UPDATE grants SET targets=? WHERE id=?", (json.dumps(left, sort_keys=True), row["id"]))
            if "block" not in left.values():
                # The files that went with the page go with it.
                db.execute("UPDATE grants SET expires=MIN(expires,?) WHERE id=?", (now, row["id"]))
                ended.append(row["id"])
    connections.end_of_grants(project, owner, ended)
