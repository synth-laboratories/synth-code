"""Owner-local thread schema. A reviewed thread has a binding in place of ordinary turns."""

from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path

from . import notebook_tool_journal as tool_journal
from .limits import LIMITS
from .notebook_project import NotebookProject
from .notebook_transaction import begin_snapshot

__all__ = ("SCHEMA", "ThreadError", "database")


class ThreadError(ValueError):
    def __init__(self, code: str, detail: str):
        self.code = code
        super().__init__(f"{code}: {detail}")


SCHEMA = """
CREATE TABLE IF NOT EXISTS thread (
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL,
 analyst TEXT, supports_steer INTEGER NOT NULL, base_revision TEXT NOT NULL,
 parent_id TEXT, parent_turn_id TEXT, fork_selection TEXT,
 manual_pause INTEGER NOT NULL DEFAULT 0, pause_id TEXT, pause_epoch INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS turn (
 id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES thread(id),
 instruction TEXT NOT NULL, idempotency_key TEXT NOT NULL, request_json TEXT NOT NULL,
 revision TEXT NOT NULL, selection TEXT, mode TEXT NOT NULL, active_turn_id TEXT,
 state TEXT NOT NULL, claim_token TEXT, answer TEXT, citations TEXT, error TEXT,
 completion_json TEXT, UNIQUE(thread_id,idempotency_key)
);
CREATE TABLE IF NOT EXISTS turn_clock (turn_id TEXT PRIMARY KEY REFERENCES turn(id), started REAL NOT NULL);
CREATE TABLE IF NOT EXISTS decision (
 id TEXT PRIMARY KEY, turn_id TEXT NOT NULL UNIQUE REFERENCES turn(id),
 description TEXT NOT NULL, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pause_receipt (
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL, all_projects INTEGER NOT NULL,
 targets TEXT NOT NULL, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS thread_codex_binding (
 thread_id TEXT PRIMARY KEY REFERENCES thread(id), binding TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS codex_steer_target (
 turn_id TEXT PRIMARY KEY REFERENCES turn(id), model TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS question_thread (
 thread_id TEXT PRIMARY KEY REFERENCES thread(id),
 scope_id TEXT NOT NULL, citation_id TEXT NOT NULL, agent_id TEXT NOT NULL,
 grant_id TEXT NOT NULL, approval_digest TEXT NOT NULL,
 UNIQUE(scope_id,approval_digest)
);
CREATE TABLE IF NOT EXISTS question_answer (
 thread_id TEXT PRIMARY KEY REFERENCES question_thread(thread_id),
 approval_digest TEXT NOT NULL, claim_id TEXT NOT NULL, claimed_at REAL NOT NULL,
 instruction TEXT, model TEXT, answer TEXT
);
"""

# The v0.0.8 writer ignores the binding tables. A connection-local feature marker
# distinguishes compatible writers even when old and new clients overlap. It is
# a format fence only. The account check still belongs to check_codex_binding.
for _event, _thread in (
    ("INSERT ON thread", "NEW.parent_id"),
    ("INSERT ON turn", "NEW.thread_id"),
    ("UPDATE ON turn", "OLD.thread_id"),
):
    SCHEMA += f"""
CREATE TRIGGER IF NOT EXISTS binding_guard_{_event.replace(" ", "_")}
BEFORE {_event}
WHEN EXISTS (SELECT 1 FROM thread_codex_binding WHERE thread_id={_thread})
 AND NOT EXISTS (SELECT 1 FROM pragma_function_list WHERE name='synth_codex_binding_v1')
BEGIN
 SELECT RAISE(ABORT, 'thread requires a Codex binding aware writer');
END;
"""

# Repair only forks left by older writers at the migration boundary. Existing
# child bindings are independent roots. UNION also bounds cycles in legacy data.
INHERIT_BINDINGS = """
WITH RECURSIVE inherited(id, binding) AS (
 SELECT thread_id, binding FROM thread_codex_binding
 UNION
 SELECT t.id, i.binding FROM thread t JOIN inherited i ON t.parent_id=i.id
 WHERE NOT EXISTS (SELECT 1 FROM thread_codex_binding b WHERE b.thread_id=t.id)
)
INSERT INTO thread_codex_binding
 SELECT id, binding FROM inherited i
 WHERE NOT EXISTS (SELECT 1 FROM thread_codex_binding b WHERE b.thread_id=i.id);
"""

_EXPECTED_TABLES = frozenset({
    "thread",
    "thread_codex_binding",
    "turn",
    "codex_steer_target",
    "question_thread",
    "question_answer",
    "turn_clock",
    "decision",
    "pause_receipt",
    "tool_call",
    "tool_grant",
})


def _schema_ready(db: sqlite3.Connection) -> bool:
    rows = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return _EXPECTED_TABLES <= {row[0] for row in rows}


@contextmanager
def database(owner: Path, project: NotebookProject, *, write: bool = True, wait_seconds: float = LIMITS.notebook_thread_wait_seconds):
    if not owner.is_absolute() or owner.resolve() != owner:
        raise ThreadError("unsafe_owner", "absolute private directory required")
    root = project.root.resolve()
    if owner == root or owner.is_relative_to(root) or root.is_relative_to(owner):
        raise ThreadError("unsafe_owner", "owner state overlaps project")
    try:
        owner.mkdir(mode=0o700, exist_ok=True)
        metadata = owner.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_mode & 0o077
        ):
            raise ThreadError("unsafe_owner", "owner directory permissions")
        path = owner / "notebook-threads.sqlite3"
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            metadata = os.fstat(fd)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or metadata.st_mode & 0o077
                or metadata.st_nlink != 1
            ):
                raise ThreadError("unsafe_owner", "database permissions")
        finally:
            os.close(fd)
        db = sqlite3.connect(path, timeout=wait_seconds, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.create_function("synth_codex_binding_v1", 0, lambda: 1)
        try:
            if db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA foreign_keys=ON")
            fenced = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='binding_guard_INSERT_ON_thread'"
            ).fetchone()
            if not fenced:
                db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + tool_journal.SCHEMA + INHERIT_BINDINGS + "COMMIT;")
            elif write or not _schema_ready(db):
                db.executescript(SCHEMA + tool_journal.SCHEMA)
            if write:
                db.execute("BEGIN IMMEDIATE")
                with db:
                    yield db
            else:
                begin_snapshot(db)
                try:
                    yield db
                finally:
                    if db.in_transaction:
                        db.rollback()
        finally:
            db.close()
    except (OSError, sqlite3.Error) as exc:
        raise ThreadError("owner_store_error", "thread store unavailable") from exc
