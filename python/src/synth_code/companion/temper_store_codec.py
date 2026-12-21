"""Durable JSON codec for session Temper automation stores (`synth.temper-session-store.v1`)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Final

from ..temper import (
    ActionSpec,
    CronSchedule,
    CronWakeSpec,
    DagEdge,
    DagNodeSpec,
    DagResourceLimits,
    DagSpec,
    EventTriggerSpec,
    GuardSpec,
    NodeResourceLimits,
    OutputRefView,
    PortSpec,
    StreamHealth,
    StreamSubscription,
    StreamSubscriptionSpec,
    SubscriptionLifecycle,
    ValueType,
)
from ..temper.errors import (
    TEMPER_LIMITS,
    normalize_enum,
    validate_non_negative_int,
    validate_timestamp_ms,
)
from .storage import canonical

__all__ = (
    "TEMPER_STORE_SCHEMA",
    "atomic_write_json",
    "cron_spec_from_dict",
    "cron_spec_to_dict",
    "dag_spec_from_dict",
    "dag_spec_to_dict",
    "event_trigger_from_dict",
    "event_trigger_to_dict",
    "output_from_dict",
    "resolve_store_path",
    "stream_from_dict",
    "workspace_temper_store_path",
)

TEMPER_STORE_SCHEMA: Final[str] = "synth.temper-session-store.v1"


def workspace_temper_store_path(workspace: Path) -> Path:
    """Canonical workspace-local durable Temper automation store path."""
    return workspace / ".synth" / "temper" / "automations.json"


def resolve_store_path(local: Any) -> Path | None:
    """Resolve the backing Temper store file for `local` without creating directories."""
    explicit = getattr(local, "temper_store_path", None)
    if explicit is not None:
        return Path(explicit)
    workspace = getattr(local, "workspace", None)
    if isinstance(workspace, (str, Path)):
        ws_store = workspace_temper_store_path(Path(workspace))
        if ws_store.is_file():
            return ws_store
    root = getattr(local, "root", None)
    if isinstance(root, (str, Path)):
        legacy = Path(root) / "temper-automations.json"
        if legacy.is_file() or not isinstance(workspace, (str, Path)):
            return legacy
    if isinstance(workspace, (str, Path)):
        return workspace_temper_store_path(Path(workspace))
    return None


def cron_spec_to_dict(spec: CronWakeSpec) -> dict[str, Any]:
    return {
        "automation_id": spec.automation_id,
        "label": spec.label,
        "expression": spec.schedule.expression,
        "timezone_name": spec.schedule.timezone_name,
        "action": spec.action.to_dict(),
        "target_summary": spec.target_summary,
        "owner_role": spec.owner_role,
        "linked_panels": list(spec.linked_panels),
    }


def cron_spec_from_dict(raw: Mapping[str, Any]) -> CronWakeSpec:
    return CronWakeSpec(
        automation_id=raw["automation_id"],
        label=raw["label"],
        schedule=CronSchedule(
            raw["expression"],
            timezone_name=raw.get("timezone_name", "UTC"),
        ),
        action=ActionSpec.from_dict(raw["action"]),
        target_summary=raw.get("target_summary", ""),
        owner_role=raw.get("owner_role", "owner"),
        linked_panels=tuple(raw.get("linked_panels", ())),
    )


def dag_spec_to_dict(spec: DagSpec) -> dict[str, Any]:
    return {
        "dag_id": spec.dag_id,
        "label": spec.label,
        "owner_role": spec.owner_role,
        "target_summary": spec.target_summary,
        "linked_panels": list(spec.linked_panels),
        "resources": {
            "max_concurrent_nodes": spec.resources.max_concurrent_nodes,
            "max_total_attempts": spec.resources.max_total_attempts,
            "max_wall_seconds": spec.resources.max_wall_seconds,
        },
        "nodes": [
            {
                "node_id": node.node_id,
                "label": node.label,
                "action": node.action.to_dict(),
                "depends_on": list(node.depends_on),
                "inputs": [
                    {"name": p.name, "value_type": p.value_type.value, "required": p.required}
                    for p in node.inputs
                ],
                "outputs": [
                    {"name": p.name, "value_type": p.value_type.value, "required": p.required}
                    for p in node.outputs
                ],
                "resources": {
                    "max_attempts": node.resources.max_attempts,
                    "timeout_seconds": node.resources.timeout_seconds,
                    "max_memory_mb": node.resources.max_memory_mb,
                },
            }
            for node in spec.nodes
        ],
        "edges": [
            {
                "from_node": edge.from_node,
                "from_output": edge.from_output,
                "to_node": edge.to_node,
                "to_input": edge.to_input,
            }
            for edge in spec.edges
        ],
    }


def dag_spec_from_dict(raw: Mapping[str, Any]) -> DagSpec:
    res_raw = raw.get("resources") or {}
    nodes: list[DagNodeSpec] = []
    for item in raw.get("nodes", ()):
        node_res = item.get("resources") or {}
        nodes.append(
            DagNodeSpec(
                node_id=item["node_id"],
                label=item["label"],
                action=ActionSpec.from_dict(item["action"]),
                depends_on=tuple(item.get("depends_on", ())),
                inputs=tuple(
                    PortSpec(p["name"], ValueType(p["value_type"]), required=p.get("required", True))
                    for p in item.get("inputs", ())
                ),
                outputs=tuple(
                    PortSpec(p["name"], ValueType(p["value_type"]), required=p.get("required", True))
                    for p in item.get("outputs", ())
                ),
                resources=NodeResourceLimits(
                    max_attempts=node_res.get("max_attempts", 1),
                    timeout_seconds=node_res.get("timeout_seconds", TEMPER_LIMITS.label_chars_max),
                    max_memory_mb=node_res.get("max_memory_mb", TEMPER_LIMITS.history_entries_max),
                ),
            )
        )
    edges = tuple(
        DagEdge(
            from_node=e["from_node"],
            from_output=e["from_output"],
            to_node=e["to_node"],
            to_input=e["to_input"],
        )
        for e in raw.get("edges", ())
    )
    return DagSpec(
        dag_id=raw["dag_id"],
        label=raw["label"],
        nodes=tuple(nodes),
        edges=edges,
        resources=DagResourceLimits(
            max_concurrent_nodes=res_raw.get("max_concurrent_nodes", TEMPER_LIMITS.dag_concurrent_nodes_max),
            max_total_attempts=res_raw.get("max_total_attempts", TEMPER_LIMITS.dag_nodes_max),
            max_wall_seconds=res_raw.get("max_wall_seconds", TEMPER_LIMITS.history_entries_max),
        ),
        owner_role=raw.get("owner_role", "owner"),
        target_summary=raw.get("target_summary", ""),
        linked_panels=tuple(raw.get("linked_panels", ())),
    )


def stream_from_dict(raw: Mapping[str, Any]) -> StreamSubscription:
    spec = StreamSubscriptionSpec.from_dict(raw["spec"])
    last_activity = validate_timestamp_ms(raw["last_activity_ms"], "stream.last_activity_ms")
    cursor = validate_non_negative_int(raw["last_committed_cursor"], "stream.last_committed_cursor")
    sub = StreamSubscription(spec, connected_at_ms=last_activity, initial_cursor=cursor)
    sub._dropped_total = validate_non_negative_int(raw.get("dropped_total", 0), "stream.dropped_total")
    sub._backpressure_events = validate_non_negative_int(
        raw.get("backpressure_events", 0), "stream.backpressure_events"
    )
    sub._delivered_total = validate_non_negative_int(raw.get("delivered_total", 0), "stream.delivered_total")
    lifecycle = normalize_enum(raw.get("lifecycle", SubscriptionLifecycle.ACTIVE), SubscriptionLifecycle, "lifecycle")
    health = normalize_enum(raw.get("health", StreamHealth.LIVE), StreamHealth, "health")
    if lifecycle is SubscriptionLifecycle.PAUSED:
        sub.pause(reason="restored_paused", timestamp_ms=last_activity)
    elif lifecycle is SubscriptionLifecycle.DISABLED:
        sub.disable(reason="restored_disabled", timestamp_ms=last_activity)
    elif lifecycle is SubscriptionLifecycle.REMOVED:
        sub.remove(reason="restored_removed", timestamp_ms=last_activity)
    elif health is StreamHealth.FAILED:
        sub.mark_failed(
            code=str(raw.get("failure_code") or "stream_failed"),
            detail=str(raw.get("failure_detail") or "Stream failed."),
            timestamp_ms=last_activity,
        )
    else:
        sub._health = health
        sub._handle_attached = bool(raw.get("handle_attached", True))
    return sub


def event_trigger_to_dict(spec: EventTriggerSpec) -> dict[str, Any]:
    return {
        "trigger_id": spec.trigger_id,
        "automation_id": spec.automation_id,
        "event_kind": spec.event_kind,
        "action": spec.action.to_dict(),
        "filters": [flt.to_dict() for flt in spec.filters],
        "cooldown_ms": spec.cooldown_ms,
        "max_concurrent": spec.max_concurrent,
        "max_recursion_depth": spec.max_recursion_depth,
        "dedupe_fields": list(spec.dedupe_fields),
        "enabled": spec.enabled,
    }


def event_trigger_from_dict(raw: Mapping[str, Any]) -> EventTriggerSpec:
    return EventTriggerSpec(
        trigger_id=raw["trigger_id"],
        automation_id=raw["automation_id"],
        event_kind=raw["event_kind"],
        action=ActionSpec.from_dict(raw["action"]),
        filters=tuple(GuardSpec.from_dict(flt) for flt in raw.get("filters", ())),
        cooldown_ms=raw.get("cooldown_ms", 0),
        max_concurrent=raw.get("max_concurrent", 1),
        max_recursion_depth=raw.get("max_recursion_depth", TEMPER_LIMITS.event_recursion_depth_max),
        dedupe_fields=tuple(raw.get("dedupe_fields", ())),
        enabled=raw.get("enabled", True),
    )


def output_from_dict(raw: Mapping[str, Any]) -> OutputRefView:
    return OutputRefView(
        ref_id=str(raw["ref_id"]),
        kind=str(raw["kind"]),
        label=str(raw["label"]),
        summary=str(raw["summary"]),
        timestamp_ms=raw.get("timestamp_ms"),
    )


def atomic_write_json(path: Path, payload: Mapping[str, Any]) -> tuple[int, int]:
    """Atomically write canonical JSON with owner-only permissions and return `(mtime_ns, size)`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = canonical(payload)
    pending: Path | None = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".temper-", delete=False) as handle:
            pending = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            os.fchmod(handle.fileno(), 0o600)
            os.fsync(handle.fileno())
        os.replace(pending, path)
        pending = None
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
    st = path.stat()
    return (st.st_mtime_ns, st.st_size)
