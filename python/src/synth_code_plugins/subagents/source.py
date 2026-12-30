"""Canonical node state and side-agent provenance fed to linked views."""

from __future__ import annotations

import json
from datetime import UTC, datetime

_KINDS = frozenset(
    {
        "node.opened",
        "node.status",
        "node.closed",
        "node.refused",
        "delegation.refused",
        "wake.fired",
        "wake.scheduled",
        "agent_wakes.armed",
    }
)
_NODES_MAX = 24
_PROVENANCE_CHARS = 96
_MAX_EXTRACT_DEPTH = 8
_CLOSED_STATUSES = frozenset(
    {
        "completed",
        "errored",
        "failed",
        "interrupted",
        "shutdown",
        "cancelled",
        "refused",
        "timed_out",
        "budget_exceeded",
    }
)
_CLOSED_STATES = frozenset({"complete", "closed", "cancelled", "failed", "refused"})
_MONITOR_SCOPES = {
    "own_only": "Own monitors",
    "cross_agent": "All monitors",
    "none": "No monitors",
}


def _clean_text(value: object, limit: int = _PROVENANCE_CHARS) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


def _int_or_none(value: object) -> int | None:
    if type(value) is int and value >= 0:
        return value
    return None


def normalize_monitor_scope(raw: object) -> str:
    """Normalize raw monitor scope codes into concise owner-facing labels."""
    text = _clean_text(raw)
    if not text:
        return ""
    return _MONITOR_SCOPES.get(text.lower(), text)


def format_next_scheduled(value: object) -> str:
    """Format an explicit next_scheduled string or epoch-ms due timestamp concisely."""
    if isinstance(value, str):
        return _clean_text(value)
    if type(value) is int and 0 < value < 253402300800000:
        return datetime.fromtimestamp(value / 1000, tz=UTC).astimezone().strftime("%H:%M:%S")
    return ""


def delegation_capacity(
    open_count: int,
    limit: int | None,
    *,
    refused: bool = False,
) -> dict:
    """Compute canonical delegation capacity counts, state, warning flag, and label."""
    open_n = max(0, int(open_count))
    if limit is None:
        return {
            "delegation_open": open_n,
            "delegation_limit": None,
            "agent_assignment_limit": None,
            "state": "refused" if refused else "unbounded",
            "warning": bool(refused),
            "at_limit": bool(refused),
            "label": "Capacity full" if refused else "",
        }
    limit_n = max(0, int(limit))
    at_limit = refused or limit_n == 0 or open_n >= limit_n
    near_limit = limit_n > 0 and not at_limit and (limit_n >= 2 and open_n >= limit_n - 1)
    if at_limit:
        state = "full"
        label = f"Capacity full ({open_n}/{limit_n})" if limit_n > 0 else "Capacity full"
    elif near_limit:
        state = "near_limit"
        label = f"Slots: {open_n}/{limit_n} · Near limit"
    else:
        state = "ok"
        label = f"Slots: {open_n}/{limit_n}"
    return {
        "delegation_open": open_n,
        "delegation_limit": limit_n,
        "agent_assignment_limit": limit_n,
        "state": state,
        "warning": at_limit or near_limit,
        "at_limit": at_limit,
        "label": label,
    }


def _extract_wake_reason(row: dict, *, _depth: int = 0) -> str:
    if _depth >= _MAX_EXTRACT_DEPTH or not isinstance(row, dict):
        return ""
    raw = row.get("wake_reason")
    if isinstance(raw, dict):
        raw = raw.get("reason") or raw.get("label") or raw.get("kind")
    text = _clean_text(raw)
    if text:
        return text
    lifecycle = row.get("lifecycle")
    if isinstance(lifecycle, dict):
        return _extract_wake_reason(lifecycle, _depth=_depth + 1)
    return ""


def _extract_monitor_scope(row: dict, *, _depth: int = 0) -> str:
    if _depth >= _MAX_EXTRACT_DEPTH or not isinstance(row, dict):
        return ""
    for key in ("monitor_scope", "monitors"):
        scope = normalize_monitor_scope(row.get(key))
        if scope:
            return scope
    lifecycle = row.get("lifecycle")
    if isinstance(lifecycle, dict):
        scope = _extract_monitor_scope(lifecycle, _depth=_depth + 1)
        if scope:
            return scope
        for entry in lifecycle.get("policy") or ():
            if isinstance(entry, str) and entry.startswith("Monitor access · "):
                return _clean_text(entry.removeprefix("Monitor access · "))
    return ""


def _extract_next_scheduled(row: dict, *, _depth: int = 0) -> str:
    if _depth >= _MAX_EXTRACT_DEPTH or not isinstance(row, dict):
        return ""
    for key in ("next_scheduled", "due_ms"):
        formatted = format_next_scheduled(row.get(key))
        if formatted:
            return formatted
    lifecycle = row.get("lifecycle")
    if isinstance(lifecycle, dict):
        return _extract_next_scheduled(lifecycle, _depth=_depth + 1)
    return ""


def _extract_limit(mapping: dict | None, *, _depth: int = 0) -> int | None:
    if _depth >= _MAX_EXTRACT_DEPTH or not isinstance(mapping, dict):
        return None
    for key in ("agent_assignment_limit", "delegation_limit", "concurrent", "limit"):
        value = _int_or_none(mapping.get(key))
        if value is not None:
            return value
    for nested_key in ("delegation_capacity", "delegation", "limits"):
        nested = mapping.get(nested_key)
        if isinstance(nested, dict):
            found = _extract_limit(nested, _depth=_depth + 1)
            if found is not None:
                return found
    return None


def _extract_open(mapping: dict | None, *, _depth: int = 0) -> int | None:
    if _depth >= _MAX_EXTRACT_DEPTH or not isinstance(mapping, dict):
        return None
    for key in ("delegation_open", "open"):
        value = _int_or_none(mapping.get(key))
        if value is not None:
            return value
    nested = mapping.get("delegation_capacity")
    if isinstance(nested, dict):
        return _extract_open(nested, _depth=_depth + 1)
    return None


def side_provenance_row(
    row: dict,
    *,
    fallback_open: int = 0,
    fallback_limit: int | None = None,
    refused: bool = False,
) -> dict:
    """Project one side-agent provenance and delegation-capacity record."""
    lifecycle = row.get("lifecycle") if isinstance(row.get("lifecycle"), dict) else {}
    open_count = _extract_open(row)
    if open_count is None:
        open_count = _extract_open(lifecycle)
    if open_count is None:
        open_count = fallback_open
    limit = _extract_limit(row)
    if limit is None:
        limit = _extract_limit(lifecycle)
    if limit is None:
        limit = fallback_limit
    cap = delegation_capacity(open_count, limit, refused=refused)
    return {
        "id": str(row.get("id") or row.get("role") or row.get("node") or ""),
        "status": str(row.get("status") or row.get("state") or "unknown"),
        "wake_reason": _extract_wake_reason(row),
        "monitor_scope": _extract_monitor_scope(row),
        "next_scheduled": _extract_next_scheduled(row),
        "delegation_open": cap["delegation_open"],
        "delegation_limit": cap["delegation_limit"],
        "agent_assignment_limit": cap["agent_assignment_limit"],
        "delegation_capacity": cap,
    }


def _is_active_node(node: dict) -> bool:
    status = str(node.get("status") or "").lower()
    state = str(node.get("state") or "").lower()
    return status not in _CLOSED_STATUSES and state not in _CLOSED_STATES


def snapshot_nodes(snapshot: dict) -> dict:
    """Project subagent nodes with open/active nodes prioritized over closed history,
    plus side-agent provenance and delegation capacity.

    Closed nodes from earlier rounds must never crowd out active subagents in later rounds
    (e.g. rounds 40..50+ when total historical subagents exceed ``_NODES_MAX``).
    """
    active: list[dict] = []
    closed: list[dict] = []
    raw_sides: list[dict] = []
    for node in snapshot.get("nodes") or ():
        node_class = node.get("class")
        if node_class == "side":
            raw_sides.append(node)
            continue
        if node_class != "subagent":
            continue
        goal = node.get("goal")
        row = {
            "id": node["id"],
            "status": node["status"],
            "goal": goal[:256] if isinstance(goal, str) else "",
            "parent": node.get("parent") or "",
        }
        if wake_reason := _extract_wake_reason(node):
            row["wake_reason"] = wake_reason
        if monitor_scope := _extract_monitor_scope(node):
            row["monitor_scope"] = monitor_scope
        if next_scheduled := _extract_next_scheduled(node):
            row["next_scheduled"] = next_scheduled
        if _is_active_node(node):
            active.append(row)
        else:
            closed.append(row)
    if len(active) >= _NODES_MAX:
        rows = active[-_NODES_MAX:]
    else:
        remaining = _NODES_MAX - len(active)
        rows = active + closed[-remaining:] if remaining > 0 else active

    open_override = _extract_open(snapshot)
    open_count = open_override if open_override is not None else len(active)
    limit = _extract_limit(snapshot)
    refused = bool(
        snapshot.get("delegation_refused")
        or snapshot.get("refusal_code") == "agent_assignment_limit"
    )
    cap = delegation_capacity(open_count, limit, refused=refused)

    seen_sides: dict[str, dict] = {}
    for entry in raw_sides:
        projected = side_provenance_row(
            entry, fallback_open=open_count, fallback_limit=limit, refused=refused
        )
        if projected["id"]:
            seen_sides[projected["id"]] = projected
    for entry in snapshot.get("side_agents") or ():
        if not isinstance(entry, dict):
            continue
        projected = side_provenance_row(
            entry, fallback_open=open_count, fallback_limit=limit, refused=refused
        )
        if projected["id"]:
            seen_sides[projected["id"]] = projected

    return {
        "nodes": rows,
        "side_agents": list(seen_sides.values())[:_NODES_MAX],
        "delegation_open": cap["delegation_open"],
        "delegation_limit": cap["delegation_limit"],
        "agent_assignment_limit": cap["agent_assignment_limit"],
        "delegation_capacity": cap,
    }


def follow(source, endpoint):
    if endpoint is not None:
        raise ValueError("Subagents use the active gateway")
    from synth_code_plugins._sdk.push import native_changes

    native_changes(source, snapshot_nodes, _KINDS, operation="nodes.active")


def subagent_snapshot(active_nodes: dict) -> dict:
    """Bound the injected context from the per-turn canonical engine grant."""
    projected = snapshot_nodes(active_nodes)
    nodes = projected["nodes"]
    sides = projected["side_agents"]
    cap = projected["delegation_capacity"]
    has_cap = cap["delegation_limit"] is not None or cap["warning"]
    if not nodes and not sides and not has_cap and not active_nodes.get("truncated"):
        return {}
    selected = []
    summary: dict = {
        "assignments": selected,
        "truncated": bool(active_nodes.get("truncated")),
    }
    if has_cap:
        summary["delegation_open"] = cap["delegation_open"]
        summary["delegation_limit"] = cap["delegation_limit"]
        summary["agent_assignment_limit"] = cap["agent_assignment_limit"]
        if cap["warning"]:
            summary["delegation_warning"] = cap["state"]
    for node in nodes:
        selected.append(node)
        if len(json.dumps(summary | {"truncated": True}, ensure_ascii=False).encode("utf-8")) > 460:
            selected.pop()
            summary["truncated"] = True
            break
    if sides:
        compact_sides = []
        for row in sides:
            compact = {
                k: row[k]
                for k in ("id", "wake_reason", "monitor_scope", "next_scheduled")
                if row.get(k)
            }
            if not compact:
                continue
            compact_sides.append(compact)
            candidate = summary | {"side_agents": compact_sides}
            if len(json.dumps(candidate | {"truncated": True}, ensure_ascii=False).encode("utf-8")) > 460:
                compact_sides.pop()
                summary["truncated"] = True
                break
        if compact_sides:
            summary["side_agents"] = compact_sides
    return summary
