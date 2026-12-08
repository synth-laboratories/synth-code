"""Canonical node state fed to linked subagent views."""

from __future__ import annotations

import json

from synth_code_plugins._sdk.push import native_changes

_KINDS = frozenset({"node.opened", "node.status", "node.closed"})
_NODES_MAX = 24


def snapshot_nodes(snapshot: dict) -> dict:
    rows = []
    for node in snapshot["nodes"]:
        if len(rows) == _NODES_MAX:
            break
        goal = node.get("goal")
        if node.get("class") != "subagent":
            continue
        rows.append(
            {
                "id": node["id"],
                "status": node["status"],
                "goal": goal[:256] if isinstance(goal, str) else "",
                "parent": node.get("parent") or "",
            }
        )
    return {"nodes": rows}


def follow(source, endpoint):
    if endpoint is not None:
        raise ValueError("Subagents use the active gateway")
    native_changes(source, snapshot_nodes, _KINDS, operation="nodes.active")


def subagent_snapshot(active_nodes: dict) -> dict:
    """Bound the injected context from the per-turn canonical engine grant."""
    nodes = snapshot_nodes(active_nodes)["nodes"]
    if not nodes and not active_nodes.get("truncated"):
        return {}
    selected = []
    summary = {
        "assignments": selected,
        "truncated": bool(active_nodes.get("truncated")),
    }
    for node in nodes:
        selected.append(node)
        if len(json.dumps(summary | {"truncated": True}, ensure_ascii=False)) > 460:
            selected.pop()
            summary["truncated"] = True
            break
    return summary
