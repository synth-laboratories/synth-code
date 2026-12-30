"""Private records beside the notebook. A copied project acquires no private links."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from .limits import LIMITS
from .limits_python import LIMITS as PY_LIMITS
from .notebook_project import NotebookProject

__all__ = ["Journal", "digest", "encode", "scope_id"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS records(
 scope TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('citation','copy')),
 identifier TEXT NOT NULL,
 version INTEGER NOT NULL CHECK(version>0),
 state TEXT NOT NULL,
 PRIMARY KEY(scope,kind,identifier,version)
);
"""
_MAX_RECORDS = PY_LIMITS.question_records
_MAX_VERSIONS = PY_LIMITS.question_versions
_MAX_BYTES = PY_LIMITS.question_record_bytes


def encode(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def digest(value: Any) -> str:
    return hashlib.sha256(encode(value).encode()).hexdigest()


def _folder(path: Path) -> list[str | int]:
    info = path.lstat()
    if path.resolve(strict=True) != path or not stat.S_ISDIR(info.st_mode):
        raise ValueError("unsafe_question_folder")
    return [str(path), info.st_dev, info.st_ino]


def scope_id(project: NotebookProject, owner: Path) -> str:
    for root in (project.root, project.notebook_root):
        if owner.is_relative_to(root) or root.is_relative_to(owner):
            raise ValueError("unsafe_question_owner")
    info = owner.lstat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("unsafe_question_owner")
    return digest([_folder(owner), _folder(project.root), _folder(project.notebook_root), project.read().project_id])


class Journal:
    def __init__(self, project: NotebookProject, owner: Path) -> None:
        self.scope = scope_id(project, owner)
        self.path = owner / "notebook-questions.sqlite3"

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        flags = os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_RDWR | os.O_CREAT if write else os.O_RDONLY)
        fd = os.open(self.path, flags, 0o600)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or info.st_mode & 0o077
            ):
                raise ValueError("unsafe_question_store")
            mode = "rw" if write else "ro"
            with closing(
                sqlite3.connect(
                    self.path.as_uri() + "?mode=" + mode, uri=True, timeout=LIMITS.notebook_database_wait_seconds
                )
            ) as db:
                if not os.path.samestat(info, self.path.lstat()):
                    raise ValueError("question_store_changed")
                if write:
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute(_SCHEMA)
                with db:
                    if write:
                        db.execute("BEGIN IMMEDIATE")
                    yield db
        except sqlite3.Error as exc:
            raise ValueError("question_store_unavailable") from exc
        finally:
            os.close(fd)

    def heads(self, kind: str, identifier: str | None = None) -> list[dict]:
        if not os.path.lexists(self.path):
            return []
        query = """SELECT state FROM records AS r WHERE scope=? AND kind=?
                    AND (? IS NULL OR identifier=?) AND version=(
                       SELECT MAX(version) FROM records
                       WHERE scope=r.scope AND kind=r.kind AND identifier=r.identifier
                    ) ORDER BY rowid DESC LIMIT ?"""
        with self._connection() as db:
            rows = db.execute(query, (self.scope, kind, identifier, identifier, _MAX_RECORDS + 1)).fetchall()
        if len(rows) > _MAX_RECORDS:
            raise ValueError("question_record_limit")
        return [json.loads(row[0]) for row in rows]

    def read(self, kind: str, identifier: str) -> dict:
        if not isinstance(identifier, str) or not identifier:
            raise ValueError("question_record_required")
        rows = self.heads(kind, identifier)
        if len(rows) != 1:
            raise ValueError("question_record_missing")
        return rows[0]

    def history(self, identifier: str, version: int) -> list[dict]:
        with self._connection() as db:
            rows = db.execute(
                """SELECT state FROM records WHERE scope=? AND kind='citation' AND identifier=?
                   ORDER BY version LIMIT ?""",
                (self.scope, identifier, _MAX_VERSIONS + 1),
            ).fetchall()
        if len(rows) != version or version > _MAX_VERSIONS:
            raise ValueError("question_review_changed")
        return [json.loads(row[0]) for row in rows]

    def append(self, kind: str, identifier: str, record: dict) -> None:
        previous = record.get("version", 0)
        if previous >= _MAX_VERSIONS:
            raise ValueError("question_revision_limit")
        raw = encode({**record, "version": previous + 1})
        if len(raw.encode()) > _MAX_BYTES:
            raise ValueError("question_record_too_large")
        with self._connection(write=True) as db:
            found = db.execute(
                "SELECT version,state FROM records WHERE scope=? AND kind=? AND identifier=? ORDER BY version DESC LIMIT 1",
                (self.scope, kind, identifier),
            ).fetchone()
            if found and found[1] == raw:
                return
            if (found[0] if found else 0) != previous:
                raise ValueError("question_review_changed")
            if not found:
                count = db.execute(
                    "SELECT count(*) FROM records WHERE scope=? AND kind=? AND version=1", (self.scope, kind)
                ).fetchone()[0]
                if count >= _MAX_RECORDS:
                    raise ValueError("question_record_limit")
            db.execute(
                "INSERT INTO records(scope,kind,identifier,version,state) VALUES (?,?,?,?,?)",
                (self.scope, kind, identifier, previous + 1, raw),
            )
