"""Durable intent and receipt validation for linked native monitor controls."""

from __future__ import annotations

import re
from uuid import uuid4

from .bridge_stream import BridgeProtocolError

_PHASE = {"bind": "active", "pause": "paused", "resume": "active", "remove": "removed"}
_PREVIOUS = {"pause": "active", "resume": "paused"}
_PIN_KEYS = {"monitor_id", "owner_role", "spec_revision", "spec_sha256"}
_PANEL_RELEASE = ("released", "not_owned", "skipped_identity_changed")


def _require(valid: bool, message: str) -> None:
    if not valid:
        raise BridgeProtocolError("temper_monitor_link_invalid", message)


def owner_run(client) -> str:
    run = getattr(client, "run", None)
    _require(client is not None and client.viewer is None and isinstance(run, str) and bool(run),
             "Linked monitor controls require the native run owner.")
    return run


def pin_is_valid(pin) -> bool:
    return (
        isinstance(pin, dict) and pin.keys() == _PIN_KEYS
        and all(isinstance(pin[key], str) and pin[key] for key in ("monitor_id", "owner_role"))
        and type(pin["spec_revision"]) is int and pin["spec_revision"] > 0
        and isinstance(pin["spec_sha256"], str)
        and re.fullmatch(r"[0-9a-f]{64}", pin["spec_sha256"]) is not None
    )


def identity(client, subscription_id: str, pin: dict) -> dict:
    _require(pin_is_valid(pin), "Expected an exact native monitor identity.")
    run = owner_run(client)
    observed = client.send("monitor.control_identity", monitor_id=pin["monitor_id"])
    _require(observed == {"run": run, **pin}, "Native monitor identity differs from the deployment pin.")
    return {"subscription_id": subscription_id, **pin}


def make_intent(action: str) -> dict:
    return {"action": action, "operation": uuid4().hex}


def _valid_receipt(receipt, run, binding, intent) -> bool:
    return (
        isinstance(receipt, dict)
        and receipt.get("run") == run
        and receipt.get("binding") == binding
        and receipt.get("action") == intent["action"]
        and receipt.get("operation") == intent["operation"]
        and receipt.get("phase") == _PHASE[intent["action"]]
        and type(receipt.get("seq")) is int and receipt["seq"] > 0
        and (
            "panel_release" not in receipt
            or (intent["action"] == "remove" and receipt["panel_release"] in _PANEL_RELEASE)
        )
    )


def _valid_intent(intent) -> bool:
    return (
        isinstance(intent, dict) and intent.keys() == {"action", "operation"}
        and isinstance(intent["action"], str) and intent["action"] in _PHASE
        and isinstance(intent["operation"], str)
        and re.fullmatch(r"[0-9a-f]{32}", intent["operation"]) is not None
    )


def validate(link, subscription_id, run, local_phase) -> None:
    _require(
        isinstance(link, dict) and link.keys() == {"binding", "receipt", "pending"}
        and isinstance(link["binding"], dict)
        and link["binding"].get("subscription_id") == subscription_id
        and pin_is_valid({key: value for key, value in link["binding"].items() if key != "subscription_id"}),
        "Stored linked monitor binding is invalid.",
    )
    pending, receipt = link["pending"], link["receipt"]
    _require(pending is None or _valid_intent(pending), "Stored monitor control intent is invalid.")
    if receipt is None:
        _require(
            pending is not None and pending["action"] == "bind" and local_phase == "active",
            "Linked monitor deployment is missing its durable bind intent.",
        )
        return
    stored = {key: receipt.get(key) for key in ("action", "operation")} if isinstance(receipt, dict) else None
    _require(
        _valid_intent(stored) and _valid_receipt(receipt, run, link["binding"], stored)
        and receipt["phase"] == local_phase and local_phase in {"active", "paused"}
        and (pending is None or pending["operation"] != receipt["operation"])
        and (pending is None or pending["action"] == "remove" or _PREVIOUS.get(pending["action"]) == local_phase),
        "Stored linked monitor control receipt or lifecycle is invalid.",
    )


def control(client, binding, intent, prior_seq=0, *, panel=None) -> dict:
    run = owner_run(client)
    _require((intent["action"] == "bind") == (panel is not None), "Linked bind requires its exact native panel.")
    if panel is None:
        result = client.send("monitor.control", binding=binding, **intent)
    else:
        result = client.send("monitor.control", binding=binding, panel=panel, **intent)
    _require(
        _valid_receipt(result, run, binding, intent) and result["seq"] > prior_seq,
        "Native monitor did not return a matching committed control receipt.",
    )
    return _receipt_fields(result)


def _receipt_fields(result):
    keys = ("run", "binding", "action", "operation", "phase", "seq", "panel_release")
    return {key: result[key] for key in keys if key in result}


def removed_status(client, subscription_id: str) -> dict | None:
    run = owner_run(client)
    status = client.send("monitor.control_status", subscription_id=subscription_id)
    if not isinstance(status, dict) or status.get("phase") != "removed":
        return None
    bound = status.get("binding")
    intent = {"action": "remove", "operation": status.get("operation")}
    _require(
        status.get("run") == run and isinstance(bound, dict)
        and bound.get("subscription_id") == subscription_id
        and pin_is_valid({key: value for key, value in bound.items() if key != "subscription_id"})
        and _valid_intent(intent) and _valid_receipt(status, run, bound, intent),
        "Native removal status does not match the requested subscription.",
    )
    return _receipt_fields(status)
