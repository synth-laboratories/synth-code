"""What waits behind the running turn, for the tray above the message box: the person's messages and chosen settings."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from ..context_checkpoint import CheckpointSizes
from ..effort_state import EffortState, EffortTiming, effort_label
from .desktop_waiting import OwnerQueue

__all__ = ("QueuedChange", "compact_queued_effort", "context_meter", "core_turn", "queue_action", "queued_changes",
           "running_model", "split_queue")


_RECAP_BYTES = 8192


class QueuedChange(StrEnum):
    """A setting that is chosen and does not hold yet."""

    EFFORT = "effort"
    MODEL = "model"


_ICONS = {QueuedChange.EFFORT: "gauge.medium", QueuedChange.MODEL: "cpu"}
_BOUNDARY = {EffortTiming.NEXT_TURN: "next turn", EffortTiming.AFTER_COMPACTION: "next compaction"}


def split_queue(items: list[dict[str, Any]], queue: OwnerQueue) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """ITEMS without the messages to Core that still wait, and those messages for the tray.

    A message stands where the agent first got it, also when a pause put it back. One that the person took back
    before any agent got it has no row.
    """
    unseen = {identity: seq for identity, seq in queue.withdrawn.items() if identity not in queue.taken_at}
    waiting, moved, kept = [], [], []
    for item in items:
        identity = item.get("input_id")
        if identity is None:
            # The row itself, never a copy: the views and results of a call find their row by what it is.
            if item["role"] != "activity" or item.get("seq") not in unseen.values():
                kept.append(item)
            continue
        item = {key: value for key, value in item.items() if key != "input_id"}
        if identity in unseen:
            continue
        elif item["recipient"] != "core":
            kept.append(item)
        elif identity in queue.waiting("core") and identity not in queue.taken_at:
            waiting.append({"id": identity, "seq": item.get("seq", 0), "text": item.get("whole", item["text"])})
        elif (taken := queue.taken_at.get(identity, 0)) > item.get("seq", taken) and identity in queue.waited:
            moved.append(item | {"seq": taken})
        else:
            kept.append(item)
    for item in moved:
        place = next((at for at, other in enumerate(kept) if other.get("seq", 0) > item["seq"]), len(kept))
        kept.insert(place, item)
    return kept, waiting


def queued_changes(target: Mapping[str, Any], running_model: str | None) -> list[dict[str, Any]]:
    """The choices for Core that hold later. RUNNING_MODEL answers the turn that works now, if one does."""
    rows = []
    state = EffortState.of(target)
    if state is not None and state.pending is not None:
        rows.append(_change(QueuedChange.EFFORT, f"Effort → {effort_label(state.pending.effort)}",
                            _BOUNDARY[state.pending.applies], f"In use: {effort_label(state.in_use)}", cancellable=True))
    chosen = target.get("model")
    if chosen and running_model and running_model != chosen:
        rows.append(_change(QueuedChange.MODEL, f"Model → {chosen}", _BOUNDARY[EffortTiming.NEXT_TURN],
                            f"In use: {running_model}", cancellable=False))
    return rows


def _change(kind: QueuedChange, label: str, when: str, detail: str, *, cancellable: bool) -> dict[str, Any]:
    return {"id": kind.value, "kind": kind.value, "label": label, "when": when, "detail": detail, "icon": _ICONS[kind],
            "cancellable": cancellable}


def context_meter(
    owner: Mapping[str, Any], target: Mapping[str, Any], *, checkpoints: CheckpointSizes | None = None,
) -> dict[str, Any] | None:
    """Expose the exact runtime policy, a measured input and the separate planning estimate."""
    usage = owner.get("context_usage") or {}
    meter = usage.get("compaction")
    if (not isinstance(meter, Mapping) or not meter.get("model") or meter["model"] != target.get("model")
            or not meter.get("provider") or meter["provider"] != target.get("provider")):
        return None
    state = EffortState.of(target)
    held = state.pending if state and state.pending and state.pending.applies is EffortTiming.AFTER_COMPACTION else None
    # Both revisions are journal positions, but they authorize different operations.
    revision = "queued_seq" if held else "context_seq"
    if (set(meter) & {"context_seq", "queued_seq"} != {revision}
            or type(meter[revision]) is not int or not 0 < meter[revision] < 2**63):
        return None
    docs = [doc for doc in owner.get("context_docs") or () if doc.get("role") == "core" and doc.get("state") == "used"]
    reading = dict(meter, in_use=effort_label(state.in_use) if state else "",
                   pending=effort_label(held.effort) if held else None,
                   documents=len(docs), reserved_bytes=usage.get("reserved_context_bytes"),
                   checkpoint_through=(owner.get("checkpoint") or {}).get("through"))
    reading.pop("last_summary_usage", None)
    reading.pop("summary_bytes_max", None)
    if meter.get("phase") in ("complete", "cancelled", "refused"):
        reading["summary_bytes_max"] = _RECAP_BYTES
    turn = meter.get("turn")
    if checkpoints is not None and isinstance(turn, str) and (comparison := checkpoints.comparison(turn)):
        reading["last_summary_usage"] = comparison
    return reading


def compact_queued_effort(
    client: Any, owner: Mapping[str, Any], target: Mapping[str, Any], args: Mapping[str, Any],
) -> dict[str, Any]:
    """Never turn a stale click into a different action. Recheck the selection in the commit too."""
    from ..slash import _checkpoint_input, _identifier

    revision = "queued_seq" if "queued_seq" in args else "context_seq"
    if (set(args) != {"epoch", "operation", "turn", revision} or not isinstance(args["operation"], str)
            or not _identifier(args["operation"]) or type(args[revision]) is not int
            or not 0 < args[revision] < 2**63 or not isinstance(args["turn"], str) or not args["turn"]):
        raise ValueError("invalid_arguments")
    meter = context_meter(owner, target)
    selection = {"turn": args["turn"], revision: args[revision]}
    if not meter or any(meter.get(key) != value for key, value in selection.items()):
        raise ValueError("The turn or context changed")
    if meter["phase"] in ("running", "awaiting_approval"):
        receipt = client.send("set_settings_apply", role="core", compact=selection)
        if type(receipt.get("requested_seq")) is not int:
            raise ValueError("Compaction unconfirmed")
        return {"status": "Compaction requested · next step", "requested": True}
    if meter["phase"] not in ("complete", "cancelled", "refused"):
        raise ValueError("Core is still stopping")
    operation = args["operation"]
    through, summary = _checkpoint_input(client, operation, summary_bytes_max=_RECAP_BYTES)
    receipt = client.send("checkpoint", id=operation, through=through, summary=summary, apply_effort=selection)
    recap = " · excerpts only" if summary.startswith("Excerpts only (") else ""
    change = f" · {meter['pending']} effort" if meter.get("pending") else ""
    return {"status": f"Compacted through #{receipt['through']}{change}{recap}"}


def queue_action(client: Any, action: str, args: Mapping[str, Any]) -> dict[str, str]:
    """Take a waiting message back, or give it to Core now.

    The runtime gives the message that it holds, whole and in one step (`src/input_queue/give.rs`). After a lost answer the
    message is where the journal says, and a second press gives it no second time. TEXT is what the tray showed.
    """
    from ..type_ahead import give_input, withdraw_input

    steering = action == "desktop-queue-steer"
    identity = args.get("id")
    if set(args) - {"text"} != {"epoch", "id"} or "text" in args and not steering or not isinstance(identity, str) or not identity:
        raise ValueError("invalid_arguments")
    if not steering:
        withdraw_input(client, identity)
        return {"status": "Removed from queue"}
    given = give_input(client, identity)
    if given.get("stopping"):
        return {"status": "Stopping…"}
    return {"status": "Steering…" if given.get("steering") else ""}


def running_model(active: Mapping[str, str], models: Mapping[str, str]) -> str | None:
    """The model of Core's running turn."""
    return next((models.get(turn) for turn, role in active.items() if role == "core"), None)


def core_turn(active: Mapping[str, str]) -> str | None:
    return next((turn for turn, role in active.items() if role == "core"), None)
