"""Chautauqua Lite weakest-dependency epistemic floor projection across a Lean cone.

Pure read-only projection over
`project_dependency_graph`, active locks, adversarial checks, and Lean check receipts.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from enum import StrEnum
from typing import Any

from synth_code.notebook_lean_statement import statement_in_full
from synth_code.notebook_project import NotebookProject, ProjectSnapshot
from synth_code.notebook_theory_epistemic import epistemic_summary
from synth_code.notebook_theory_graph import project_dependency_graph

from .limits import LIMITS

__all__ = ("FloorState", "weakest_dependency_floor")

_MAX_CONE_NODES = LIMITS.notebook_theory_graph_max_lean_files * 64
_MAX_BLOCKERS = LIMITS.notebook_chautauqua_blockers_max


class FloorState(StrEnum):
    """Weakest-dependency epistemic floor, ordered strictly weakest -> strongest."""

    MISSING_OR_UNREAD = "missing_or_unread"
    STATEMENT_DRIFTED = "statement_drifted"
    HAS_SORRY = "has_sorry"
    CHECK_FAILED = "check_failed"
    UNCHECKED_OR_STALE = "unchecked_or_stale"
    ADVERSARIAL_FAILED = "adversarial_failed"
    CORRESPONDENCE_DISAGREES = "correspondence_disagrees"
    REVIEW_PENDING = "review_pending"
    VERIFIED = "verified"


_FLOOR_RANK: dict[FloorState, int] = {state: index for index, state in enumerate(FloorState)}


def _latest_receipt(
    receipts: list[dict[str, Any]], *, file: str, name: str, block_id: str | None = None
) -> dict[str, Any] | None:
    matched = [
        record
        for record in receipts
        if record["preview"]["target"]["file"] == file
        and record["preview"]["target"]["name"] == name
        and (block_id is None or record["preview"]["block_id"] == block_id)
    ]
    return max(matched, key=lambda item: str(item.get("created_at") or "")) if matched else None


def _cone(
    graph: Mapping[str, Any], *, file: str, name: str
) -> tuple[list[tuple[dict[str, Any], list[str]]], bool]:
    """Bounded transitive dependency cone of (file, name) with shortest paths from target."""
    declarations = graph.get("declarations") or []
    by_key = {(item["file"], item["name"]): item for item in declarations}
    by_name: dict[str, list[dict[str, Any]]] = {}
    for item in declarations:
        by_name.setdefault(item["name"], []).append(item)
    root = by_key.get((file, name))
    if root is None:
        return [], True
    visited: set[tuple[str, str]] = {(file, name)}
    queue: deque[tuple[dict[str, Any], list[str]]] = deque([(root, [name])])
    ordered: list[tuple[dict[str, Any], list[str]]] = [(root, [name])]
    while queue:
        current, path = queue.popleft()
        for dependency_name in current.get("depends_on") or []:
            for candidate in by_name.get(dependency_name, []):
                candidate_key = (candidate["file"], candidate["name"])
                if candidate_key in visited:
                    continue
                if len(ordered) >= _MAX_CONE_NODES:
                    return ordered, False
                visited.add(candidate_key)
                next_path = [*path, candidate["name"]]
                ordered.append((candidate, next_path))
                queue.append((candidate, next_path))
    return ordered, True


def _classify_node(
    node: Mapping[str, Any],
    *,
    is_target: bool,
    graph_complete: bool,
    epistemic: Mapping[str, Any],
    lock_info: Mapping[str, Any],
    adversarial_info: Mapping[str, Any],
) -> tuple[FloorState, str]:
    if not graph_complete and node.get("proof_state") == "unknown":
        return FloorState.MISSING_OR_UNREAD, "dependency files unread"
    if lock_info["drifted"]:
        return FloorState.STATEMENT_DRIFTED, "locked statement drifted"
    compiles = epistemic["compiles"]
    axioms = epistemic["axioms"]
    correspondence = epistemic["correspondence"]
    if node.get("has_sorry") or node.get("proof_state") == "open" or axioms["state"] == "sorry":
        return FloorState.HAS_SORRY, "contains sorry"
    if compiles["state"] in {
        "failed",
        "refused",
        "limited",
        "cancelled",
        "in_doubt",
        "unconfirmed",
        "unavailable",
    }:
        return FloorState.CHECK_FAILED, f"check {compiles['state']}"
    if axioms["state"] == "unapproved":
        return FloorState.CHECK_FAILED, "unapproved axioms"
    if compiles["state"] != "compiled" or axioms["stale"]:
        return FloorState.UNCHECKED_OR_STALE, "unchecked or stale"
    if axioms["state"] == "unverified":
        return FloorState.UNCHECKED_OR_STALE, "axioms unverified"
    if axioms["state"] != "clean":
        return FloorState.CHECK_FAILED, f"axioms {axioms['state']}"
    if lock_info["state"] == "locked_unsure":
        return FloorState.UNCHECKED_OR_STALE, "text around the locked statement changed"
    if adversarial_info["state"] == "failed":
        return FloorState.ADVERSARIAL_FAILED, "adversarial check failed"
    if correspondence["state"] == "disagrees":
        return FloorState.CORRESPONDENCE_DISAGREES, "correspondence disagrees"
    if correspondence["state"] != "agrees":
        return FloorState.REVIEW_PENDING, "correspondence unreviewed"
    if is_target and adversarial_info["state"] != "passed":
        return FloorState.REVIEW_PENDING, "adversarial check pending"
    return FloorState.VERIFIED, "verified"


def weakest_dependency_floor(
    project: NotebookProject,
    snapshot: ProjectSnapshot,
    receipts: list[dict[str, Any]],
    *,
    file: str,
    name: str,
    locks: Mapping[tuple[str, str], dict[str, Any]],
    adversarial_records: list[dict[str, Any]],
    evaluate_lock_fn: Callable[..., dict[str, Any]],
    evaluate_adversarial_fn: Callable[..., dict[str, Any]],
    block_id: str | None = None,
    graph: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute the weakest epistemic state across a declaration's full transitive dependency cone."""
    dependency_graph = graph if graph is not None else project_dependency_graph(project)
    cone_nodes, cone_complete = _cone(dependency_graph, file=file, name=name)
    if not cone_nodes:
        return {
            "state": FloorState.MISSING_OR_UNREAD.value,
            "weakest_declaration": name,
            "weakest_file": file,
            "weakest_line": None,
            "path": [name],
            "reason": "declaration missing from graph",
            "cone_count": 0,
            "checked_count": 0,
            "locked_count": 0,
            "blockers": [],
        }

    source_cache: dict[str, str | None] = {}
    graph_complete = bool(dependency_graph.get("complete", False)) and cone_complete
    evaluated: list[tuple[int, int, FloorState, dict[str, Any], list[str], str]] = []
    checked_count = 0
    locked_count = 0

    for index, (node, path) in enumerate(cone_nodes):
        node_file, node_name = node["file"], node["name"]
        statement = None
        if (node_file, node_name) in locks or any(
            record.get("file") == node_file and record.get("name") == node_name for record in adversarial_records
        ):
            statement = statement_in_full(project.root, node_file, node_name)
        source_digest = node.get("source_digest")
        lock_info = evaluate_lock_fn(
            locks.get((node_file, node_name)),
            current=statement,
            current_source_digest=source_digest,
        )
        if lock_info["locked"]:
            locked_count += 1
        adversarial_info = evaluate_adversarial_fn(
            adversarial_records,
            file=node_file,
            name=node_name,
            current=statement,
            current_source_digest=source_digest,
        )
        latest = _latest_receipt(
            receipts, file=node_file, name=node_name, block_id=block_id if index == 0 else None
        )
        epistemic, _, _ = epistemic_summary(
            project,
            snapshot,
            latest,
            block_id=block_id if index == 0 else None,
            file=node_file,
            name=node_name,
            source_cache=source_cache,
        )
        if epistemic["compiles"]["state"] == "compiled" and epistemic["axioms"]["state"] == "clean":
            checked_count += 1
        if index > 0 and node.get("kind") not in {"theorem", "lemma"}:
            if lock_info["drifted"]:
                state, reason = FloorState.STATEMENT_DRIFTED, "locked statement drifted"
            elif node.get("has_sorry"):
                state, reason = FloorState.HAS_SORRY, "contains sorry"
            elif node.get("kind") == "axiom":
                state, reason = FloorState.CHECK_FAILED, "custom axiom in cone"
            else:
                state, reason = FloorState.VERIFIED, "definition"
        else:
            state, reason = _classify_node(
                node,
                is_target=(index == 0),
                graph_complete=graph_complete,
                epistemic=epistemic,
                lock_info=lock_info,
                adversarial_info=adversarial_info,
            )
        evaluated.append((_FLOOR_RANK[state], len(path), state, node, path, reason))

    if not cone_complete:
        evaluated.append(
            (
                _FLOOR_RANK[FloorState.MISSING_OR_UNREAD],
                len(cone_nodes),
                FloorState.MISSING_OR_UNREAD,
                cone_nodes[0][0],
                [name],
                "dependency cone limit reached",
            )
        )

    evaluated.sort(key=lambda item: (item[0], item[1], item[3]["file"], item[3]["name"]))
    _, _, weakest_state, weakest_node, weakest_path, weakest_reason = evaluated[0]
    blockers = [
        {
            "declaration": node["name"],
            "file": node["file"],
            "line": node["line"],
            "state": state.value,
            "reason": reason,
            "path": path,
        }
        for _, _, state, node, path, reason in evaluated
        if state is not FloorState.VERIFIED
    ][:_MAX_BLOCKERS]
    return {
        "state": weakest_state.value,
        "weakest_declaration": weakest_node["name"],
        "weakest_file": weakest_node["file"],
        "weakest_line": weakest_node["line"],
        "path": weakest_path,
        "reason": weakest_reason,
        "cone_count": len(cone_nodes),
        "checked_count": checked_count,
        "locked_count": locked_count,
        "blockers": blockers,
    }
