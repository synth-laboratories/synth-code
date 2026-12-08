"""Subagent task pills, selection dock, and a linked inspector."""

from synth_code.views import Card, Pill, Table, TableRow

from synth_code_plugins._sdk.pack import load_pack
from synth_code_plugins._sdk.records import record, sequence, text

from .source import follow

_NODE = record(
    ("id", "status"), id=text(96), status=text(64), goal=text(512), parent=text(96)
)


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


PACK = load_pack(
    __name__,
    {
        "subagents-state": record(id=text(96), status=text(64), nodes=sequence(_NODE)),
        "subagent-key": record(("key",), key=text(95)),
    },
    present,
    follow,
    tiling="subagent-swarm",
)
