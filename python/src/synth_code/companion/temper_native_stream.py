"""Owner-bound delivery of durable native source facts to Temper streams."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from ..temper import StreamItem, sha256_digest
from ..temper.errors import canonical_json_bytes
from .bridge_stream import BridgeProtocolError

__all__ = ["NativeStreamError", "binding", "page", "validate_binding"]

PAGE_LIMIT = 8
MAX_NATIVE_PAYLOAD_BYTES = 32_768
SCHEMA = "synth.temper-native-stream.v1"


class NativeStreamError(BridgeProtocolError):
    """A native source cannot be bound or delivered under the granted scope."""


def _require(valid: bool, code: str, message: str) -> None:
    if not valid:
        raise NativeStreamError(code, message)


def validate_binding(data: Mapping[str, Any]) -> None:
    _require(
        isinstance(data, dict)
        and data.get("schema") == SCHEMA
        and all(isinstance(data.get(key), str) and data[key] for key in (
            "run", "source", "view", "panel", "dialect", "registration_sha256",
        ))
        and type(data.get("dialect_version")) is int and data["dialect_version"] > 0
        and type(data.get("after")) is int and data["after"] >= 0
        and isinstance(data.get("receipts"), list) and len(data["receipts"]) <= PAGE_LIMIT,
        "invalid_native_stream_binding", "Invalid stored native Temper stream binding.",
    )


def _scope(client, source, view, panel):
    run = client.run
    _require(
        client.viewer is None and isinstance(run, str) and bool(run),
        "desktop_owner_required", "Native Temper stream binding requires the attempt owner.",
    )
    layout = client.send("ui_manage", action="observe", args={})
    mounts = [entry for entry in layout["layout"]["mounts"] if entry.get("id") == panel]
    _require(
        len(mounts) == 1 and mounts[0].get("source_id") == source
        and mounts[0].get("view_id") == view,
        "temper_native_panel_unbound", "Temper target panel is not mounted to the native source and view.",
    )
    snapshot = client.send("source.snapshot", source=source, view_id=view)
    registration = snapshot["registration"]
    _require(
        registration.get("source") == source and registration.get("transport") == "push"
        and view in registration.get("views", ()) and bool(registration.get("facts")),
        "temper_native_source_invalid", "Temper requires a declared native push source and view.",
    )
    return run, registration


def binding(client, *, source: str, view: str, panel: str) -> dict:
    """Read the owner-mounted native identity. Begin at its first retained event."""
    run, registration = _scope(client, source, view, panel)
    data = {
        "schema": SCHEMA, "run": run, "source": source, "view": view, "panel": panel,
        "dialect": registration["dialect"], "dialect_version": registration["dialect_version"],
        "registration_sha256": sha256_digest(registration), "after": 0, "receipts": [],
    }
    validate_binding(data)
    return data


def page(client, scope: dict) -> tuple[int, list[StreamItem]]:
    """Read one authentic, ordered source page. Only committed source facts are delivered."""
    validate_binding(scope)
    run, registration = _scope(client, scope["source"], scope["view"], scope["panel"])
    _require(
        run == scope["run"] and sha256_digest(registration) == scope["registration_sha256"],
        "temper_native_source_changed", "Native source registration differs from the bound identity.",
    )
    requested = scope["after"]
    response = client.send(
        "source.events", source=scope["source"], view_id=scope["view"],
        after=requested, limit=PAGE_LIMIT,
    )
    events = response["events"]
    head, through = response["head"], response["cursor"]
    _require(
        response.get("version") == 1 and response.get("run") == run
        and type(response.get("after")) is int and response["after"] == requested
        and type(head) is int and type(through) is int and requested <= through <= head
        and isinstance(events, list) and len(events) <= PAGE_LIMIT,
        "temper_native_source_page_invalid", "Native source page does not match the bound cursor.",
    )
    last = requested
    items = []
    for event in events:
        seq = event["seq"]
        envelope = event["payload"]
        _require(
            type(seq) is int and last < seq <= through and event.get("run") == run
            and event.get("event_id") == f"{run}/{seq}"
            and envelope.get("source") == scope["source"]
            and envelope.get("dialect") == scope["dialect"]
            and envelope.get("dialect_version") == scope["dialect_version"],
            "temper_native_source_event_invalid", "Native source event differs from the bound scope.",
        )
        last = seq
        if event.get("kind") == "source.registered":
            continue
        kind, payload = envelope.get("kind"), envelope.get("payload")
        _require(
            event.get("kind") == "source.fact" and kind in registration["facts"]
            and isinstance(payload, dict)
            and len(canonical_json_bytes(payload)) <= MAX_NATIVE_PAYLOAD_BYTES
            and isinstance(envelope.get("id"), str) and bool(envelope["id"]),
            "temper_native_source_fact_invalid", "Native source fact has an invalid envelope.",
        )
        committed = datetime.fromisoformat(event["committed_at"])
        _require(
            committed.utcoffset() is not None,
            "temper_native_source_time_invalid", "Native source fact has no committed UTC offset.",
        )
        items.append(StreamItem(
            cursor=seq,
            event_kind=kind,
            payload={"native_event_id": event["event_id"], "fact_id": envelope["id"], "body": payload},
            timestamp_ms=int(committed.timestamp() * 1000),
        ))
    _require(
        through == last and (through > requested or through == head),
        "temper_native_source_page_gap", "Native source page leaves its cursor unaccounted for.",
    )
    return through, items
