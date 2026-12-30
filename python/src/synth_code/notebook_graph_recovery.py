"""Durable proposal and commit identities for notebook graph crash recovery. See M-010."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from .limits import LIMITS

__all__ = ["GraphCLIError", "check_legacy_review", "normalize_schema", "prepare", "proposal_digest", "retain", "validate_stage", "verify", "wire_store"]


class GraphCLIError(ValueError):
    """Typed fail-closed error raised by graph CLI and storage operations."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def proposal_digest(project_id: str, head: str | None, mutations: list[dict[str, Any]]) -> str:
    """Fence only this project's proposals. Other projects share the owner file."""
    return _sha256_bytes(_json_bytes([project_id, head, mutations]))


def _state_digest(state: dict[str, Any]) -> str:
    return _sha256_bytes(_json_bytes({"nodes": state["nodes"], "edges": state["edges"]}))


def prepare(
    project_id: str,
    revision: str,
    clean_message: str,
    committed: dict[str, Any],
    next_state: dict[str, Any],
    mutations: list[dict[str, Any]],
    digest: str,
    diff: dict[str, Any],
) -> dict[str, Any]:
    committed_at = datetime.now(UTC).isoformat()
    state_sha256 = _state_digest(next_state)
    commit_sha256 = _sha256_bytes(
        _json_bytes(
            {
                "project_id": project_id,
                "parent_commit": committed["head_commit"],
                "message": clean_message,
                "state_sha256": state_sha256,
                "committed_at": committed_at,
            }
        )
    )
    receipt = {
        "schema": "synth.notebook-graph-commit.v1",
        "commit_sha256": commit_sha256,
        "parent_commit": committed["head_commit"],
        "project_id": project_id,
        "project_revision": revision,
        "message": clean_message,
        "state_sha256": state_sha256,
        "committed_at": committed_at,
        "mutation_count": len(mutations),
        "counts": {
            "nodes": len(next_state["nodes"]),
            "edges": len(next_state["edges"]),
            "nodes_added": len(diff["nodes"]["added"]),
            "nodes_updated": len(diff["nodes"]["updated"]),
            "nodes_removed": len(diff["nodes"]["removed"]),
            "edges_added": len(diff["edges"]["added"]),
            "edges_removed": len(diff["edges"]["removed"]),
        },
        "proposal_digest": digest,
        "changes": [
            {"op": item["op"], "id": item["payload"].get("id"), "actor": item["actor"]}
            for item in mutations
        ],
        "proposal_details": [
            {
                "op": item["op"],
                "id": item["payload"].get("id"),
                "actor": item["actor"],
                "mutation_id": item["mutation_id"],
                "project_revision": revision,
                **({"legacy_review": True} if "project_revision" not in item else {}),
                **(
                    {
                        "replay_key": _sha256_bytes(
                            _json_bytes(
                                [item["actor"], item.get("grant_id"), item["idempotency_key"]]
                            )
                        ),
                        "request_digest": _sha256_bytes(_json_bytes([item["op"], item["payload"]])),
                    }
                    if "idempotency_key" in item
                    else {}
                ),
                "base_commit": committed["head_commit"],
                "selector": {
                    key: item["payload"][key]
                    for key in ("id", "source", "target", "kind")
                    if key in item["payload"]
                },
            }
            for item in mutations
        ],
        "diff": diff,
    }

    return {"receipt": receipt, "sha256": _sha256_bytes(_json_bytes(receipt))}


def check_legacy_review(
    changes: list[dict[str, Any]], reviewed: str, current: str, digest: str | None
) -> None:
    """Only a complete v0.0.8 batch can use explicit owner review."""
    if reviewed != current or not digest:
        raise GraphCLIError("commit_conflict", "review the current graph diff and proposal digest")
    keys = {"mutation_id", "op", "payload", "actor", "staged_at"}
    if any(set(change) not in (keys, keys | {"grant_id"}) for change in changes):
        raise GraphCLIError("commit_conflict", "expected only legacy graph proposals")


def validate_stage(store: dict[str, Any]) -> None:
    """Refuse incomplete stage files before any project can rewrite the shared store."""
    projects = store.get("projects")
    if not isinstance(projects, dict):
        raise GraphCLIError("corrupt_store", "invalid graph stage projects")
    for entry in projects.values():
        if not isinstance(entry, dict) or "base_commit" not in entry:
            raise GraphCLIError("corrupt_store", "invalid graph stage entry")
        changes = entry.get("mutations")
        if not isinstance(changes, list) or not changes:
            raise GraphCLIError("corrupt_store", "missing graph mutations")
        for change in changes:
            if not isinstance(change, dict) or not isinstance(change.get("payload"), dict):
                raise GraphCLIError("corrupt_store", "invalid graph mutation")


def verify(
    project_id: str, entry: dict[str, Any], committed: dict[str, Any]
) -> dict[str, Any] | None:
    """The graph rename is the decision point. Never apply a prepared edit during recovery."""
    pending = entry["pending_commit"]
    if not isinstance(pending, dict) or not isinstance(pending.get("receipt"), dict):
        raise GraphCLIError("corrupt_store", "invalid pending graph commit")
    receipt = pending["receipt"]
    parent = entry.get("base_commit")
    if (
        pending.get("sha256") != _sha256_bytes(_json_bytes(receipt))
        or committed.get("project_id") != project_id
        or receipt.get("project_id") != project_id
        or receipt.get("parent_commit") != parent
        or receipt.get("proposal_digest") != proposal_digest(project_id, parent, entry["mutations"])
    ):
        raise GraphCLIError("corrupt_store", "pending graph receipt does not match proposals")
    if committed["head_commit"] == parent:
        return None
    if (
        committed["head_commit"] != receipt["commit_sha256"]
        or _state_digest(committed) != receipt["state_sha256"]
    ):
        raise GraphCLIError("commit_conflict", "graph does not match the pending commit")
    return receipt


def retain(store: dict[str, Any], receipt: dict[str, Any]) -> bool:
    """Reject oversized history before advancing the head, and avoid duplicate receipts."""
    project_id = receipt["project_id"]
    history = store["projects"].get(project_id, [])
    for prior in history:
        if prior["commit_sha256"] == receipt["commit_sha256"]:
            if prior != receipt:
                raise GraphCLIError("corrupt_store", "conflicting graph receipts")
            return False
    store["projects"][project_id] = [*history, receipt][-LIMITS.notebook_graph_commits_kept :]
    if len(_json_bytes(store)) > LIMITS.notebook_project_max_bytes:
        raise GraphCLIError("writeback_failed", "graph receipt history exceeds the store limit")
    return True


def wire_store(payload: dict[str, Any]) -> dict[str, Any]:
    """Fence v0.0.8 writers that remove every assertion matching one edge triple."""
    schema = payload["schema"]
    if schema == "synth.notebook-graph-state.v1" and any("selector" in edge for edge in payload["edges"]):
        return {**payload, "schema": "synth.notebook-graph-state.v2"}
    # Older clients can also commit without checking the grant or base revision.
    if schema == "synth.notebook-graph-stage.v1" and any(
        "pending_commit" in entry or any("project_revision" in change for change in entry["mutations"])
        for entry in payload["projects"].values()
    ):
        return {**payload, "schema": "synth.notebook-graph-stage.v2"}
    return payload


def normalize_schema(parsed: object, expected: str) -> None:
    if expected not in ("synth.notebook-graph-stage.v1", "synth.notebook-graph-state.v1"):
        return
    if isinstance(parsed, dict) and parsed.get("schema") == expected.removesuffix("v1") + "v2":
        parsed["schema"] = expected
