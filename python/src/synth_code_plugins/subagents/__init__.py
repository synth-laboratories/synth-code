"""Subagent task pills, selection dock, and a linked inspector."""

from functools import cache
from threading import Lock
from typing import TYPE_CHECKING

from .source import follow

if TYPE_CHECKING:
    from synth_code_plugins._sdk.pack import Pack

    PACK: Pack

__all__ = ["PACK", "follow", "present"]

_PACK_LOCK = Lock()

_STATUS_LABELS = {
    "pending_init": "Queued",
    "running": "Running",
    "interrupted": "Interrupted",
    "completed": "Done",
    "errored": "Failed",
    "shutdown": "Cancelled",
}


def _label(status):
    return _STATUS_LABELS.get(status, status)


def present(view, fact, frame, selected):
    from synth_code.views import Card, Pill, Table, TableRow

    rows = frame.get("nodes", fact.get("nodes", []))
    if view == "subagent-dock":
        return Table(
            ("Agent", "Status"),
            tuple(TableRow((row["id"], _label(row["status"])), row["id"]) for row in rows),
        )
    if view == "subagent-pill":
        return Pill(
            fact.get("id", "Subagent"),
            _label(frame.get("status", fact.get("status", "Unknown"))),
        )
    row = next((row for row in rows if row["id"] == selected), None)
    if row is None:
        return Card("Subagent Inspector")
    text_rows = (_label(row["status"]), row.get("goal", ""))
    return Card(row["id"], tuple(line for line in text_rows if line))


@cache
def _build_pack() -> "Pack":
    from synth_code_plugins._sdk.pack import load_pack
    from synth_code_plugins._sdk.records import COUNT, record, sequence, text

    flag = {"type": "boolean"}
    capacity = record(
        (
            "delegation_open",
            "delegation_limit",
            "agent_assignment_limit",
            "state",
            "warning",
            "at_limit",
            "label",
        ),
        delegation_open={"type": "integer"},
        delegation_limit=COUNT,
        agent_assignment_limit=COUNT,
        state=text(32),
        warning=flag,
        at_limit=flag,
        label=text(128),
    )
    node = record(
        ("id", "status"),
        id=text(96),
        status=text(64),
        goal=text(512),
        parent=text(96),
        wake_reason=text(96),
        monitor_scope=text(96),
        next_scheduled=text(96),
    )
    side_agent = record(
        ("id", "status"),
        id=text(96),
        status=text(64),
        wake_reason=text(96),
        monitor_scope=text(96),
        next_scheduled=text(96),
        delegation_open={"type": "integer"},
        delegation_limit=COUNT,
        agent_assignment_limit=COUNT,
        delegation_capacity=capacity,
    )
    return load_pack(
        __name__,
        {
            "subagents-state": record(
                id=text(96),
                status=text(64),
                nodes=sequence(node),
                side_agents=sequence(side_agent),
                delegation_open={"type": "integer"},
                delegation_limit=COUNT,
                agent_assignment_limit=COUNT,
                delegation_capacity=capacity,
            ),
            "subagent-key": record(("key",), key=text(95)),
        },
        present,
        follow,
        tiling="subagent-swarm",
    )


def __getattr__(name: str) -> "Pack":
    # The terminal loads the journal panel and status entry points independently.
    # Validate all schemas before returning the separate interactive pack.
    if name != "PACK":
        raise AttributeError(name)
    with _PACK_LOCK:
        return _build_pack()
