"""Owner approval and bounded control of authored project-local Temper DAGs."""

from __future__ import annotations

import hmac
import json
import os
import re
import sqlite3
import stat
from collections.abc import Mapping
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath

from ..owner_file import directory
from ..temper.local_dag import Authorization, LocalDag, RetryAuthorization, parse_graph
from .bridge_stream import BridgeProtocolError
from .storage import canonical, decode, digest, key, read, replace
from .temper_store_lock import store_write_lock

__all__ = ["DAG_OWNER_ACTIONS", "dispatch_dag_owner_rpc"]

_MAX_OWNER_DAGS = 32
_MAX_GRAPH_BYTES = 8192
_MAX_TIMEOUT_SECONDS = 30
_MAX_INPUT_BYTES = 65_536
_MAX_OUTPUT_BYTES = 8192
_APPROVAL_SCHEMA = "synth.temper-local-dag-owner.v1"
_DIGEST = re.compile(r"[0-9a-f]{64}")
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}")
_ARGUMENTS = {
    "temper-dag-preview": {"path", "effect_id"},
    "temper-dag-authorize": {"path", "effect_id", "approval_digest"},
    "temper-dag-list": set(),
    "temper-dag-status": {"dag_id"},
    "temper-dag-advance": {"dag_id"},
    "temper-dag-pause": {"dag_id"},
    "temper-dag-resume": {"dag_id"},
    "temper-dag-cancel": {"dag_id"},
    "temper-dag-remove": {"dag_id"},
    "temper-dag-retry-preview": {"dag_id", "node_id"},
    "temper-dag-retry-authorize": {"dag_id", "node_id", "approval_digest"},
}
DAG_OWNER_ACTIONS = frozenset(_ARGUMENTS)


def _require(valid: bool, code: str, message: str) -> None:
    if not valid:
        raise BridgeProtocolError(code, message)


def _id(value: str) -> str:
    _require(_ID.fullmatch(value) is not None, "temper_dag_identity_invalid", "Invalid DAG or effect identity.")
    return value


def _relative(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    _require(
        len(value) <= 512 and path.parts and not path.is_absolute() and str(path) == value
        and ".." not in path.parts and "\\" not in value and "\x00" not in value,
        "temper_dag_graph_path_invalid", "DAG graph path must name a file inside the owner workspace.",
    )
    return path


@dataclass(frozen=True, slots=True)
class _Owner:
    client: object
    run: str
    workspace: Path
    state: Path
    store: Path
    boundary: str

    @classmethod
    def read(cls, local):
        client = getattr(local, "client", None)
        _require(
            client is not None and client.viewer is None and isinstance(client.run, str)
            and _ID.fullmatch(client.run) is not None,
            "desktop_owner_required", "Local DAG controls require the native run owner.",
        )
        workspace, state = Path(local.workspace), Path(client.state)
        _require(
            workspace.is_absolute() and workspace.resolve(strict=True) == workspace
            and state.is_absolute() and state.resolve(strict=True) == state
            and not state.is_relative_to(workspace) and not workspace.is_relative_to(state),
            "temper_dag_owner_scope_invalid", "The owner state and workspace must have separate local custody.",
        )
        workspace_stat, state_stat = workspace.stat(), state.stat()
        _require(
            stat.S_ISDIR(workspace_stat.st_mode) and stat.S_ISDIR(state_stat.st_mode)
            and state_stat.st_uid == os.getuid() and state_stat.st_mode & 0o022 == 0,
            "temper_dag_owner_scope_invalid", "The local run state lacks owner custody.",
        )
        observed = client.send("describe")
        _require(
            observed.get("target") == str(workspace),
            "temper_dag_owner_scope_invalid", "The native run is bound to a different workspace.",
        )
        boundary = key([
            client.run, str(workspace), workspace_stat.st_dev, workspace_stat.st_ino,
            str(state), state_stat.st_dev, state_stat.st_ino,
        ])
        return cls(client, client.run, workspace, state, state / "temper-dag-owner-v1", boundary)

    def path(self, dag_id: str) -> Path:
        return self.store / (key([self.run, dag_id]) + ".json")


def _file_revision(workspace: Path, path: PurePosixPath) -> tuple[bytes, int, int]:
    directory_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    with ExitStack() as descriptors:
        fd = os.open(workspace, directory_flags)
        descriptors.callback(os.close, fd)
        for part in path.parts[:-1]:
            fd = os.open(part, directory_flags, dir_fd=fd)
            descriptors.callback(os.close, fd)
        target = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd)
        descriptors.callback(os.close, target)
        before = os.fstat(target)
        _require(
            stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_size <= _MAX_GRAPH_BYTES,
            "temper_dag_graph_path_invalid", "DAG graph must be a bounded regular file.",
        )
        with os.fdopen(target, "rb", closefd=False) as handle:
            content = handle.read(_MAX_GRAPH_BYTES + 1)
        after = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        _require(
            len(content) == before.st_size and len(content) <= _MAX_GRAPH_BYTES
            and (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_ctime_ns)
            == (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns),
            "temper_dag_graph_changed", "DAG graph changed while reading its revision.",
        )
        return content, before.st_dev, before.st_ino


_EFFECT = """
    SELECT e.name, e.body, e.digest, e.cursor, d.origin_seq, d.dispatch_seq, d.operation, d.turn,
           d.witness, proposed.payload, dispatch.payload, terminal.kind, terminal.payload,
           (SELECT approval.seq FROM events AS approval
            WHERE approval.run=e.run AND approval.kind='effect.approved'
              AND approval.seq>d.origin_seq AND approval.seq<d.dispatch_seq
              AND json_extract(approval.payload, '$.actor')='local_owner'
              AND json_extract(approval.payload, '$.effect')=e.id
              AND json_extract(approval.payload, '$.op_id')=d.operation
              AND json_extract(approval.payload, '$.digest')=e.digest
              AND json_extract(approval.payload, '$.path')=e.name
            ORDER BY approval.seq LIMIT 1) AS approval_seq
    FROM effects AS e
    JOIN file_actions AS f USING (run, id)
    JOIN effect_delivery AS d USING (run, id)
    JOIN turns AS turn ON turn.run=e.run AND turn.id=d.turn AND turn.role='core'
    JOIN events AS proposed ON proposed.run=e.run AND proposed.seq=d.origin_seq AND proposed.kind='effect.proposed'
    JOIN events AS dispatch ON dispatch.run=e.run AND dispatch.seq=d.dispatch_seq AND dispatch.kind='effect.dispatching'
    JOIN events AS terminal ON terminal.run=e.run AND terminal.seq=e.cursor
    WHERE e.run=? AND e.id=? AND e.name=? AND e.phase='succeeded' AND f.action='"create"' AND f.before IS NULL
      AND d.origin_seq<d.dispatch_seq AND d.dispatch_seq<e.cursor AND length(CAST(e.body AS BLOB))<=?
"""


def _effect_proof(owner: _Owner, path: PurePosixPath, effect_id: str) -> tuple[dict, bytes]:
    journal = owner.state / "journal.sqlite"
    try:
        identity = journal.lstat()
        _require(
            stat.S_ISREG(identity.st_mode) and identity.st_nlink == 1 and identity.st_uid == os.getuid(),
            "temper_dag_provenance_unavailable", "The native effect journal has no verified local identity.",
        )
        with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            db.execute("PRAGMA query_only=ON")
            row = db.execute(_EFFECT, (owner.run, effect_id, str(path), _MAX_GRAPH_BYTES)).fetchone()
        found = journal.lstat()
        _require(
            (found.st_dev, found.st_ino) == (identity.st_dev, identity.st_ino),
            "temper_dag_provenance_unavailable", "The native effect journal changed while reading.",
        )
    except (OSError, sqlite3.Error) as error:
        raise BridgeProtocolError("temper_dag_provenance_unavailable", "The native effect journal is unavailable.") from error
    _require(
        row is not None and row[-1] is not None,
        "temper_dag_provenance_missing", "No owner-approved, delivered Core create-file effect matches this path.",
    )
    name, body, approved_digest, terminal, origin, dispatched, operation, turn, witness, p, d, kind, t, approval = row
    proposed, dispatch, ended = decode(p), decode(d), decode(t)
    own_digest = digest(json.dumps([name, body], separators=(",", ":"), ensure_ascii=False).encode())
    _require(
        own_digest == approved_digest and _DIGEST.fullmatch(operation) is not None
        and all(event.get("effect") == effect_id and event.get("op_id") == operation
                for event in (proposed, dispatch, ended))
        and proposed.get("action") == "create" and proposed.get("target") == name
        and proposed.get("digest") == approved_digest and ended.get("dispatch_seq") == dispatched
        and (kind == "effect.succeeded" or (kind == "effect.reconciled" and ended.get("result") == "succeeded")),
        "temper_dag_provenance_invalid", "Native graph delivery facts disagree on the approved creation.",
    )
    content, device, inode = _file_revision(owner.workspace, path)
    _require(
        isinstance(witness, str) and decode(witness) == {"schema_version": 1, "file": {"device": device, "inode": inode}}
        and body.encode() == content,
        "temper_dag_graph_changed", "Graph revision differs from the native delivered file.",
    )
    return {
        "effect_id": effect_id, "effect_digest": approved_digest, "operation": operation, "turn": turn,
        "origin_seq": origin, "approval_seq": approval, "dispatch_seq": dispatched, "terminal_seq": terminal,
        "file_device": device, "file_inode": inode,
    }, content


def _preview(owner: _Owner, path: str, effect_id: str):
    path = _relative(path)
    proof, content = _effect_proof(owner, path, _id(effect_id))
    graph = parse_graph(content)
    proposal = {
        "schema": _APPROVAL_SCHEMA, "run": owner.run, "workspace": str(owner.workspace),
        "state": str(owner.state), "owner_boundary": owner.boundary, "dag_id": graph.dag_id,
        "path": str(path), "effect": proof, "file_sha256": digest(content), "graph_sha256": graph.digest,
        "graph": decode(content), "allowed_inputs": list(graph.inputs), "max_total_attempts": graph.max_attempts,
        "max_timeout_seconds": _MAX_TIMEOUT_SECONDS, "max_input_bytes": _MAX_INPUT_BYTES,
        "max_output_bytes": _MAX_OUTPUT_BYTES, "max_additional_spend_microusd": 0,
        "execution": "project_local_jobs",
    }
    return proposal, content


def _approval_matches(supplied: str, expected: str):
    _require(
        _DIGEST.fullmatch(supplied) is not None and hmac.compare_digest(supplied, expected),
        "temper_dag_approval_mismatch", "Owner approval does not match the exact displayed DAG scope.",
    )


@contextmanager
def _store_writer(owner: _Owner, path: Path):
    directory(owner.store)
    stat_info = owner.store.lstat()
    _require(
        stat.S_ISDIR(stat_info.st_mode) and stat_info.st_uid == os.getuid() and stat_info.st_mode & 0o077 == 0,
        "temper_dag_owner_scope_invalid", "The DAG owner grant store is not private.",
    )
    with store_write_lock(path):
        yield path


def _grant(owner: _Owner, path: Path, dag_id: str):
    _require(
        path.parent.resolve() == path.parent,
        "temper_dag_owner_scope_invalid", "The DAG owner grant namespace changed.",
    )
    raw = read(path)
    _require(raw is not None, "temper_dag_unapproved", "This DAG has no retained owner authorization.")
    stored = decode(raw)
    proposal = stored["proposal"]
    content = stored["content"].encode()
    _require(
        proposal["schema"] == _APPROVAL_SCHEMA and proposal["run"] == owner.run
        and proposal["owner_boundary"] == owner.boundary and proposal["dag_id"] == dag_id
        and proposal["workspace"] == str(owner.workspace) and proposal["state"] == str(owner.state)
        and stored["approval_digest"] == key(proposal) and proposal["file_sha256"] == digest(content)
        and stored["phase"] in {"active", "paused", "removed"}
        and stored.get("stop_intent") in {None, "cancel", "remove"}
        and (stored.get("stop_intent") is None or stored["phase"] in {"paused", "removed"}),
        "temper_dag_grant_invalid", "The retained grant differs from the exact owner run and revision.",
    )
    return raw, stored, proposal, content


def _index_path(owner):
    return owner.store / (key(["owner-dag-index-v1", owner.run, owner.boundary]) + ".json")


def _index(owner):
    path = _index_path(owner)
    _require(
        path.parent.resolve() == path.parent,
        "temper_dag_owner_scope_invalid", "The DAG owner grant namespace changed.",
    )
    raw = read(path)
    if raw is None:
        return None, []
    index = decode(raw)
    ids = index["dag_ids"]
    _require(
        index["owner_boundary"] == owner.boundary and isinstance(ids, list) and len(ids) <= _MAX_OWNER_DAGS
        and all(isinstance(aid, str) and _ID.fullmatch(aid) for aid in ids) and ids == sorted(set(ids)),
        "temper_dag_grant_invalid", "The retained run grant index is invalid.",
    )
    return raw, ids


def _reserve_index(owner, dag_id):
    # A reservation precedes the grant; interrupted attempts can retry the same ID.
    with _store_writer(owner, _index_path(owner)) as path:
        raw, ids = _index(owner)
        if dag_id not in ids:
            _require(
                len(ids) < _MAX_OWNER_DAGS, "temper_dag_grant_limit", "This owner run has reached its DAG grant limit.",
            )
            replace(path, raw, canonical({"owner_boundary": owner.boundary, "dag_ids": sorted([*ids, dag_id])}))


def _list(owner):
    _, ids = _index(owner)
    dags = []
    for dag_id in ids:
        try:
            _, grant, proposal, _ = _grant(owner, owner.path(dag_id), dag_id)
        except BridgeProtocolError as error:
            if error.code != "temper_dag_unapproved":
                raise
            continue
        if grant["phase"] != "removed":
            dags.append({**_result(dag_id, grant), "path": proposal["path"], "graph_sha256": proposal["graph_sha256"]})
    return {"run": owner.run, "dags": dags}


def _authorize(owner, arguments):
    proposal, content = _preview(owner, arguments["path"], arguments["effect_id"])
    approval = key(proposal)
    _approval_matches(arguments["approval_digest"], approval)
    dag_id = _id(proposal["dag_id"])
    _reserve_index(owner, dag_id)
    with _store_writer(owner, owner.path(dag_id)) as path:
        if path.exists():
            _, grant, existing, _ = _grant(owner, path, dag_id)
            _require(
                existing == proposal and grant["phase"] != "removed",
                "temper_dag_identity_conflict", "This DAG identity already belongs to another or removed grant.",
            )
            return {"status": "already_authorized", "phase": grant["phase"], "approval_digest": approval, **proposal}
        grant = {
            "proposal": proposal, "content": content.decode(), "approval_digest": approval,
            "phase": "active", "stop_intent": None, "retries": {},
        }
        replace(path, None, canonical(grant))
    return {"status": "authorized", "phase": "active", "approval_digest": approval, **proposal}


def _runtime(owner, proposal, content):
    graph = parse_graph(content)
    _require(
        graph.digest == proposal["graph_sha256"] and proposal["graph"] == decode(content)
        and list(graph.inputs) == proposal["allowed_inputs"]
        and graph.dag_id == proposal["dag_id"] and graph.max_attempts == proposal["max_total_attempts"]
        and proposal["max_timeout_seconds"] == _MAX_TIMEOUT_SECONDS
        and proposal["max_input_bytes"] == _MAX_INPUT_BYTES and proposal["max_output_bytes"] == _MAX_OUTPUT_BYTES
        and proposal["max_additional_spend_microusd"] == 0 and proposal["execution"] == "project_local_jobs",
        "temper_dag_grant_invalid", "DAG scope or execution bounds differ from the retained approval.",
    )
    authorization = Authorization(
        run=owner.run, workspace=owner.workspace, graph_sha256=graph.digest, allowed_inputs=graph.inputs,
        max_total_attempts=graph.max_attempts, max_timeout_seconds=_MAX_TIMEOUT_SECONDS,
        max_input_bytes=_MAX_INPUT_BYTES, max_output_bytes=_MAX_OUTPUT_BYTES,
    )
    return LocalDag(owner.workspace, owner.state, owner.run, graph, authorization, owner_client=owner.client)


def _require_current(owner, proposal):
    effect = proposal["effect"]["effect_id"]
    observed, _ = _preview(owner, proposal["path"], effect)
    _require(observed == proposal, "temper_dag_graph_changed", "The current DAG revision differs from the approved revision.")


def _result(dag_id, grant, runtime=None, *, status=None):
    result = {
        "dag_id": dag_id, "run": grant["proposal"]["run"], "phase": grant["phase"],
        "approval_digest": grant["approval_digest"],
    }
    if grant.get("stop_intent") is not None:
        result["stop_intent"] = grant["stop_intent"]
    if runtime is not None:
        result["runtime"] = runtime
    if status is not None:
        result["status"] = status
    return result


def _retry_draft(owner, grant, proposal, content, node_id):
    pending = grant["retries"].get(node_id)
    if pending is not None:
        draft = pending["draft"]
        _require(
            pending["approval_digest"] == key(draft) and draft["dag_approval_digest"] == grant["approval_digest"]
            and draft["retry"]["node_id"] == node_id and draft["retry"]["run"] == owner.run
            and draft["retry"]["graph_sha256"] == proposal["graph_sha256"],
            "temper_dag_grant_invalid", "The retained retry grant differs from the exact DAG approval.",
        )
        return draft, pending["approval_digest"]
    _require_current(owner, proposal)
    runner = _runtime(owner, proposal, content)
    retry = asdict(runner.retry_candidate(node_id))
    draft = {"dag_approval_digest": grant["approval_digest"], "retry": retry, "max_additional_spend_microusd": 0}
    return draft, key(draft)


def _advance(owner, grant, proposal, content):
    _require_current(owner, proposal)
    runner = _runtime(owner, proposal, content)
    current = runner.snapshot()
    retry = None
    if current["active"] is None:
        awaiting = sorted(grant["retries"].keys() - current["retried"].keys())
        if awaiting:
            draft, _ = _retry_draft(owner, grant, proposal, content, awaiting[0])
            retry = RetryAuthorization(**draft["retry"])
            _require(
                runner.retry_candidate(awaiting[0]) == retry,
                "temper_dag_retry_revision_changed", "The exact approved replacement is no longer current.",
            )
    return runner.advance(retry=retry)


def _transition(owner, path, raw, grant, proposal, content, dag_id, action):
    if grant["phase"] == "removed":
        _require(
            action == "temper-dag-remove", "temper_dag_removed", "This DAG grant has already been removed.",
        )
        return _result(dag_id, grant, status="already_removed")
    if action == "temper-dag-resume":
        _require(
            grant.get("stop_intent") is None, "temper_dag_stop_pending", "A cancelled or removing DAG cannot resume.",
        )
        _require_current(owner, proposal)
        if grant["phase"] == "paused":
            _runtime(owner, proposal, content)
            grant["phase"] = "active"
            replace(path, raw, canonical(grant))
            return _result(dag_id, grant, status="resumed")
        return _result(dag_id, grant, status="already_active")

    grant["phase"] = "paused"
    if action == "temper-dag-remove":
        grant["stop_intent"] = "remove"
    elif action == "temper-dag-cancel":
        _require(
            grant.get("stop_intent") != "remove", "temper_dag_stop_pending", "Removal is already pending for this DAG.",
        )
        grant["stop_intent"] = "cancel"
    next_raw = canonical(grant)
    replace(path, raw, next_raw)
    raw = next_raw
    if action == "temper-dag-pause":
        return _result(dag_id, grant, status="paused")

    runner = _runtime(owner, proposal, content)
    observed = runner.cancel_existing()
    if observed["active"] is not None:
        return _result(dag_id, grant, observed, status="cancel_pending")
    if action == "temper-dag-cancel":
        return _result(dag_id, grant, observed, status="cancelled")

    grant["phase"] = "removed"
    replace(path, raw, canonical(grant))
    return _result(dag_id, grant, observed, status="removed")


def _control(owner, action, arguments):
    dag_id = _id(arguments["dag_id"])
    if action in {"temper-dag-status", "temper-dag-retry-preview"}:
        _, grant, proposal, content = _grant(owner, owner.path(dag_id), dag_id)
        if action == "temper-dag-status":
            return _result(dag_id, grant, _runtime(owner, proposal, content).snapshot())
        _require(grant["phase"] == "active", "temper_dag_inactive", "Only an active DAG can preview a retry.")
        draft, approval = _retry_draft(owner, grant, proposal, content, _id(arguments["node_id"]))
        return {"status": "preview", "approval_digest": approval, **draft}

    path = owner.path(dag_id)
    if not path.exists():
        _grant(owner, path, dag_id)
    with _store_writer(owner, path):
        raw, grant, proposal, content = _grant(owner, path, dag_id)
        if action in {"temper-dag-pause", "temper-dag-resume", "temper-dag-cancel", "temper-dag-remove"}:
            return _transition(owner, path, raw, grant, proposal, content, dag_id, action)
        _require(grant["phase"] == "active", "temper_dag_inactive", "This DAG grant is not active.")
        if action == "temper-dag-advance":
            return _result(dag_id, grant, _advance(owner, grant, proposal, content), status="advanced")

        node_id = _id(arguments["node_id"])
        draft, approval = _retry_draft(owner, grant, proposal, content, node_id)
        _approval_matches(arguments["approval_digest"], approval)
        pending = grant["retries"].get(node_id)
        if pending is not None:
            return {"status": "already_authorized", "approval_digest": approval, **draft}
        grant["retries"][node_id] = {"approval_digest": approval, "draft": draft}
        replace(path, raw, canonical(grant))
        return {"status": "authorized", "approval_digest": approval, **draft}


def dispatch_dag_owner_rpc(local, action: str, arguments: Mapping) -> dict:
    """Handle one authenticated owner action; each advance dispatches at most one local job."""
    _require(
        action in DAG_OWNER_ACTIONS and isinstance(arguments, Mapping) and set(arguments) == _ARGUMENTS[action]
        and all(isinstance(value, str) and value for value in arguments.values()),
        "temper_dag_request_invalid", "Invalid owner DAG action or arguments.",
    )
    try:
        owner = _Owner.read(local)
        if action in {"temper-dag-preview", "temper-dag-authorize"}:
            _require(
                "job_launch_custody" in owner.client.capabilities,
                "temper_dag_runtime_unavailable", "The owner runtime lacks native local Jobs custody.",
            )
        if action == "temper-dag-preview":
            proposal, _ = _preview(owner, arguments["path"], arguments["effect_id"])
            return {"status": "preview", "approval_digest": key(proposal), **proposal}
        if action == "temper-dag-authorize":
            return _authorize(owner, arguments)
        if action == "temper-dag-list":
            return _list(owner)
        return _control(owner, action, arguments)
    except BridgeProtocolError:
        raise
    except (KeyError, OSError, TypeError, ValueError) as error:
        raise BridgeProtocolError("temper_dag_refused", "The local DAG owner action could not be verified.") from error
