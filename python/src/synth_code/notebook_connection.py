"""One coding run's access to notebook pages the owner chose (SUB-1144).

A connection names one run in one workspace, one notebook project and the exact targets shared
with it. The grant in ``notebook_access`` holds the authority and the end time; this record says
which run it is for, and what that run did with it. Both are in the owner's private store, so a
restart finds them exactly as they were left.

This governs notebook tools and review. It does not keep an agent that runs commands away from
the disk: such an agent can already read the project folder.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TypeAlias

from . import notebook_access as access
from . import notebook_threads as threads
from .limits import LIMITS
from .notebook_agent_names import agent_names, run_agent_id, run_label
from .notebook_limited import cut_text
from .notebook_project import NotebookProject, Page, ProjectSnapshot, new_id
from .notebook_tool_journal import ToolCallRecord
from .notebook_views_agent import view_targets
from .notebook_views_document import holds_view
from .notebook_views_schema import ViewError
from .notebook_widgets_agent import widget_targets
from .notebook_widgets_schema import WidgetError, holds_widget
from .notebook_workspace import CodeFolder

__all__ = (
    "Connection",
    "ConnectionRefused",
    "ConnectionState",
    "EndReason",
    "Refusal",
    "RunAccess",
    "RunIdentity",
    "Share",
    "ShareKind",
    "active",
    "add_item",
    "added",
    "by_grant",
    "connect",
    "disconnect",
    "disconnect_run",
    "end",
    "end_of_grants",
    "find",
    "held",
    "listing",
    "open_id",
    "page_files",
    "record_call",
    "state_of",
    "view_files",
)

Project: TypeAlias = NotebookProject | CodeFolder

# One access grant names at most 256 targets.
TARGETS_MAX = LIMITS.notebook_connection_targets_max
CALLS_MAX = LIMITS.notebook_connection_calls_max
CALLS_SHOWN = LIMITS.notebook_connection_calls_shown
ENDED_SHOWN = LIMITS.notebook_connection_ended_shown
_ID_MAX = LIMITS.notebook_connection_id_max
_PATH_MAX = LIMITS.notebook_connection_path_max
_NAME_CHARS = LIMITS.notebook_connection_name_chars
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS run_connection (
     id TEXT PRIMARY KEY, project TEXT NOT NULL, workspace TEXT NOT NULL, run TEXT NOT NULL,
     share TEXT NOT NULL, access TEXT NOT NULL, grant_id TEXT NOT NULL, revision TEXT NOT NULL,
     created REAL NOT NULL, ended TEXT
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS run_connection_open
     ON run_connection(workspace, run) WHERE ended IS NULL""",
    """CREATE TABLE IF NOT EXISTS run_connection_item (
     connection_id TEXT NOT NULL REFERENCES run_connection(id), block TEXT NOT NULL,
     revision TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(connection_id, block)
    )""",
    """CREATE TABLE IF NOT EXISTS run_connection_call (
     connection_id TEXT NOT NULL REFERENCES run_connection(id), seq INTEGER NOT NULL,
     at REAL NOT NULL, record TEXT NOT NULL, PRIMARY KEY(connection_id, seq)
    )""",
)


class Refusal(StrEnum):
    NOT_CONNECTED = "notebook_run_not_connected"
    REVOKED = "notebook_run_revoked"
    EXPIRED = "notebook_run_expired"
    REPLACED = "notebook_run_replaced"
    DISCONNECTED = "notebook_run_disconnected"
    OTHER_FOLDER = "notebook_run_other_folder"
    CALL_LIMIT = "notebook_run_call_limit"
    IDENTITY_INVALID = "notebook_run_identity_invalid"
    SHARE_INVALID = "notebook_share_invalid"
    SHARE_MISSING = "notebook_share_missing"
    SHARE_EMPTY = "notebook_share_empty"
    SHARE_TOO_LARGE = "notebook_share_too_large"
    NOTEBOOK_CHANGED = "notebook_changed"


class ConnectionRefused(ValueError):
    def __init__(self, code: Refusal, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class ConnectionState(StrEnum):
    ACTIVE = "active"
    EXPIRED = "expired"
    REVOKED = "revoked"
    REPLACED = "replaced"
    DISCONNECTED = "disconnected"
    OTHER_FOLDER = "other_folder"  # shared before the notebook moved, or from a copy of it


class EndReason(StrEnum):
    REVOKED = "revoked"
    REPLACED = "replaced"
    DISCONNECTED = "disconnected"


_ENDED: Mapping[ConnectionState, tuple[Refusal, str]] = {
    ConnectionState.EXPIRED: (Refusal.EXPIRED, "notebook access ended at its time limit"),
    ConnectionState.REVOKED: (Refusal.REVOKED, "the owner revoked notebook access"),
    ConnectionState.REPLACED: (Refusal.REPLACED, "the owner connected this run again"),
    ConnectionState.DISCONNECTED: (Refusal.DISCONNECTED, "the owner disconnected the notebook"),
    ConnectionState.OTHER_FOLDER: (Refusal.OTHER_FOLDER, "the owner shared the notebook in another folder"),
}


class RunAccess(StrEnum):
    READ = "read"
    PROPOSE = "propose"

    @property
    def permissions(self) -> list[str]:
        return ["read"] if self is RunAccess.READ else ["read", "propose"]


class ShareKind(StrEnum):
    BLOCK = "block"
    PAGE = "page"
    PAGES = "pages"
    VIEW = "view"


@dataclass(frozen=True, slots=True)
class RunIdentity:
    """The caller, as Core named it to its MCP host."""

    workspace: str  # realpath
    run: str

    def __post_init__(self) -> None:
        if not self.workspace.startswith("/") or len(self.workspace) > _PATH_MAX or "\0" in self.workspace:
            raise ConnectionRefused(Refusal.IDENTITY_INVALID, "workspace must be an absolute path")
        if not (0 < len(self.run) <= _ID_MAX and self.run.isprintable()):
            raise ConnectionRefused(Refusal.IDENTITY_INVALID, "run must be a run ID")

    @property
    def agent_id(self) -> str:
        return run_agent_id(self.workspace, self.run)

    @property
    def label(self) -> str:
        return run_label(self.workspace)


@dataclass(frozen=True, slots=True)
class Share:
    """What the owner picked. ``targets`` turns it into the exact names a grant holds."""

    kind: ShareKind
    ids: tuple[str, ...]

    def __post_init__(self) -> None:
        single = self.kind is not ShareKind.PAGES
        if not self.ids or len(set(self.ids)) != len(self.ids) or (single and len(self.ids) != 1):
            raise ConnectionRefused(Refusal.SHARE_INVALID, "a share names one block, page or view, or several pages")

    @classmethod
    def from_wire(cls, value: object) -> Share:
        if not isinstance(value, Mapping) or set(value) != {"kind", "ids"}:
            raise ConnectionRefused(Refusal.SHARE_INVALID, "a share has a kind and IDs")
        kind, ids = value["kind"], value["ids"]
        if kind not in tuple(ShareKind) or not isinstance(ids, list):
            raise ConnectionRefused(Refusal.SHARE_INVALID, "unknown share")
        if len(ids) > TARGETS_MAX or not all(isinstance(i, str) and 0 < len(i) <= _ID_MAX for i in ids):
            raise ConnectionRefused(Refusal.SHARE_INVALID, "invalid share IDs")
        return cls(ShareKind(kind), tuple(ids))

    def wire(self) -> dict[str, object]:
        return {"kind": str(self.kind), "ids": list(self.ids)}

    def names(self, snapshot: ProjectSnapshot) -> tuple[str, ...]:
        """What the owner sees for it. Something deleted since has no name left."""
        if self.kind in (ShareKind.PAGE, ShareKind.PAGES):
            titles = {page.id: page.title for page in snapshot.pages}
        else:
            titles = {b.id: cut_text(b.text, _NAME_CHARS) for page in snapshot.pages for b in page.blocks}
        return tuple(titles[i] for i in self.ids if i in titles)

    def files(self, project: Project, owner: Path, snapshot: ProjectSnapshot) -> tuple[str, ...]:
        """The files that go with it. The owner sees these names before Connect."""
        return self.beyond_blocks(self.targets(project, owner, snapshot), snapshot)

    def beyond_blocks(self, targets: tuple[str, ...], snapshot: ProjectSnapshot) -> tuple[str, ...]:
        chosen = {*self.ids, *(block.id for page in snapshot.pages if page.id in self.ids for block in page.blocks)}
        return tuple(target for target in targets if target not in chosen)

    def targets(self, project: Project, owner: Path, snapshot: ProjectSnapshot) -> tuple[str, ...]:
        found = self._found(project, owner, snapshot)
        if len(found) > TARGETS_MAX:
            raise ConnectionRefused(
                Refusal.SHARE_TOO_LARGE, f"{len(found)} items chosen; at most {TARGETS_MAX} can be shared"
            )
        return found

    def _found(self, project: Project, owner: Path, snapshot: ProjectSnapshot) -> tuple[str, ...]:
        pages = {page.id: page for page in snapshot.pages}
        blocks = {block.id: block for page in snapshot.pages for block in page.blocks}
        paged = self.kind in (ShareKind.PAGE, ShareKind.PAGES)
        if missing := set(self.ids) - set(pages if paged else blocks):
            raise ConnectionRefused(Refusal.SHARE_MISSING, f"the notebook has no {self.kind} {min(missing)}")
        match self.kind:
            case ShareKind.BLOCK:
                return self.ids
            case ShareKind.VIEW:
                block = blocks[self.ids[0]]
                if holds_widget(block):
                    return widget_targets(project, owner, block)
                if not holds_view(block):
                    raise ConnectionRefused(Refusal.SHARE_MISSING, "the block holds no view or widget")
                return view_targets(project, owner, self.ids[0])
            case ShareKind.PAGE | ShareKind.PAGES:
                found = tuple(block.id for i in self.ids for block in pages[i].blocks)
                if not found:
                    raise ConnectionRefused(Refusal.SHARE_EMPTY, "there is nothing on the chosen pages")
                files = (path for i in self.ids for path in page_files(project, owner, pages[i]))
                return tuple(dict.fromkeys((*found, *files)))


def view_files(project: Project, owner: Path, snapshot: ProjectSnapshot) -> dict[str, tuple[str, ...]]:
    """Each view and tool that can be shared, with every file that goes with it. One that cannot be read is left out."""
    found = {}
    for block in (block for page in snapshot.pages for block in page.blocks if holds_view(block) or holds_widget(block)):
        try:
            found[block.id] = Share(ShareKind.VIEW, (block.id,)).files(project, owner, snapshot)
        except (ConnectionRefused, ViewError, WidgetError):
            continue
    return found


def page_files(project: Project, owner: Path, page: Page) -> tuple[str, ...]:
    """The project files a page shows: what its views and tools read, and what its blocks refer to.

    Without them a run could read a page and still not read, or propose, any view on it. The owner
    sees these names before Connect. What cannot be read is left out, so it never stops a share.
    """
    found: dict[str, None] = {}
    for block in page.blocks:
        named = block.references
        try:
            if holds_widget(block):
                named = (*named, *widget_targets(project, owner, block))
            elif holds_view(block):
                named = (*named, *view_targets(project, owner, block.id))
        except (ViewError, WidgetError):
            pass
        found.update(dict.fromkeys(name for name in named if name != block.id and access.readable_file(project, name)))
    return tuple(found)


@dataclass(frozen=True, slots=True)
class Connection:
    id: str
    project_id: str
    identity: RunIdentity
    share: Share
    access: RunAccess
    grant_id: str
    revision: str  # the notebook revision the owner approved
    created: float
    ended: EndReason | None

    @classmethod
    def _from_row(cls, row: sqlite3.Row) -> Connection:
        return cls(
            id=row["id"], project_id=row["project"], identity=RunIdentity(row["workspace"], row["run"]),
            share=Share.from_wire(json.loads(row["share"])), access=RunAccess(row["access"]),
            grant_id=row["grant_id"], revision=row["revision"], created=row["created"],
            ended=None if row["ended"] is None else EndReason(row["ended"]),
        )


@contextmanager
def _store(project: Project, owner: Path) -> Iterator[sqlite3.Connection]:
    with threads._database(owner, project) as db:
        for statement in _SCHEMA:
            db.execute(statement)
        yield db


def _grants(project: Project, owner: Path) -> dict[str, Mapping[str, object]]:
    return {grant["grant_id"]: grant for grant in access.handle(project, owner, "grant/list", {})["grants"]}


def _state(connection: Connection, grant: Mapping[str, object] | None) -> ConnectionState:
    if connection.ended is not None:
        return ConnectionState(connection.ended)
    # A grant is for one folder and is not listed in any other. It never follows the notebook.
    if grant is None:
        return ConnectionState.OTHER_FOLDER
    if grant["revoked"]:
        return ConnectionState.REVOKED
    expires = grant["expires"]
    if not isinstance(expires, float) or expires <= time.time():
        return ConnectionState.EXPIRED
    return ConnectionState.ACTIVE


def state_of(project: Project, owner: Path, connection: Connection) -> ConnectionState:
    return _state(connection, _grants(project, owner).get(connection.grant_id))


def connect(
    project: Project, owner: Path, identity: RunIdentity, share: Share, run_access: RunAccess,
    *, files: Sequence[str], revision: str, duration_seconds: int,
) -> Connection:
    """Share exactly what the owner confirmed, ``files`` by the names shown. The run's earlier connection ends first."""
    snapshot = project.read()
    if snapshot.revision != revision:
        raise ConnectionRefused(Refusal.NOTEBOOK_CHANGED, "the notebook changed since it was chosen")
    targets = share.targets(project, owner, snapshot)
    if sorted(files) != sorted(share.beyond_blocks(targets, snapshot)):
        raise ConnectionRefused(Refusal.NOTEBOOK_CHANGED, "the files that go with it changed since it was chosen")
    with _store(project, owner) as db:
        row = db.execute(
            "SELECT * FROM run_connection WHERE workspace=? AND run=? AND ended IS NULL",
            (identity.workspace, identity.run),
        ).fetchone()
    if row is not None:
        _end(project, owner, Connection._from_row(row), EndReason.REPLACED)
    grant = access.handle(project, owner, "grant/create", {
        "agent_id": identity.agent_id, "targets": list(targets),
        "permissions": run_access.permissions, "duration_seconds": duration_seconds,
    })
    connection = Connection(
        new_id(), snapshot.project_id, identity, share, run_access, grant["grant_id"], revision, time.time(), None
    )
    try:
        if grant["revision"] != revision:
            raise ConnectionRefused(Refusal.NOTEBOOK_CHANGED, "the notebook changed since it was chosen")
        with _store(project, owner) as db:
            db.execute(
                "INSERT INTO run_connection VALUES(?,?,?,?,?,?,?,?,?,NULL)",
                (
                    connection.id, connection.project_id, identity.workspace, identity.run,
                    json.dumps(share.wire()), str(run_access), connection.grant_id, revision, connection.created,
                ),
            )
    except BaseException:
        access.handle(project, owner, "grant/revoke", {"grant_id": connection.grant_id})
        raise
    return connection


def added(project: Project, owner: Path, connection: Connection) -> dict[str, str]:
    """The blocks the owner shared after Connect, each with the notebook revision it was approved at."""
    with _store(project, owner) as db:
        rows = db.execute(
            "SELECT block,revision FROM run_connection_item WHERE connection_id=? ORDER BY at", (connection.id,)
        ).fetchall()
    return {row["block"]: row["revision"] for row in rows}


def add_item(project: Project, owner: Path, connection: Connection, block: str, targets: Sequence[str], revision: str) -> None:
    """Share one more block and its files with a run. Its other shares, its access and its end time stay."""
    # Recorded first: an item that is recorded and not granted is refused, never the other way round.
    with _store(project, owner) as db:
        db.execute("INSERT OR REPLACE INTO run_connection_item VALUES(?,?,?,?)", (connection.id, block, revision, time.time()))
    try:
        access.handle(project, owner, "grant/widen", {
            "grant_id": connection.grant_id, "agent_id": connection.identity.agent_id, "targets": list(targets),
        })
    except BaseException:
        with _store(project, owner) as db:
            db.execute("DELETE FROM run_connection_item WHERE connection_id=? AND block=?", (connection.id, block))
        raise


def _end(project: Project, owner: Path, connection: Connection, reason: EndReason) -> None:
    # Another project's grant is out of reach here. Its connection is not: a call needs both.
    if connection.project_id == project.read().project_id:
        # Only a revoke takes back what the run proposed. After any other end it still waits for the owner.
        action = "grant/revoke" if reason is EndReason.REVOKED else "grant/end"
        try:
            access.handle(project, owner, action, {"grant_id": connection.grant_id})
        except access.AccessError as error:
            # A grant of another folder is out of reach here too.
            if error.code is not access.AccessCode.GRANT_UNKNOWN:
                raise
    with _store(project, owner) as db:
        db.execute(
            "UPDATE run_connection SET ended=? WHERE id=? AND ended IS NULL", (str(reason), connection.id)
        )


def end(project: Project, owner: Path, connection_id: str, reason: EndReason) -> Connection:
    """End a connection. Ending one that already ended keeps its first reason."""
    connection = find(project, owner, connection_id)
    if connection.ended is None:
        _end(project, owner, connection, reason)
    return find(project, owner, connection_id)


def end_of_grants(project: Project, owner: Path, grant_ids: Sequence[str]) -> None:
    """Disconnect the runs behind grants that ended because nothing they name is left."""
    with _store(project, owner) as db:
        rows = [db.execute("SELECT * FROM run_connection WHERE grant_id=? AND ended IS NULL", (i,)).fetchone() for i in grant_ids]
    for row in rows:
        if row is not None:
            _end(project, owner, Connection._from_row(row), EndReason.DISCONNECTED)


def disconnect_run(owner: Path, notes_root: Path, identity: RunIdentity) -> bool:
    """End what this owner's store has open for a run. Whether there was anything."""
    if not owner.is_dir():
        return False
    held = open_id(NotebookProject(notes_root), owner, identity)
    return held is not None and disconnect(owner, notes_root, held)


def open_id(project: Project, owner: Path, identity: RunIdentity) -> str | None:
    """The connection this owner's store has open for a run. A run has one at most."""
    with _store(project, owner) as db:
        row = db.execute(
            "SELECT id FROM run_connection WHERE workspace=? AND run=? AND ended IS NULL",
            (identity.workspace, identity.run),
        ).fetchone()
    return None if row is None else row["id"]


def disconnect(owner: Path, notes_root: Path, connection_id: str) -> bool:
    """End a connection and its grant from the owner's store alone. The notebook may have moved, or be gone.

    Whether the store knows the connection.
    """
    if not owner.is_dir():
        return False  # The authority went with its store.
    # Not opened: the store only has to know that it does not lie in the notebook's folder.
    folder = NotebookProject(notes_root)
    with _store(folder, owner) as db:
        row = db.execute("SELECT grant_id FROM run_connection WHERE id=?", (connection_id,)).fetchone()
    if row is None:
        return False
    access.end_grant(owner, row["grant_id"])
    with _store(folder, owner) as db:
        db.execute(
            "UPDATE run_connection SET ended=? WHERE id=? AND ended IS NULL",
            (str(EndReason.DISCONNECTED), connection_id),
        )
    return True


def find(project: Project, owner: Path, connection_id: str) -> Connection:
    project_id = project.read().project_id
    with _store(project, owner) as db:
        row = db.execute(
            "SELECT * FROM run_connection WHERE id=? AND project=?", (connection_id, project_id)
        ).fetchone()
    if row is None:
        raise ConnectionRefused(Refusal.NOT_CONNECTED, "this notebook has no such connection")
    return Connection._from_row(row)


def by_grant(project: Project, owner: Path, grant_id: str) -> tuple[Connection, frozenset[str]] | None:
    """The active connection behind a grant, and every target it holds."""
    with _store(project, owner) as db:
        row = db.execute("SELECT * FROM run_connection WHERE grant_id=?", (grant_id,)).fetchone()
    grant = _grants(project, owner).get(grant_id)
    if row is None or grant is None or _state(connection := Connection._from_row(row), grant) is not ConnectionState.ACTIVE:
        return None
    return connection, frozenset(grant["targets"])


def held(project: Project, owner: Path, identity: RunIdentity, connection_id: str) -> Connection:
    """The connection, if the owner approved it for this very caller."""
    connection = find(project, owner, connection_id)
    if connection.identity != identity:
        raise ConnectionRefused(Refusal.NOT_CONNECTED, "the notebook is connected to another run")
    return connection


def active(project: Project, owner: Path, identity: RunIdentity, connection_id: str) -> Connection:
    """The connection, if it is this caller's and has not ended."""
    connection = held(project, owner, identity, connection_id)
    state = state_of(project, owner, connection)
    if state is not ConnectionState.ACTIVE:
        raise ConnectionRefused(*_ENDED[state])
    return connection


def record_call(project: Project, owner: Path, connection: Connection, call: ToolCallRecord) -> None:
    """Journal one call before its result leaves. A call that cannot be journaled gets no result."""
    with _store(project, owner) as db:
        count = db.execute(
            "SELECT COUNT(*) FROM run_connection_call WHERE connection_id=?", (connection.id,)
        ).fetchone()[0]
        if count >= CALLS_MAX:
            raise ConnectionRefused(Refusal.CALL_LIMIT, f"this connection made its {CALLS_MAX} calls")
        db.execute(
            "INSERT INTO run_connection_call VALUES(?,?,?,?)",
            (connection.id, count + 1, time.time(), json.dumps(call.wire(), sort_keys=True, ensure_ascii=False)),
        )


def _calls(db: sqlite3.Connection, connection_id: str) -> tuple[int, Sequence[dict[str, object]]]:
    count = db.execute(
        "SELECT COUNT(*) FROM run_connection_call WHERE connection_id=?", (connection_id,)
    ).fetchone()[0]
    rows = db.execute(
        "SELECT seq,at,record FROM run_connection_call WHERE connection_id=? ORDER BY seq DESC LIMIT ?",
        (connection_id, CALLS_SHOWN),
    )
    return count, [{"seq": row["seq"], "at": row["at"], **json.loads(row["record"])} for row in rows]


def listing(project: Project, owner: Path) -> list[dict[str, object]]:
    """Every connection still open and the latest ones that ended, newest first, for the owner's screens."""
    snapshot = project.read()
    grants = _grants(project, owner)
    titles = {block.id: cut_text(block.text, _NAME_CHARS) for page in snapshot.pages for block in page.blocks}
    names, shown = agent_names(project, owner), []
    with _store(project, owner) as db:
        rows = db.execute(
            """SELECT * FROM run_connection WHERE project=?1 AND (ended IS NULL OR id IN (
                SELECT id FROM run_connection WHERE project=?1 AND ended IS NOT NULL ORDER BY created DESC LIMIT ?2
            )) ORDER BY created DESC""",
            (snapshot.project_id, ENDED_SHOWN),
        ).fetchall()
        for connection in map(Connection._from_row, rows):
            grant = grants.get(connection.grant_id)
            count, calls = _calls(db, connection.id)
            items = db.execute("SELECT block FROM run_connection_item WHERE connection_id=? ORDER BY at", (connection.id,))
            later = [titles[row["block"]] for row in items if row["block"] in titles]
            shown.append({
                "connection_id": connection.id,
                "run": connection.identity.run,
                "workspace": connection.identity.workspace,
                "label": names.get(connection.identity.agent_id, connection.identity.label),
                "state": str(_state(connection, grant)),
                "share": connection.share.wire(),
                "names": [*connection.share.names(snapshot), *later],
                "targets": None if grant is None else len(grant["targets"]),
                "access": str(connection.access),
                "expires": None if grant is None else grant["expires"],
                "created": connection.created,
                "changed": snapshot.revision != connection.revision,
                "call_count": count,
                "calls": calls,
            })
    return shown
