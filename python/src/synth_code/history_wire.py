"""Validate authority and sequence boundaries of the generated history contract."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import Final, cast

from .blobs import read_blob
from .history_generated import SCHEMA_SHA256, DurableEvent, HistorySnapshot, InputPart
from .limits import LIMITS
from .schema_check import Check, compile_check

__all__ = [
    "PANEL_READER",
    "OwnerSteerRecord",
    "OwnerSteerStatus",
    "StepReceiptInvalid",
    "input_text",
    "message_text",
    "owner_steer_record",
    "owner_steer_rpc_status",
    "owner_steer_snapshot",
    "read_event",
    "read_history",
    "read_scoped_event",
    "received_text",
    "shown_input",
    "turn_steps",
    "whole_input",
    "written_parts",
]


# The one agent that is told which panel the person sees.
PANEL_READER: Final = "manager"


class StepReceiptInvalid(ValueError):
    """A persisted turn receipt's `steps` is not a shape this client wrote."""


def turn_steps(receipt: Mapping[str, object]) -> list[Mapping[str, object]]:
    """The step receipts of one turn. A legacy single-turn receipt reads as its only step."""
    if "steps" not in receipt:
        return [receipt]
    steps = receipt["steps"]
    if not isinstance(steps, list) or not steps or not all(isinstance(step, Mapping) for step in steps):
        raise StepReceiptInvalid("steps is not a non-empty list of step receipts")
    return steps


def input_text(parts: list[InputPart]) -> str:
    """Render text parts and show attachment size without fetching attachment contents."""
    return "\n".join(
        part["text"] if part["type"] == "text" else f"[Text attachment: {part['bytes']} bytes]"
        for part in parts
    )


def written_parts(block: Mapping) -> list[InputPart]:
    """The parts of an input that a person wrote, from its journal payload or its transcript block.

    `companion/screen_panel.py` stores one part below a person's words to Manager: the panels that were on screen.
    It is there for the model, so no client draws it. Every other stored part is a paste.
    """
    parts = block["parts"]
    if block.get("target") == PANEL_READER and [part["type"] for part in parts] == ["text", "blob"]:
        return parts[:1]
    return parts


def shown_input(block: Mapping) -> str:
    """The words of an input as every client draws them."""
    return input_text(written_parts(block))


def _stored_text(client, part: Mapping) -> str:
    try:
        return read_blob(client, part).decode("utf-8")
    except ValueError:  # Refused, damaged or no text. A lost connection is no fault of this part.
        return f"[Text attachment: {part['bytes']} bytes could not be read]"


def whole_input(client, block: Mapping) -> str:
    """The words of an input with its stored parts, joined as the model reads them (`resolve_parts` in src/input_queue.rs).

    A stored part that cannot be read is said in its place."""
    return "\n".join(part["text"] if part["type"] == "text" else _stored_text(client, part) for part in written_parts(block))


def received_text(event: Mapping) -> str:
    """The words of an `input.received` row, from its transcript block where the page carries one."""
    change = event.get("history_change")
    return shown_input({**event["payload"], **((change and change["upsert"]) or {})})


def message_text(client, payload: dict) -> str:
    """Resolve one durable message's inline text or run-scoped content reference."""
    text = payload.get("text")
    if isinstance(text, str):
        return text
    reference = payload["text_ref"]
    if type(reference["bytes"]) is not int or not 0 < reference["bytes"] <= 1_048_576:
        raise ValueError("Message text reference exceeds the Engine v2 text budget")
    return read_blob(client, reference).decode("utf-8")


def _event_envelope(raw: object, run: str) -> dict:
    if not isinstance(raw, dict):
        raise ConnectionError("Invalid durable journal event")
    sequence = raw.get("seq")
    if (
        raw.get("schema") != "synth-code.v2"
        or raw.get("version") != 2
        or raw.get("run") != run
        or type(sequence) is not int
        or sequence < 1
        or raw.get("id") != f"{run}/{sequence}"
        or raw.get("event_id") != raw["id"]
        or not isinstance(raw.get("kind"), str)
        or not isinstance(raw.get("payload"), dict)
    ):
        raise ConnectionError(f"Invalid Engine v2 journal event for run {run} at {sequence}")
    return raw


def read_scoped_event(raw: object, run: str) -> dict:
    """Read a run-scoped projection without accepting owner metadata."""
    event = _event_envelope(raw, run)
    if (
        any(name not in event or event[name] is not None for name in ("actor", "turn", "operation"))
        or any(
            name in event
            for name in ("actor_ref", "subject", "cause_ref", "links", "history_change")
        )
    ):
        raise ConnectionError(f"Invalid scoped journal event for run {run} at {event['seq']}")
    return event


def read_event(raw: object, run: str) -> DurableEvent:
    event = _event_envelope(raw, run)
    sequence = event["seq"]
    if (
        not isinstance(event.get("actor"), str)
        or not isinstance(event.get("actor_ref"), dict)
        or not isinstance(event.get("subject"), dict)
        or not isinstance(event.get("cause_ref"), dict)
    ):
        raise ConnectionError(f"Invalid Engine v2 journal event for run {run} at {sequence}")
    change = event.get("history_change")
    if change is not None and (not isinstance(change, dict) or change.get("cursor") != sequence):
        raise ConnectionError(f"Invalid history change for run {run} at {sequence}")
    return cast(DurableEvent, event)


@cache
def _snapshot_schema() -> Mapping:
    data = (Path(__file__).with_name("schema") / "history-v2.json").read_bytes()
    if hashlib.sha256(data).hexdigest() != SCHEMA_SHA256:
        raise ConnectionError("Engine v2 history schema and models disagree")
    return json.loads(data)


@cache
def _snapshot_check() -> Check:
    return compile_check(_snapshot_schema())


def _validate(raw: object, run: str) -> None:
    """Every row of every page is checked. What the compiled schema refuses, `jsonschema` judges and explains."""
    if _snapshot_check()(raw):
        return
    from jsonschema import Draft7Validator, ValidationError

    try:
        Draft7Validator(_snapshot_schema()).validate(raw)
    except ValidationError as error:
        location = ".".join(map(str, error.absolute_path))
        raise ConnectionError(
            f"Invalid Engine v2 history snapshot for run {run} at {location}"
        ) from error


def read_history(
    raw: object,
    run: str,
    *,
    at: int | None = None,
    before: int | None = None,
) -> HistorySnapshot:
    _validate(raw, run)
    if not isinstance(raw, dict) or raw["run"] != run:
        raise ConnectionError(f"Engine v2 history snapshot belongs to a different run than {run}")
    cursor = raw.get("cursor")
    if type(cursor) is not int or cursor < 0 or (at is not None and at != cursor):
        raise ConnectionError(f"Invalid history snapshot cursor for run {run}")
    upper = cursor if before is None else min(cursor, before - 1)
    for collection in ("rows", "active_turns", "approvals", "transcript", "open_tools"):
        rows = raw.get(collection)
        if not isinstance(rows, list):
            raise ConnectionError(f"Invalid history snapshot {collection} for run {run}")
        previous = 0
        for row in rows:
            if collection in ("rows", "active_turns", "approvals"):
                read_event(row, run)
            if not isinstance(row, dict) or type(row.get("seq")) is not int:
                raise ConnectionError(f"Invalid history row in {collection} for run {run}")
            limit = upper if collection in ("rows", "transcript") else cursor
            if not previous < row["seq"] <= limit:
                raise ConnectionError(f"Out-of-order history row in {collection} for run {run}")
            previous = row["seq"]
    anchors = {
        row["seq"]: row["kind"]
        for row in raw["rows"]
        if row["kind"]
        in ("input.received", "message.completed", "tool.started", "reasoning.summary")
    }
    transcript = {
        block["seq"]: {
            "input": "input.received",
            "message": "message.completed",
            "tool": "tool.started",
            "reasoning": "reasoning.summary",
        }[block["kind"]]
        for block in raw["transcript"]
    }
    if anchors != transcript:
        raise ConnectionError(f"Transcript anchors disagree with the history page for run {run}")
    older = raw.get("before")
    if older is not None and (
        type(older) is not int or not raw["rows"] or older != raw["rows"][0]["seq"]
    ):
        raise ConnectionError(f"Invalid history pagination cursor for run {run}")
    return cast(HistorySnapshot, raw)


def steering_request(event):
    payload = event["payload"]
    return event["kind"] == "core.steer.requested" or (
        event["kind"] == "input.received" and payload.get("delivery") == "turn_only"
    )


def steering_receipt(event):
    payload = event["payload"]
    return event["kind"] == "core.steer.receipt" or (
        event["kind"] in {"input.steered", "input.not_delivered", "input.quarantined"}
        and payload.get("delivery") == "turn_only"
    )


class OwnerSteerStatus(StrEnum):
    PENDING = "pending"
    CLAIMED = "claimed"
    DELIVERED = "delivered"
    NOT_DELIVERED = "not_delivered"
    REJECTED = "rejected"
    WITHDRAWN = "withdrawn"
    UNKNOWN = "unknown"

    @property
    def desktop_value(self) -> str:
        """The desktop has a single non-delivery state for refusals and turns that ended."""
        return OwnerSteerStatus.NOT_DELIVERED.value if self is OwnerSteerStatus.REJECTED else self.value


_OWNER_STEER_EVENTS = {
    "input.received": OwnerSteerStatus.PENDING,
    "input.queued": OwnerSteerStatus.PENDING,
    "input.steer_claimed": OwnerSteerStatus.CLAIMED,
    "input.steer_step_included": OwnerSteerStatus.CLAIMED,
    "input.steered": OwnerSteerStatus.DELIVERED,
    "input.not_delivered": OwnerSteerStatus.NOT_DELIVERED,
    "input.withdrawn": OwnerSteerStatus.WITHDRAWN,
    "input.quarantined": OwnerSteerStatus.UNKNOWN,
}


@dataclass(frozen=True, slots=True)
class OwnerSteerRecord:
    turn: str
    operation: str
    status: OwnerSteerStatus

    def to_dict(self) -> dict[str, str]:
        return {"turn": self.turn, "operation": self.operation, "status": self.status.desktop_value}


def owner_steer_record(event: Mapping[str, object]) -> OwnerSteerRecord | None:
    """Read one durable owner steer transition, retaining its immutable target."""
    kind, turn, payload = event.get("kind"), event.get("turn"), event.get("payload")
    if not isinstance(kind, str) or not isinstance(turn, str) or not turn:
        return None
    status = _OWNER_STEER_EVENTS.get(kind)
    if status is None or not isinstance(payload, Mapping) or payload.get("delivery") != "turn_only":
        return None
    operation = payload.get("operation")
    if not isinstance(operation, str) or not operation:
        return None
    if "turn" in payload and payload["turn"] != turn:
        return None
    if status is OwnerSteerStatus.DELIVERED and payload.get("outcome") != "delivered":
        return None
    # A refused steer may have a separate replacement input. Only the original
    # operation was rejected. An interrupted claim alone stays unconfirmed.
    if kind == "input.quarantined" and payload.get("outcome") == "rejected":
        status = OwnerSteerStatus.REJECTED
    return OwnerSteerRecord(turn, operation, status)


def owner_steer_rpc_status(outcome: object) -> OwnerSteerStatus | None:
    """An RPC acknowledgement does not substitute for the delivered journal fact."""
    if outcome in ("claimed", "step_claimed"):
        return OwnerSteerStatus.CLAIMED
    if outcome in ("pending", "step_pending", "accepted", "applied", "delivered"):
        return OwnerSteerStatus.PENDING
    return None


def owner_steer_snapshot(raw: object) -> tuple[OwnerSteerRecord, ...]:
    """Decode the optional bounded native snapshot projection for an already verified cursor."""
    if not isinstance(raw, list):
        return ()
    records = []
    for entry in raw[-LIMITS.owner_steer_snapshot_records:]:
        if not isinstance(entry, Mapping):
            continue
        turn, operation = entry.get("turn"), entry.get("operation")
        if not isinstance(turn, str) or not isinstance(operation, str) or not turn or not operation:
            continue
        status = entry.get("status")
        if not isinstance(status, str):
            continue
        try:
            state = OwnerSteerStatus(status)
        except ValueError:
            continue
        records.append(OwnerSteerRecord(turn, operation, state))
    return tuple(records)
