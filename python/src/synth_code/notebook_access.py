"""Owner-controlled local notebook grants and scoped agent tools (SUB-873/876).

The private owner store is outside project content. The trusted caller supplies
agent identity and grant identity from the authenticated session, never from
model-generated tool arguments.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from synth_code.notebook_evidence import EvidenceStore
from synth_code.notebook_links import NotebookLinks
from synth_code.notebook_policy import PolicyError, _path_parts, _read_input
from synth_code.notebook_project import Block, NotebookProject, ProjectSnapshot, new_id

from .limits import LIMITS
from .notebook_access_place import GRANTED_HERE
from .notebook_access_refusal import AccessCode, AccessError
from .notebook_transaction import begin, begin_snapshot

__all__ = ("AccessCode", "AccessError", "check_dispatch", "check_grant", "check_proposal", "end_grant", "file_digest", "handle", "readable_file")

_PERMISSIONS = frozenset({"read", "propose", "capture", "attach", "scratch_write", "complete"})
_TARGET_COUNT_MAX = LIMITS.notebook_access_target_count_max
_GRANT_SECONDS_MAX = LIMITS.notebook_access_grant_seconds_max
_TEXT_MAX = LIMITS.notebook_access_text_max
_RESULTS_MAX = LIMITS.notebook_access_results_max
_PENDING_MAX = LIMITS.notebook_access_pending_max
_SCRATCH_BLOCKS_MAX = LIMITS.notebook_access_scratch_blocks_max
_SCRATCH_REVISIONS_MAX = LIMITS.notebook_access_scratch_revisions_max
_SCRATCH_TEXT_MAX = LIMITS.notebook_access_scratch_text_max
_SCRATCH_KINDS = ("note", "assumption", "task", "attempt", "failure", "finding", "question")
_READ_ONLY_ACTIONS = frozenset({
    "grant/list", "scratch/read", "scratch/list", "scratch/history", "task/status",
    "review/count", "review/counts", "review/list",
})
_GRANTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS grants (
 id TEXT PRIMARY KEY, project TEXT NOT NULL, root TEXT NOT NULL,
 agent TEXT NOT NULL, targets TEXT NOT NULL, permissions TEXT NOT NULL,
 revision TEXT NOT NULL, expires REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0
);
"""
# Older writers preserve unknown target kinds when widening a grant.
_DRAFT_GUARD = """
CREATE TRIGGER IF NOT EXISTS immutable_draft_targets BEFORE UPDATE OF targets ON grants
WHEN EXISTS (SELECT 1 FROM json_each(OLD.targets) WHERE value='plugin-draft')
BEGIN
 SELECT RAISE(ABORT, 'plugin draft grant cannot be widened');
END;
"""
_SCHEMA = """
CREATE TABLE IF NOT EXISTS scratch (
 project TEXT NOT NULL, id TEXT NOT NULL, source TEXT NOT NULL,
 title TEXT NOT NULL, revision TEXT NOT NULL, blocks TEXT NOT NULL,
 PRIMARY KEY(project, id)
);
CREATE TABLE IF NOT EXISTS scratch_revisions (
 project TEXT NOT NULL, id TEXT NOT NULL, revision TEXT NOT NULL,
 parent TEXT, blocks TEXT NOT NULL, author TEXT NOT NULL,
 PRIMARY KEY(project, id, revision)
);
CREATE TABLE IF NOT EXISTS agent_state (
 project TEXT NOT NULL, agent TEXT NOT NULL, paused INTEGER NOT NULL,
 PRIMARY KEY(project, agent)
);
CREATE TABLE IF NOT EXISTS pending (
 project TEXT NOT NULL, agent TEXT NOT NULL, event TEXT NOT NULL,
 grant_id TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
 digest TEXT NOT NULL, decision TEXT NOT NULL DEFAULT 'pending',
 PRIMARY KEY(project, agent, event)
);
"""


@dataclass(frozen=True, slots=True)
class _Grant:
    id: str
    agent: str
    targets: dict[str, str]
    permissions: frozenset[str]
    revision: str

    def permits(self, permission: str, target: str) -> bool:
        return permission in self.permissions and self.targets.get(target) not in (None, "plugin-draft")

    def require(self, permission: str, target: str) -> None:
        if not self.permits(permission, target):
            raise AccessError(AccessCode.ACTION_OUTSIDE_GRANT)


def check_dispatch(
    project: NotebookProject, owner: Path, agent_id: str, grant_id: str, target: str
) -> None:
    """An active inference requires ongoing read authority, including for a fixed view."""
    snapshot = project.read()
    with _transaction(project, owner, reading=True) as connection:
        grant = _grant(connection, project, snapshot, agent_id, grant_id)
        grant.require("read", target)
        if _paused(connection, snapshot.project_id, agent_id):
            raise AccessError(AccessCode.AGENT_PAUSED)


def check_grant(
    project: NotebookProject,
    owner: Path,
    agent_id: str,
    grant_id: str,
    permission: str,
    target: str,
) -> None:
    """What the agent may do now. The review service asks before it takes a proposal."""
    snapshot = project.read()
    with _transaction(project, owner, reading=True) as connection:
        grant = _grant(connection, project, snapshot, agent_id, grant_id)
        _reviewable(project, snapshot, grant, permission, target)


def check_proposal(
    project: NotebookProject,
    owner: Path,
    agent_id: str,
    grant_id: str,
    permission: str,
    target: str,
) -> None:
    """Whether the owner can accept what the agent proposed under this grant. Its time limit bounds the agent and
    not the owner, who may decide the next day. Only a revoke takes the proposals back."""
    snapshot = project.read()
    with _transaction(project, owner, reading=True) as connection:
        grant = _grant(connection, project, snapshot, agent_id, grant_id, timed=False)
        _reviewable(project, snapshot, grant, permission, target)


def _reviewable(
    project: NotebookProject, snapshot: ProjectSnapshot, grant: _Grant, permission: str, target: str
) -> None:
    grant.require(permission, target)
    if grant.targets[target] == "block":
        _block(snapshot, target)
    elif grant.targets[target] == "native":
        _native(project, target)
    else:
        raise AccessError(AccessCode.REVIEW_TARGET_UNAVAILABLE)


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    """JSON-safe endpoint for the trusted local UI/router.

    Owner-only calls must never be exposed as agent tools. The router binds
    agent_id and grant_id for every agent call.
    """
    if action == "agent/question":
        # Reading a reviewed thread performs its own fresh grant transactions.
        from . import notebook_question_delivery

        return notebook_question_delivery.read_for_recipient(project, owner, params)
    snapshot = project.read()
    with _transaction(project, owner, reading=action in _READ_ONLY_ACTIONS) as connection:
        if action.startswith("agent/"):
            return _agent(connection, project, snapshot, action, params)
        return _owner(connection, project, snapshot, action, params)


def end_grant(owner: Path, grant_id: str) -> None:
    """End a grant wherever its folder is now. This only takes access away, so the folder need not be there."""
    with _store(owner) as connection:
        # As with grant/end, what the agent proposed still waits for the owner.
        connection.execute("UPDATE grants SET expires=MIN(expires,?) WHERE id=?", (time.time(), grant_id))


def _transaction(project: NotebookProject, owner: Path, *, reading: bool = False):
    root = project.root.resolve(strict=True)
    directory = owner.absolute()
    if directory.is_relative_to(root) or root.is_relative_to(directory):
        raise AccessError(AccessCode.OWNER_STORE_IN_PROJECT)
    return _store(owner, reading=reading)


@contextmanager
def _store(owner: Path, *, reading: bool = False):
    directory = owner.absolute()
    if directory.resolve(strict=True) != directory:
        raise AccessError(AccessCode.OWNER_STORE_LINKED)
    metadata = directory.stat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or metadata.st_mode & 0o077
    ):
        raise AccessError(AccessCode.OWNER_STORE_NOT_PRIVATE)
    database = directory / "notebook-access.sqlite"
    if database.exists() or database.is_symlink():
        metadata = database.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_uid != os.getuid():
            raise AccessError(AccessCode.OWNER_STORE_FILE_UNSAFE)
    connection = sqlite3.connect(database, timeout=LIMITS.notebook_database_wait_seconds, isolation_level=None)
    with closing(connection), connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        if not reading:
            connection.execute("PRAGMA busy_timeout=5000")
        grants = "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='grants'"
        initialize_grants = not reading or not connection.execute(grants).fetchone()
        begin(connection, _SCHEMA, reading=reading and not initialize_grants)
        if initialize_grants:
            connection.execute(_GRANTS_SCHEMA)
            connection.execute(_DRAFT_GUARD)
            if reading:
                connection.commit()
                begin_snapshot(connection)
        yield connection


def _owner(connection, project, snapshot, action, params):
    project_id = snapshot.project_id
    if action == "grant/create":
        agent = _text(params, "agent_id", maximum=256)
        targets = _strings(params, "targets", _TARGET_COUNT_MAX)
        permissions = _strings(params, "permissions", len(_PERMISSIONS))
        if not targets or not permissions or not set(permissions) <= _PERMISSIONS:
            raise AccessError(AccessCode.GRANT_EMPTY)
        if any(t.startswith("plugin-draft:") for t in targets) and (len(targets) != 1 or not set(permissions) <= {"read", "propose"}):
            raise AccessError(AccessCode.ACTION_OUTSIDE_GRANT)
        if any(t.startswith("view:") for t in targets) and (len(targets) != 1 or set(permissions) != {"read"}):
            raise AccessError(AccessCode.ACTION_OUTSIDE_GRANT)
        duration = _integer(params, "duration_seconds", 1, _GRANT_SECONDS_MAX)
        _require_capacity(connection, "grants", project_id)
        identifier = new_id()
        expires = time.time() + duration
        target_kinds = {t: _validate_target(connection, project, snapshot, t) for t in targets}
        connection.execute(
            "INSERT INTO grants VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (
                identifier,
                project_id,
                str(project.root),
                agent,
                _json(target_kinds),
                _json(permissions),
                snapshot.revision,
                expires,
            ),
        )
        return {
            "grant_id": identifier,
            "agent_id": agent,
            "targets": targets,
            "permissions": permissions,
            "expires": expires,
            "revision": snapshot.revision,
        }
    if action == "grant/widen":
        # More targets for the same agent. Its permissions and its end time stay.
        grant_id, agent = _text(params, "grant_id"), _text(params, "agent_id", maximum=256)
        grant = _grant(connection, project, snapshot, agent, grant_id)
        wanted = [*grant.targets, *(item for item in _strings(params, "targets", _TARGET_COUNT_MAX) if item not in grant.targets)]
        if "plugin-draft" in grant.targets.values() or any(t.startswith("plugin-draft:") for t in wanted):
            raise AccessError(AccessCode.ACTION_OUTSIDE_GRANT)
        if "view" in grant.targets.values() or any(t.startswith("view:") for t in wanted):
            raise AccessError(AccessCode.ACTION_OUTSIDE_GRANT)
        if len(wanted) > _TARGET_COUNT_MAX:
            raise AccessError(AccessCode.FIELD_INVALID, field="targets")
        kinds = {t: grant.targets.get(t) or _validate_target(connection, project, snapshot, t) for t in wanted}
        connection.execute("UPDATE grants SET targets=? WHERE id=?", (_json(kinds), grant_id))
        return {"grant_id": grant_id, "targets": wanted, "revision": snapshot.revision}
    if action == "grant/list":
        rows = connection.execute(
            "SELECT * FROM grants WHERE project=? AND root=? LIMIT ?",
            (project_id, str(project.root), _PENDING_MAX),
        )
        return {"grants": [_grant_dict(row) for row in rows]}
    if action == "grant/end":
        # The agent's time is over now. What it proposed still waits for the owner.
        grant_id, now = _text(params, "grant_id"), time.time()
        changed = connection.execute(
            "UPDATE grants SET expires=MIN(expires,?) WHERE id=? AND project=? AND root=?",
            (now, grant_id, project_id, str(project.root)),
        ).rowcount
        if changed != 1:
            raise AccessError(AccessCode.GRANT_UNKNOWN)
        return {"grant_id": grant_id, "ended": True}
    if action == "grant/revoke":
        grant_id = _text(params, "grant_id")
        changed = connection.execute(
            "UPDATE grants SET revoked=1 WHERE id=? AND project=? AND root=?",
            (grant_id, project_id, str(project.root)),
        ).rowcount
        if changed != 1:
            raise AccessError(AccessCode.GRANT_UNKNOWN)
        return {"grant_id": grant_id, "revoked": True}
    if action == "scratch/create":
        source = _text(params, "source")
        _block(snapshot, source)
        _require_capacity(connection, "scratch", project_id)
        identifier = new_id()
        title = _text(params, "title", maximum=256)
        blocks = []
        revision = _digest([identifier, None, blocks])
        connection.execute(
            "INSERT INTO scratch VALUES (?, ?, ?, ?, ?, ?)",
            (project_id, identifier, source, title, revision, _json(blocks)),
        )
        connection.execute(
            "INSERT INTO scratch_revisions VALUES (?, ?, ?, NULL, ?, 'owner')",
            (project_id, identifier, revision, _json(blocks)),
        )
        return _scratch_view(connection, snapshot, identifier)
    if action == "scratch/read":
        return _scratch_view(connection, snapshot, _text(params, "scratch_id"))
    if action == "scratch/list":
        rows = connection.execute(
            "SELECT id FROM scratch WHERE project=? LIMIT ?",
            (project_id, _PENDING_MAX),
        )
        return {"scratchpads": [_scratch_view(connection, snapshot, row["id"]) for row in rows]}
    if action == "scratch/history":
        identifier = _text(params, "scratch_id")
        _scratch_view(connection, snapshot, identifier)
        rows = connection.execute(
            """SELECT revision,parent,author,blocks FROM scratch_revisions
               WHERE project=? AND id=? ORDER BY rowid DESC LIMIT ?""",
            (project_id, identifier, _RESULTS_MAX),
        )
        return {"history": [{**dict(row), "blocks": json.loads(row["blocks"])} for row in rows]}
    if action == "scratch/owner-edit":
        return _scratch_edit(connection, snapshot, params, "owner")
    if action == "task/status":
        agent = _text(params, "agent_id", maximum=256)
        return {"agent_id": agent, "paused": _paused(connection, project_id, agent)}
    if action in {"task/pause", "task/resume"}:
        agent = _text(params, "agent_id", maximum=256)
        paused = action == "task/pause"
        connection.execute(
            """INSERT INTO agent_state VALUES (?, ?, ?)
               ON CONFLICT(project,agent) DO UPDATE SET paused=excluded.paused""",
            (project_id, agent, paused),
        )
        return {"agent_id": agent, "paused": paused}
    if action == "review/count":
        return {"pending_count": _count_pending(connection, project_id, str(project.root))}
    if action == "review/counts":
        # Owner-only. Cross-project navigation needs counts, never a foreign payload.
        rows = connection.execute(
            "SELECT project, COUNT(*) FROM pending WHERE decision='pending' GROUP BY project"
        )
        return {"counts": dict(rows)}
    if action == "review/list":
        offset = _integer(params, "offset", 0, _PENDING_MAX) if "offset" in params else 0
        rows = connection.execute(
            f"""SELECT * FROM pending WHERE project=? AND {GRANTED_HERE}
               ORDER BY (decision='pending') DESC, rowid DESC LIMIT ? OFFSET ?""",
            (project_id, project_id, str(project.root), _RESULTS_MAX, offset),
        )
        return {
            "reviews": [_pending_view(connection, row) for row in rows],
            "pending_count": _count_pending(connection, project_id, str(project.root)),
        }
    if action == "review/decide":
        agent = _text(params, "agent_id")
        event = _text(params, "event_id")
        decision = _text(params, "decision")
        if decision not in {"acknowledged", "dismissed"}:
            raise AccessError(AccessCode.FIELD_INVALID, field="decision")
        changed = connection.execute(
            f"""UPDATE pending SET decision=? WHERE project=? AND agent=?
               AND event=? AND (decision='pending' OR decision=?) AND {GRANTED_HERE}""",
            (decision, project_id, agent, event, decision, project_id, str(project.root)),
        ).rowcount
        if changed != 1:
            raise AccessError(AccessCode.REVIEW_NOT_PENDING)
        return _pending_view(connection, _pending(connection, project_id, agent, event))
    raise AccessError(AccessCode.ACTION_UNKNOWN)


def _agent(connection, project, snapshot, action, params):
    agent = _text(params, "agent_id")
    grant_id = _text(params, "grant_id")
    grant = _grant(connection, project, snapshot, agent, grant_id)
    # An independent job can report a completion while its agent is paused.
    if action != "agent/complete" and _paused(connection, snapshot.project_id, agent):
        raise AccessError(AccessCode.AGENT_PAUSED)
    if action == "agent/plugin-draft":
        target, permission = _text(params, "target"), _text(params, "permission")
        if grant.targets.get(target) != "plugin-draft" or permission not in {"read", "propose"} or permission not in grant.permissions:
            raise AccessError(AccessCode.ACTION_OUTSIDE_GRANT)
        return {"project_id": snapshot.project_id}
    if action == "agent/search":
        if "revision" in params and not grant.revision == params["revision"] == snapshot.revision:
            raise AccessError(AccessCode.GRANT_BEHIND_PROJECT)
        query = _text(params, "query", maximum=512).casefold()
        hits = []
        for page in snapshot.pages:
            for block in page.blocks:
                if (
                    grant.permits("read", block.id)
                    and grant.targets[block.id] == "block"
                    and query in block.text.casefold()
                ):
                    hits.append(_block_view(block, snapshot))
                    if len(hits) == _RESULTS_MAX:
                        return {"hits": hits}
        return {"hits": hits}
    if action in {"agent/read", "agent/selection", "agent/file_digest"}:
        target = _text(params, "target")
        grant.require("read", target)
        revision = params.get("revision", snapshot.revision)
        if action == "agent/file_digest":
            # Verify a bounded comparison input without releasing the whole file
            # as agent text. A block with the same name confers no file access.
            if grant.targets[target] != "native" or revision != snapshot.revision:
                raise AccessError(AccessCode.FILE_UNAVAILABLE)
            return {"digest": hashlib.sha256(_native(project, target)).hexdigest()}
        selected = snapshot
        if revision != snapshot.revision:
            if action == "agent/selection":
                raise AccessError(AccessCode.SELECTION_CHANGED)
            if revision != grant.revision:
                raise AccessError(AccessCode.REVISION_OUTSIDE_GRANT)
            selected = project.revision(revision)
        if grant.targets[target] == "native":
            if action != "agent/read" or revision != snapshot.revision:
                raise AccessError(AccessCode.BLOCK_UNAVAILABLE)
            data = _native(project, target)
            return {
                "target": target,
                "digest": hashlib.sha256(data).hexdigest(),
                "text": _decode_text(data),
            }
        if grant.targets[target] != "block":
            raise AccessError(AccessCode.BLOCK_UNAVAILABLE)
        # A line that its owner deleted is gone from the approved revision too. Undo brings it back.
        _block(snapshot, target)
        block = _block(selected, target)
        if action == "agent/read":
            return _block_view(block, selected)
        start = _integer(params, "start", 0, len(block.text))
        end = _integer(params, "end", start, min(len(block.text), start + _TEXT_MAX))
        return {
            "target": target,
            "revision": selected.revision,
            "start": start,
            "end": end,
            "text": block.text[start:end],
            "digest": _digest([target, selected.revision, start, end, block.text[start:end]]),
        }
    if action == "agent/backlinks":
        target = _text(params, "target")
        grant.require("read", target)
        if grant.targets[target] != "block":
            raise AccessError(AccessCode.BLOCK_UNAVAILABLE)
        _block(snapshot, target)
        links = NotebookLinks(snapshot)
        hits = []
        seen = set()
        for link in links.backlinks(target):
            source = link.source.block_id
            if (
                source is None
                or source in seen
                or not grant.permits("read", source)
                or grant.targets[source] != "block"
            ):
                continue
            hits.append(_block_view(_block(snapshot, source), snapshot))
            seen.add(source)
            if len(hits) == _RESULTS_MAX:
                break
        return {"hits": hits}
    if action == "agent/evidence":
        revision = _text(params, "evidence_revision")
        grant.require("read", revision)
        if grant.targets[revision] != "evidence":
            raise AccessError(AccessCode.EVIDENCE_UNAVAILABLE)
        store = EvidenceStore(project)
        pin = next((pin for pin in store.pins() if pin.revision == revision), None)
        if pin is None or pin.withdrawn:
            raise AccessError(AccessCode.EVIDENCE_UNAVAILABLE)
        # Pin fields may reveal unrelated claims and source paths.
        for target in (
            pin.block_id,
            *pin.affected_blocks,
            pin.source_path,
            *(path for path, _ in pin.inputs),
        ):
            grant.require("read", target)
        retained = store.reopen(revision)
        return {
            "evidence_revision": revision,
            "evidence_id": pin.evidence_id,
            "project_revision": pin.project_revision,
            "block_id": pin.block_id,
            "source_path": pin.source_path,
            "source_digest": pin.source_digest,
            "locator": pin.locator,
            "text": None if retained is None else _decode_text(retained),
            "status": str(store.status(pin)),
        }
    if action == "agent/scratch-read":
        identifier = _text(params, "scratch_id")
        grant.require("read", identifier)
        if grant.targets[identifier] != "scratch":
            raise AccessError(AccessCode.SCRATCHPAD_UNAVAILABLE)
        view = _scratch_view(connection, snapshot, identifier)
        if not grant.permits("read", view["source"]):
            view.pop("source")
            view.pop("source_missing")
        return view
    if action == "agent/scratch-complete":
        # One SQLite transaction binds the finding to the exact scratch revision and review.
        identifier = _text(params, "scratch_id")
        for permission in ("read", "scratch_write", "complete"):
            grant.require(permission, identifier)
        if grant.targets[identifier] != "scratch":
            raise AccessError(AccessCode.SCRATCHPAD_UNAVAILABLE)
        event = _text(params, "event_id", maximum=256)
        text = _text(params, "text")
        base = _text(params, "expected_revision")
        existing = _pending(connection, snapshot.project_id, grant.agent, event)
        if existing is not None:
            revision = json.loads(existing["payload"])["revision"]
        else:
            view = _scratch_edit(
                connection,
                snapshot,
                {
                    "scratch_id": identifier,
                    "expected_revision": base,
                    "text": text,
                    "kind": "finding",
                },
                agent,
            )
            revision = view["revision"]
        payload = {
            "target": identifier,
            "text": text,
            "revision": revision,
            "base_revision": base,
            "evidence": [],
        }
        _enqueue(connection, snapshot, grant, event, "complete", payload)
        return {"scratch_id": identifier, "revision": revision}
    if action == "agent/scratch-edit":
        identifier = _text(params, "scratch_id")
        grant.require("scratch_write", identifier)
        grant.require("read", identifier)
        if grant.targets[identifier] != "scratch":
            raise AccessError(AccessCode.SCRATCHPAD_UNAVAILABLE)
        view = _scratch_edit(connection, snapshot, params, agent)
        if not grant.permits("read", view["source"]):
            view.pop("source")
            view.pop("source_missing")
        return view
    if action in {"agent/propose", "agent/capture", "agent/attach", "agent/complete"}:
        kind = action.split("/", 1)[1]
        target = _text(params, "target")
        grant.require(kind, target)
        event = _text(params, "event_id", maximum=256)
        text = _text(params, "text")
        revision = _text(params, "revision")
        evidence = _strings(params, "evidence", _RESULTS_MAX) if "evidence" in params else []
        for anchor in evidence:
            grant.require("read", anchor)
        payload = {"target": target, "text": text, "revision": revision, "evidence": evidence}
        if _pending(connection, snapshot.project_id, grant.agent, event) is not None:
            return _enqueue(connection, snapshot, grant, event, kind, payload)
        if kind == "complete":
            if grant.targets[target] != "scratch":
                raise AccessError(AccessCode.COMPLETION_NEEDS_SCRATCHPAD)
            scratch = _scratch_view(connection, snapshot, target)
            if revision != scratch["revision"]:
                raise AccessError(AccessCode.SCRATCHPAD_CHANGED)
        elif revision != snapshot.revision:
            raise AccessError(AccessCode.PROJECT_CHANGED)
        elif grant.targets[target] == "block":
            _block(snapshot, target)
        elif grant.targets[target] == "native" and kind == "propose":
            _native(project, target)
        else:
            raise AccessError(AccessCode.REVIEW_TARGET_UNAVAILABLE)
        return _enqueue(connection, snapshot, grant, event, kind, payload)
    raise AccessError(AccessCode.ACTION_UNKNOWN)


def _validate_target(connection, project, snapshot, target):
    if re.fullmatch(r"plugin-draft:[a-z][a-z0-9_.-]{0,63}", target):
        return "plugin-draft"
    if re.fullmatch(r"view:[0-9a-f]{64}", target):
        # A derived view grant grants no file, block or tool authority.
        return "view"
    if _find_block(snapshot, target) is not None:
        return "block"
    scratch = "SELECT 1 FROM scratch WHERE project=? AND id=?"
    if connection.execute(scratch, (snapshot.project_id, target)).fetchone():
        return "scratch"
    if any(pin.revision == target for pin in EvidenceStore(project).pins()):
        return "evidence"
    # A native grant must name a real, safely readable file and cannot authorize
    # the notebook metadata, repository credentials or hidden project files.
    _native(project, target)
    return "native"


def readable_file(project, target) -> bool:
    """Whether a grant can name TARGET as a project file."""
    try:
        _native(project, target)
    except AccessError:
        return False
    return True


def file_digest(project, target) -> str | None:
    """The digest a view or widget names for a project file, or null when the file is gone."""
    try:
        return "sha256:" + hashlib.sha256(_native(project, target)).hexdigest()
    except AccessError:
        return None


def _native(project, target):
    try:
        parts = _path_parts(target)
        if any(part.startswith(".") for part in parts):
            raise AccessError(AccessCode.FILE_PRIVATE)
        return _read_input(project.root, target)
    except PolicyError as exc:
        raise AccessError(AccessCode.FILE_UNAVAILABLE) from exc


def _decode_text(data):
    if len(data) > _TEXT_MAX:
        raise AccessError(AccessCode.TEXT_TOO_LARGE)
    try:
        return data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise AccessError(AccessCode.FILE_NOT_TEXT) from exc


def _find_block(snapshot: ProjectSnapshot, target: str) -> Block | None:
    for page in snapshot.pages:
        for block in page.blocks:
            if block.id == target:
                return block
    return None


def _block(snapshot, target):
    block = _find_block(snapshot, target)
    if block is None:
        raise AccessError(AccessCode.BLOCK_UNAVAILABLE)
    return block


def _block_view(block, snapshot):
    return {
        "target": block.id,
        "revision": snapshot.revision,
        "text": block.text[:_TEXT_MAX],
        "truncated": len(block.text) > _TEXT_MAX,
    }


def _grant(connection, project, snapshot, agent, grant_id, *, timed=True):
    row = connection.execute(
        "SELECT * FROM grants WHERE id=? AND project=? AND root=? AND agent=?",
        (grant_id, snapshot.project_id, str(project.root), agent),
    ).fetchone()
    if row is None:
        raise AccessError(AccessCode.GRANT_UNKNOWN)
    if row["revoked"]:
        raise AccessError(AccessCode.GRANT_REVOKED)
    if timed and row["expires"] <= time.time():
        raise AccessError(AccessCode.GRANT_EXPIRED)
    targets = json.loads(row["targets"])
    permissions = frozenset(json.loads(row["permissions"]))
    if "plugin-draft" in targets.values() and (
        len(targets) != 1 or not permissions <= {"read", "propose"}
    ):
        raise AccessError(AccessCode.ACTION_OUTSIDE_GRANT)
    return _Grant(grant_id, agent, targets, permissions, row["revision"])


def _grant_dict(row):
    return {
        "grant_id": row["id"],
        "agent_id": row["agent"],
        "targets": list(json.loads(row["targets"])),
        "permissions": json.loads(row["permissions"]),
        "revision": row["revision"],
        "expires": row["expires"],
        "revoked": bool(row["revoked"]),
    }


def _paused(connection, project_id, agent):
    row = connection.execute(
        "SELECT paused FROM agent_state WHERE project=? AND agent=?",
        (project_id, agent),
    ).fetchone()
    return row is not None and bool(row["paused"])


def _scratch_view(connection, snapshot, identifier):
    row = connection.execute(
        "SELECT * FROM scratch WHERE project=? AND id=?", (snapshot.project_id, identifier)
    ).fetchone()
    if row is None:
        raise AccessError(AccessCode.SCRATCHPAD_UNAVAILABLE)
    return {
        "scratch_id": identifier,
        "source": row["source"],
        "title": row["title"],
        "revision": row["revision"],
        "blocks": json.loads(row["blocks"]),
        "source_missing": _find_block(snapshot, row["source"]) is None,
    }


def _scratch_edit(connection, snapshot, params, author):
    identifier = _text(params, "scratch_id")
    view = _scratch_view(connection, snapshot, identifier)
    base = _text(params, "expected_revision")
    if view["revision"] != base:
        raise AccessError(AccessCode.SCRATCHPAD_CHANGED)
    blocks = view["blocks"]
    target = params.get("block_id")
    text = _text(params, "text", allow_empty=True)
    if "kind" in params and params["kind"] not in _SCRATCH_KINDS:
        raise AccessError(AccessCode.FIELD_INVALID, field="kind")
    if target is None:
        if len(blocks) >= _SCRATCH_BLOCKS_MAX:
            raise AccessError(AccessCode.SCRATCHPAD_BLOCKS_FULL)
        target = new_id()
        blocks.append(
            {"id": target, "text": text, "author": author, "kind": params.get("kind", "note")}
        )
    else:
        for block in blocks:
            if block["id"] == target:
                block.update(
                    text=text, author=author, kind=params.get("kind", block.get("kind", "note"))
                )
                break
        else:
            raise AccessError(AccessCode.SCRATCH_BLOCK_UNAVAILABLE)
    count = connection.execute(
        "SELECT count(*) FROM scratch_revisions WHERE project=? AND id=?",
        (snapshot.project_id, identifier),
    ).fetchone()[0]
    if count >= _SCRATCH_REVISIONS_MAX:
        raise AccessError(AccessCode.SCRATCHPAD_HISTORY_FULL)
    if len(_json(blocks).encode("utf-8")) > _SCRATCH_TEXT_MAX:
        raise AccessError(AccessCode.SCRATCHPAD_TOO_LARGE)
    revision = _digest([identifier, base, blocks])
    connection.execute(
        "UPDATE scratch SET revision=?, blocks=? WHERE project=? AND id=? AND revision=?",
        (revision, _json(blocks), snapshot.project_id, identifier, base),
    )
    connection.execute(
        "INSERT INTO scratch_revisions VALUES (?, ?, ?, ?, ?, ?)",
        (snapshot.project_id, identifier, revision, base, _json(blocks), author),
    )
    return _scratch_view(connection, snapshot, identifier)


def _require_capacity(connection, table, project):
    queries = {
        "grants": "SELECT count(*) FROM grants WHERE project=?",
        "scratch": "SELECT count(*) FROM scratch WHERE project=?",
    }
    count = connection.execute(queries[table], (project,)).fetchone()[0]
    if count >= _PENDING_MAX:
        raise AccessError(AccessCode.OWNER_STORE_FULL)


def _count_pending(connection, project, root):
    return connection.execute(
        f"SELECT COUNT(*) FROM pending WHERE project=? AND decision='pending' AND {GRANTED_HERE}", (project, project, root)
    ).fetchone()[0]


def _pending(connection, project, agent, event):
    return connection.execute(
        "SELECT * FROM pending WHERE project=? AND agent=? AND event=?",
        (project, agent, event),
    ).fetchone()


def _pending_view(connection, row):
    grant = connection.execute(
        "SELECT revoked,expires FROM grants WHERE id=?", (row["grant_id"],)
    ).fetchone()
    available = grant is not None and not grant["revoked"] and grant["expires"] > time.time()
    return {
        "agent_id": row["agent"],
        "event_id": row["event"],
        "grant_id": row["grant_id"],
        "kind": row["kind"],
        "payload": json.loads(row["payload"]),
        "decision": row["decision"],
        "grant_active": available,
        "agent_paused": _paused(connection, row["project"], row["agent"]),
    }


def _enqueue(connection, snapshot, grant, event, kind, payload):
    digest = _digest([kind, grant.id, payload])
    existing = _pending(connection, snapshot.project_id, grant.agent, event)
    if existing is not None:
        if existing["digest"] != digest:
            raise AccessError(AccessCode.EVENT_CONFLICT)
        return _pending_view(connection, existing)
    count = connection.execute(
        "SELECT count(*) FROM pending WHERE project=?", (snapshot.project_id,)
    ).fetchone()[0]
    if count >= _PENDING_MAX:
        raise AccessError(AccessCode.REVIEW_HISTORY_FULL)
    connection.execute(
        """INSERT INTO pending (project,agent,event,grant_id,kind,payload,digest)
           VALUES (?,?,?,?,?,?,?)""",
        (snapshot.project_id, grant.agent, event, grant.id, kind, _json(payload), digest),
    )
    return _pending_view(connection, _pending(connection, snapshot.project_id, grant.agent, event))


def _text(params, key, maximum=_TEXT_MAX, *, allow_empty=False):
    value = params.get(key)
    if not isinstance(value, str) or (not value and not allow_empty) or len(value) > maximum:
        raise AccessError(AccessCode.FIELD_INVALID, field=key)
    return value


def _integer(params, key, minimum, maximum):
    value = params.get(key)
    if type(value) is not int or not minimum <= value <= maximum:
        raise AccessError(AccessCode.FIELD_INVALID, field=key)
    return value


def _strings(params, key, maximum):
    value = params.get(key)
    if (
        not isinstance(value, list)
        or len(value) > maximum
        or any(not isinstance(item, str) or not item or len(item) > 1024 for item in value)
        or len(set(value)) != len(value)
    ):
        raise AccessError(AccessCode.FIELD_INVALID, field=key)
    return value


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _digest(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()
