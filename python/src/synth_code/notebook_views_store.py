"""Owner-private view storage: kept rows, view state, agent markers, runs and requests.

Nothing here is part of the document, so filtering, selecting or pointing never edits a page.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .limits import LIMITS
from .notebook_views_schema import ViewError, ViewErrorCode, ViewStage

__all__ = (
    "OWNER_ACTOR",
    "ActionRequest",
    "ActionRun",
    "Marker",
    "RequestState",
    "StoredState",
    "ViewStore",
)

OWNER_ACTOR = "owner"
_DATABASE = "notebook-views.sqlite"
_KEPT_MAX = LIMITS.notebook_views_store_kept_max
_RECORDS_MAX = LIMITS.notebook_views_store_records_max
_SCHEMA_VERSION = 2
_INITIALIZED_LOCK = threading.Lock()
_INITIALIZED_STORES: dict[Path, tuple[int, int, int]] = {}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS kept (
 project TEXT NOT NULL, source TEXT NOT NULL, digest TEXT NOT NULL,
 rows TEXT NOT NULL, used REAL NOT NULL, PRIMARY KEY(project, source, digest)
);
CREATE TABLE IF NOT EXISTS view_state (
 project TEXT NOT NULL, view TEXT NOT NULL, actor TEXT NOT NULL,
 view_revision TEXT NOT NULL, state_revision INTEGER NOT NULL, body TEXT NOT NULL,
 PRIMARY KEY(project, view, actor)
);
CREATE TABLE IF NOT EXISTS marker (
 project TEXT NOT NULL, view TEXT NOT NULL, agent TEXT NOT NULL,
 source TEXT NOT NULL, digest TEXT NOT NULL, row_key TEXT NOT NULL,
 PRIMARY KEY(project, view, agent)
);
CREATE TABLE IF NOT EXISTS action_run (
 project TEXT NOT NULL, view TEXT NOT NULL, action TEXT NOT NULL,
 run TEXT NOT NULL, started REAL NOT NULL, PRIMARY KEY(project, view, action, run)
);
CREATE TABLE IF NOT EXISTS action_request (
 project TEXT NOT NULL, id TEXT NOT NULL, view TEXT NOT NULL, action TEXT NOT NULL,
 agent TEXT NOT NULL, view_revision TEXT NOT NULL, control_values TEXT NOT NULL,
 state TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(project, id)
);
CREATE INDEX IF NOT EXISTS kept_project_used ON kept(project, used DESC);
CREATE INDEX IF NOT EXISTS action_run_project_view_started ON action_run(project, view, started, run);
PRAGMA user_version = 2;
"""


class RequestState(StrEnum):
    PENDING = "pending"
    STARTED = "started"
    DISMISSED = "dismissed"


@dataclass(frozen=True, slots=True)
class StoredState:
    view_revision: str
    state_revision: int
    body: str


@dataclass(frozen=True, slots=True)
class Marker:
    """An agent's pointer, bound to a row key and the exact data it was looking at."""

    agent: str
    source: str
    digest: str
    row_key: str


@dataclass(frozen=True, slots=True)
class ActionRun:
    action: str
    run: str
    started: float


@dataclass(frozen=True, slots=True)
class ActionRequest:
    id: str
    view: str
    action: str
    agent: str
    view_revision: str
    values: str
    state: RequestState


def _storage(detail: str, cause: BaseException | None = None) -> ViewError:
    return ViewError(
        ViewErrorCode.STORAGE, ViewStage.STORE, detail, cause=None if cause is None else type(cause).__name__
    )


class ViewStore:
    def __init__(self, owner: Path, project_id: str) -> None:
        self._owner = owner
        self._project = project_id

    @contextmanager
    def _open(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        info = self._owner.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise _storage("owner store must be a private directory")
        database = self._owner / _DATABASE
        resolved = self._owner.resolve() / _DATABASE
        initialized = False
        if os.path.lexists(database):
            meta = database.lstat()
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_uid != os.getuid():
                raise _storage("view store is not a private regular file")
            if meta.st_size > 0:
                with _INITIALIZED_LOCK:
                    initialized = _INITIALIZED_STORES.get(resolved) == (meta.st_dev, meta.st_ino, _SCHEMA_VERSION)
        timeout_ms = max(1, int(LIMITS.notebook_database_wait_seconds * 1000))
        try:
            with closing(sqlite3.connect(database, timeout=LIMITS.notebook_database_wait_seconds)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute(f"PRAGMA busy_timeout={timeout_ms}")
                if not initialized:
                    version = connection.execute("PRAGMA user_version").fetchone()[0]
                    if version != _SCHEMA_VERSION:
                        connection.execute("PRAGMA journal_mode=WAL")
                        connection.executescript(_SCHEMA)
                    post_meta = database.lstat()
                    with _INITIALIZED_LOCK:
                        _INITIALIZED_STORES[resolved] = (post_meta.st_dev, post_meta.st_ino, _SCHEMA_VERSION)
                if not write:
                    connection.execute("PRAGMA query_only=ON")
                with connection:
                    connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    yield connection
        except sqlite3.Error as exc:
            raise _storage("view store failed", exc) from exc

    def _bounded(self, connection: sqlite3.Connection, table: str) -> None:
        counts = {
            "view_state": "SELECT count(*) FROM view_state WHERE project=?",
            "marker": "SELECT count(*) FROM marker WHERE project=?",
            "action_run": "SELECT count(*) FROM action_run WHERE project=?",
            "action_request": "SELECT count(*) FROM action_request WHERE project=?",
        }
        if connection.execute(counts[table], (self._project,)).fetchone()[0] >= _RECORDS_MAX:
            raise ViewError(ViewErrorCode.STORAGE_FULL, ViewStage.STORE, f"{table} holds {_RECORDS_MAX} records")

    def keep_rows(self, source: str, digest: str, rows: str) -> None:
        """Content-addressed by digest. The least recently used entry leaves first."""
        with self._open() as connection:
            connection.execute(
                "INSERT INTO kept VALUES (?,?,?,?,?) ON CONFLICT DO UPDATE SET rows=excluded.rows, used=excluded.used",
                (self._project, source, digest, rows, time.time()),
            )
            connection.execute(
                """DELETE FROM kept WHERE project=? AND rowid NOT IN
                   (SELECT rowid FROM kept WHERE project=? ORDER BY used DESC LIMIT ?)""",
                (self._project, self._project, _KEPT_MAX),
            )

    def kept_rows(self, source: str, digest: str) -> str | None:
        with self._open() as connection:
            row = connection.execute(
                "UPDATE kept SET used=? WHERE project=? AND source=? AND digest=? RETURNING rows",
                (time.time(), self._project, source, digest),
            ).fetchone()
        return None if row is None else row["rows"]

    def state(self, view: str, actor: str) -> StoredState | None:
        with self._open(write=False) as connection:
            return self._state(connection, view, actor)

    def _state(self, connection: sqlite3.Connection, view: str, actor: str) -> StoredState | None:
        row = connection.execute(
            "SELECT view_revision, state_revision, body FROM view_state WHERE project=? AND view=? AND actor=?",
            (self._project, view, actor),
        ).fetchone()
        return None if row is None else StoredState(row["view_revision"], row["state_revision"], row["body"])

    def write_state(self, view: str, actor: str, expected: int, view_revision: str, body: str) -> int:
        """Compare and swap. Revision 0 means no state has been saved."""
        with self._open() as connection:
            saved = self._state(connection, view, actor)
            current = 0 if saved is None else saved.state_revision
            if current != expected:
                raise ViewError(
                    ViewErrorCode.STATE_CHANGED, ViewStage.STATE, f"state is at revision {current}, not {expected}"
                )
            if saved is None:
                self._bounded(connection, "view_state")
            connection.execute(
                "INSERT OR REPLACE INTO view_state VALUES (?,?,?,?,?,?)",
                (self._project, view, actor, view_revision, current + 1, body),
            )
            return current + 1

    def put_marker(self, view: str, marker: Marker) -> None:
        with self._open() as connection:
            self._bounded(connection, "marker")
            connection.execute(
                "INSERT OR REPLACE INTO marker VALUES (?,?,?,?,?,?)",
                (self._project, view, marker.agent, marker.source, marker.digest, marker.row_key),
            )

    def markers(self, view: str) -> tuple[Marker, ...]:
        with self._open(write=False) as connection:
            rows = connection.execute(
                "SELECT agent, source, digest, row_key FROM marker WHERE project=? AND view=? ORDER BY agent",
                (self._project, view),
            ).fetchall()
        return tuple(Marker(r["agent"], r["source"], r["digest"], r["row_key"]) for r in rows)

    def clear_marker(self, view: str, agent: str) -> bool:
        with self._open() as connection:
            return (
                connection.execute(
                    "DELETE FROM marker WHERE project=? AND view=? AND agent=?", (self._project, view, agent)
                ).rowcount
                == 1
            )

    def record_run(self, view: str, action: str, run: str) -> None:
        with self._open() as connection:
            self._bounded(connection, "action_run")
            connection.execute(
                "INSERT OR IGNORE INTO action_run VALUES (?,?,?,?,?)",
                (self._project, view, action, run, time.time()),
            )

    def runs(self, view: str) -> tuple[ActionRun, ...]:
        with self._open(write=False) as connection:
            rows = connection.execute(
                "SELECT action, run, started FROM action_run WHERE project=? AND view=? ORDER BY started, run",
                (self._project, view),
            ).fetchall()
        return tuple(ActionRun(r["action"], r["run"], r["started"]) for r in rows)

    def add_request(self, request: ActionRequest) -> ActionRequest:
        """The same ID with the same content is one request; different content is a conflict."""
        with self._open() as connection:
            existing = self._request(connection, request.id)
            if existing is not None:
                same = (existing.view, existing.action, existing.agent, existing.view_revision, existing.values)
                if same != (request.view, request.action, request.agent, request.view_revision, request.values):
                    raise ViewError(
                        ViewErrorCode.APPROVAL_CHANGED, ViewStage.ACTION, "request ID already used for other content"
                    )
                return existing
            self._bounded(connection, "action_request")
            connection.execute(
                "INSERT INTO action_request VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    self._project, request.id, request.view, request.action, request.agent,
                    request.view_revision, request.values, str(request.state), time.time(),
                ),
            )
            return request

    def _request(self, connection: sqlite3.Connection, identifier: str) -> ActionRequest | None:
        row = connection.execute(
            "SELECT * FROM action_request WHERE project=? AND id=?", (self._project, identifier)
        ).fetchone()
        return None if row is None else _request_record(row)

    def request(self, identifier: str) -> ActionRequest:
        with self._open(write=False) as connection:
            found = self._request(connection, identifier)
        if found is None:
            raise ViewError(ViewErrorCode.REQUEST_MISSING, ViewStage.ACTION, "unknown action request")
        return found

    def requests(self, view: str | None, state: RequestState) -> tuple[ActionRequest, ...]:
        with self._open(write=False) as connection:
            rows = connection.execute(
                "SELECT * FROM action_request WHERE project=? AND state=? ORDER BY created, id",
                (self._project, str(state)),
            ).fetchall()
        return tuple(r for r in map(_request_record, rows) if view is None or r.view == view)

    def close_request(self, identifier: str, state: RequestState) -> None:
        with self._open() as connection:
            changed = connection.execute(
                "UPDATE action_request SET state=? WHERE project=? AND id=? AND state=?",
                (str(state), self._project, identifier, str(RequestState.PENDING)),
            ).rowcount
        if changed != 1:
            raise ViewError(ViewErrorCode.REQUEST_CLOSED, ViewStage.ACTION, "request is not pending")


def _request_record(row: sqlite3.Row) -> ActionRequest:
    return ActionRequest(
        row["id"], row["view"], row["action"], row["agent"], row["view_revision"],
        row["control_values"], RequestState(row["state"]),
    )


def dump(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
