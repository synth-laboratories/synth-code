"""Two offline operations over an owner-pinned project ledger or research log.

Only a caller-supplied grant resolver selects the source. Reopen on every operation
and check the grant again before returning an excerpt. SQLite sees an in-memory
snapshot. It never opens the source or creates a journal, WAL or sidecar there.
"""
from __future__ import annotations

import errno
import hashlib
import math
import os
import re
import sqlite3
import stat
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from synth_code.companion.storage import canonical, decode, digest, key
from synth_code.evidence_refs import EvidenceRef, EvidenceRefError

SOURCE_BYTES = 16 * 1024 * 1024
MAX_ROWS = 4096
MAX_QUERY_BYTES = 192
MAX_RESULTS = 20
_VALID_ID = re.compile(r"[a-zA-Z0-9_:.-]{1,128}")


class IndexRefused(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _parts(path):
    if (not isinstance(path, str) or not path or not path.isprintable() or len(path.encode()) > 512 or
            any(not p or p.startswith(".") for p in path.split("/"))):
        raise IndexRefused("outside_project")
    return path.split("/")


def _check_sidecars(parent, name):
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            os.stat(name + suffix, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise IndexRefused("live_ledger")


def snapshot(project: Path, path: str, *, database: bool = False, limit=SOURCE_BYTES):
    parts = _parts(path)
    ancestor = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        parent = os.open(project, ancestor)
        try:
            for part in parts[:-1]:
                child = os.open(part, ancestor, dir_fd=parent)
                os.close(parent)
                parent = child
            name = parts[-1]
            if database:
                _check_sidecars(parent, name)
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as file:
                before = os.fstat(fd)
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise IndexRefused("source_inaccessible")
                if before.st_size > limit:
                    raise IndexRefused("source_too_large")
                data = file.read(limit + 1)
                if database:
                    _check_sidecars(parent, name)
                now = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if _identity(now) != _identity(before) or len(data) != before.st_size:
                    raise IndexRefused("source_changed")
                return data, (before.st_dev, before.st_ino)
        finally:
            os.close(parent)
    except OSError as exc:
        raise IndexRefused("source_missing" if exc.errno == errno.ENOENT else "source_inaccessible") from exc


def source(project: Path, kind: str, path: str, producer: str | None = None) -> dict:
    """Describe the one file for the owner's approval dialog. Does not save permissions."""
    if kind not in ("ledger", "research_log"):
        raise IndexRefused("source_unsupported")
    project = project.resolve(strict=True)
    if kind == "research_log":
        if Path(path).name != "research_log.jsonl" or not _VALID_ID.fullmatch(producer or ""):
            raise IndexRefused("producer_required")
    elif not path.endswith((".sqlite", ".sqlite3", ".db")) or producer:
        raise IndexRefused("ledger_required")
    data, identity = snapshot(project, path, database=kind == "ledger")
    if kind == "ledger" and not data.startswith(b"SQLite format 3\0"):
        raise IndexRefused("ledger_invalid")
    return {"kind": kind, "path": path, "identity": list(identity), "producer": producer,
            "project": digest(os.fsencode(project))}


def _moved(old: object, new: str | None) -> bool:
    """Whether two citations name different lines of one log. A ledger row has no line."""
    try:
        return new is not None and isinstance(old, str) and EvidenceRef.parse(old).locator != EvidenceRef.parse(new).locator
    except EvidenceRefError:
        return False


def _label(raw, limit=256):
    if not isinstance(raw, str):
        raise IndexRefused("source_invalid")
    return " ".join("".join(c if c.isprintable() else " " for c in raw).split())[:limit]


def _id(raw):
    if not isinstance(raw, str) or not _VALID_ID.fullmatch(raw):
        raise IndexRefused("source_invalid")
    return raw


def _member(project, raw):
    if not isinstance(raw, str) or not raw or len(raw) > 4096:
        return False
    path = Path(raw)
    # An unqualified relative output directory from a shared ledger proves no membership.
    if not path.is_absolute() or not path.is_relative_to(project) or path == project:
        return False
    try:
        return path.resolve(strict=True) == path and path.is_dir()
    except (OSError, RuntimeError, ValueError):
        return False


def _ledger(data, project):
    if not data.startswith(b"SQLite format 3\0") or len(data) < 100 or not hasattr(sqlite3.Connection, "deserialize"):
        raise IndexRefused("ledger_invalid")
    # A closed, checkpointed WAL database still has format bytes 2,2. SQLite's
    # in-memory pager has no WAL, so normalize only this private copy.
    if data[18:20] == b"\x02\x02":
        data = data[:18] + b"\x01\x01" + data[20:]
    try:
        with closing(sqlite3.connect(":memory:")) as db:
            db.deserialize(data)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 262144)
            db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 128)
            db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
            db.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 24)
            budget = iter(range(1000))
            db.set_progress_handler(lambda: int(next(budget, None) is None), 1000)
            if db.execute("SELECT type FROM sqlite_schema WHERE name='runs'").fetchone() != ("table",):
                raise IndexRefused("ledger_invalid")
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT run_id,created_at_utc,suite,task_id,subtask_label,mode,topology_sha256,"
                "baseline_score,reward,delta_score,output_dir FROM runs ORDER BY rowid DESC LIMIT ?",
                (MAX_ROWS + 1,),
            )
            seen = set()
            for index, row in enumerate(rows):
                if index == MAX_ROWS:
                    raise IndexRefused("ledger_limit")
                if not _member(project, row["output_dir"]):
                    continue
                run = _id(row["run_id"])
                if run in seen:
                    raise IndexRefused("ambiguous_record")
                seen.add(run)
                item = {k: _label(row[k]) for k in ("suite", "task_id", "subtask_label", "mode", "created_at_utc", "topology_sha256")}
                for k in ("baseline_score", "reward", "delta_score"):
                    v = row[k]
                    if v is not None and (type(v) not in (float, int) or not math.isfinite(v)):
                        raise IndexRefused("ledger_invalid")
                    item[k] = v
                delta = item["delta_score"]
                item["outcome"] = ("unmeasured" if delta is None else
                                   "regression" if delta < 0 else "improved" if delta > 0 else "unchanged")
                yield run, run, item, None
    except sqlite3.Error as exc:
        raise IndexRefused("ledger_invalid") from exc


def _log(data, run):
    seen = set()
    prefix = hashlib.sha256()
    end = 0
    previous = 'sha256:genesis'
    if data and not data.endswith(b"\n"):
        raise IndexRefused("log_incomplete")
    for line, raw in enumerate(data.splitlines(keepends=True), 1):
        if line > MAX_ROWS or len(raw) > 131072:
            raise IndexRefused("log_limit")
        end += len(raw)
        prefix.update(raw)
        row = decode(raw)
        if row.get("schema") not in {"hillclimb.research_log_entry.v1", "hillclimb.research_log.v2"}:
            raise IndexRefused("log_invalid")
        if row["schema"] == "hillclimb.research_log.v2" and row.get("prev_sha256") != previous:
            raise IndexRefused("log_chain_changed")
        previous = "sha256:" + digest(raw.strip())
        entry = _id(row.get("entry_id"))
        if entry in seen:
            raise IndexRefused("ambiguous_record")
        seen.add(entry)
        if row.get("run_id", run) != run:
            raise IndexRefused("foreign_record")
        item = {k: _label(row.get(k) or "", 2048 if k == "text" else 256)
                for k in ("title", "text", "category", "ts", "verdict", "correction_of")}
        token = f"hc://{run}/research_log.jsonl#L{line}@{end}:{prefix.hexdigest()}"
        EvidenceRef.parse(token)
        yield run, entry, item, token


class LocalIndex:
    def __init__(self, project: Path, current: Callable[[], dict | None]):
        self._project = project.resolve(strict=True)
        self._current = current

    def _grant(self):
        grant = self._current()
        if not grant or not grant.get("generation"):
            raise IndexRefused("index_disabled")
        if grant.get("project") != digest(os.fsencode(self._project)):
            raise IndexRefused("outside_project")
        return grant.copy()

    def _records(self, grant):
        ledger = grant["kind"] == "ledger"
        data, identity = snapshot(self._project, grant["path"], database=ledger)
        if list(identity) != grant["identity"]:
            raise IndexRefused("source_changed")
        rows = _ledger(data, self._project) if ledger else _log(data, grant["producer"])
        whole = digest(data) if ledger else None
        for run, name, item, citation in rows:
            revision = whole or citation.rsplit(":", 1)[1]
            ref = {"authority": "local_index", "project": grant["project"], "source": grant["kind"],
                   "generation": grant["generation"], "producer": run, "item": name, "revision": revision,
                   "sha256": key(item), "citation": citation}
            yield ref, item

    def search(self, query: str, *, limit: int = 10) -> list[dict]:
        if (not isinstance(query, str) or not query.strip() or len(query.encode()) > MAX_QUERY_BYTES
                or type(limit) is not int or not 1 <= limit <= MAX_RESULTS):
            raise IndexRefused("query_invalid")
        terms = tuple(dict.fromkeys(query.casefold().split()))
        if len(terms) > 12:
            raise IndexRefused("query_invalid")
        grant = self._grant()
        hits = []
        for ref, item in self._records(grant):
            text = " ".join(str(v) for v in [ref["producer"], ref["item"], *item.values()] if v is not None)
            folded = text.casefold()
            if all(term in folded for term in terms):
                start = max(0, min(folded.find(term) for term in terms) - 48)
                hits.append({"ref": ref, "excerpt": text[start:start + 240]})
                if len(hits) == limit:
                    break
        if grant != self._grant():
            raise IndexRefused("index_revoked")
        return hits

    def open(self, ref: dict) -> dict:
        grant = self._grant()
        if (not isinstance(ref, dict) or ref.get("project") != grant["project"]
                or ref.get("generation") != grant["generation"] or ref.get("source") != grant["kind"]):
            raise IndexRefused("reference_out_of_scope")
        for current, record in self._records(grant):
            if (current["producer"], current["item"]) != (ref.get("producer"), ref.get("item")):
                continue
            if grant != self._grant():
                raise IndexRefused("index_revoked")
            if canonical(current) != canonical(ref):
                # The old reference opens nothing in either case. The owner is told which one it is.
                same = current["sha256"] == ref.get("sha256")
                raise IndexRefused("source_moved" if same and _moved(ref.get("citation"), current["citation"]) else "source_changed")
            return {"ref": current, "record": record}
        raise IndexRefused("record_missing")
