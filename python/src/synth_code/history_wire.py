"""Validate authority and sequence boundaries of the generated history contract."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from functools import cache
from importlib.resources import files
from typing import cast

from jsonschema import Draft7Validator, ValidationError

from .blobs import read_blob
from .history_generated import SCHEMA_SHA256, DurableEvent, HistorySnapshot, InputPart

__all__ = [
    "StepReceiptInvalid",
    "input_text",
    "message_text",
    "read_event",
    "read_history",
    "read_scoped_event",
    "turn_steps",
]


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
def _snapshot_schema() -> Draft7Validator:
    data = files("synth_code").joinpath("schema/history-v2.json").read_bytes()
    if hashlib.sha256(data).hexdigest() != SCHEMA_SHA256:
        raise ConnectionError("Engine v2 history schema and models disagree")
    return Draft7Validator(json.loads(data))


def read_history(
    raw: object,
    run: str,
    *,
    at: int | None = None,
    before: int | None = None,
) -> HistorySnapshot:
    try:
        _snapshot_schema().validate(raw)
    except ValidationError as error:
        location = ".".join(map(str, error.absolute_path))
        raise ConnectionError(
            f"Invalid Engine v2 history snapshot for run {run} at {location}"
        ) from error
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
