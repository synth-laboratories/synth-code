"""The Mac app's automation requests, answered from the session's journal."""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Mapping
from typing import Final, Protocol

from ..automation_model import AutomationAction
from ..automation_session import (
    READ_ERRORS,
    LinkRequest,
    MonitorPin,
    RuntimeClient,
    TemperSessionController,
)
from ..automation_wire import AutomationError
from ..automation_words import control_error_code, control_refusal
from ..client import Rejected
from ..core_accounts import require_account
from .bridge_stream import BridgeProtocolError

__all__ = [
    "AUTOMATION_RPC_ACTIONS",
    "STREAM_RPC_ACTIONS",
    "automation_thread_payload",
    "controller_for_local",
    "dispatch_automation_rpc",
    "dispatch_stream_rpc",
]

_GIVES_WORK: Final = frozenset({AutomationAction.RESUME, AutomationAction.RUN_NOW})
AUTOMATION_RPC_ACTIONS: Final = frozenset({"desktop-automation", "automation-action"})
STREAM_RPC_ACTIONS: Final = frozenset({"temper-stream-deploy", "temper-stream-receipt"})
_LINK_KEYS: Final = frozenset({"subscription_id", "label", "source_id", "view_id", "panel_id"})
_PIN_KEYS: Final = frozenset({"monitor_id", "owner_role", "spec_revision", "spec_sha256"})
_DIGEST: Final = re.compile(r"[0-9a-f]{64}")
_LOG: Final = logging.getLogger(__name__)
_CREATE: Final = threading.Lock()


class LocalSession(Protocol):
    """The companion's session: its client, and the controller it keeps for the session's life."""

    client: RuntimeClient
    temper_controller: TemperSessionController | None


def controller_for_local(local: LocalSession) -> TemperSessionController:
    with _CREATE:
        if local.temper_controller is None:
            local.temper_controller = TemperSessionController(local.client)
        return local.temper_controller


def automation_thread_payload(local: LocalSession) -> dict[str, object]:
    """The drawer inside a `desktop-thread` frame. An unread list leaves the app's last rows alone."""
    if local.client.viewer is not None:
        return {}
    try:
        view = controller_for_local(local).projection(emit_if_changed=True)
    except READ_ERRORS as error:
        _LOG.warning("automations not read: code=%s error=%s: %s",
                     control_error_code(error), type(error).__name__, error)
        return {}
    return {"automations_projection": view.to_dict()}


def _text(arguments: Mapping[str, object], key: str, code: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value:
        raise BridgeProtocolError(code, f"{key} must be text.")
    return value


def dispatch_automation_rpc(local: LocalSession, arguments: Mapping[str, object]) -> dict[str, object]:
    """Send one control. A refused or undecided one returns its words with the current rows."""
    invalid = "invalid_automation_arguments"
    if local.client.viewer is not None:
        raise BridgeProtocolError("desktop_owner_required", "Automation controls require an owner session.")
    if not {"automation_id", "action"} <= arguments.keys() <= {"automation_id", "action", "epoch"}:
        raise BridgeProtocolError(invalid, "Expected automation_id and action.")
    automation_id = _text(arguments, "automation_id", invalid)
    try:
        action = AutomationAction(_text(arguments, "action", invalid))
    except ValueError:
        raise BridgeProtocolError(invalid, "Unknown automation action.") from None
    if action in _GIVES_WORK:
        require_account()
    controller = controller_for_local(local)
    result: dict[str, object] = {"ok": True, "automation_id": automation_id, "action": action.value}
    try:
        controller.perform_action(automation_id, action)
    except (AutomationError, *READ_ERRORS) as error:
        refusal = control_refusal(action, error)
        _LOG.warning("owner control not applied: action=%s automation=%s code=%s error=%s: %s",
                     action.value, automation_id, refusal.code, type(error).__name__, error)
        result |= {"ok": False, "refusal": {"code": refusal.code, "text": refusal.text}}
    try:
        view = controller.projection(emit_if_changed=True)
    except READ_ERRORS as error:
        _LOG.warning("automations not read: code=%s error=%s: %s",
                     control_error_code(error), type(error).__name__, error)
        if result["ok"]:
            unread = control_refusal(action, AutomationError("automation_list_unread", str(error)))
            result |= {"ok": False, "refusal": {"code": unread.code, "text": unread.text}}
        return result
    return {**result, "automations_projection": view.to_dict()}


def _pin(raw: object) -> MonitorPin:
    invalid = "invalid_stream_request"
    if not isinstance(raw, dict) or raw.keys() != _PIN_KEYS:
        raise BridgeProtocolError(invalid, "Expected an exact check identity.")
    revision, digest = raw["spec_revision"], _text(raw, "spec_sha256", invalid)
    if type(revision) is not int or revision < 1 or not _DIGEST.fullmatch(digest):
        raise BridgeProtocolError(invalid, "Expected an exact check identity.")
    return MonitorPin(_text(raw, "monitor_id", invalid), _text(raw, "owner_role", invalid), revision, digest)


def dispatch_stream_rpc(local: LocalSession, action: str, arguments: Mapping[str, object]) -> dict[str, object]:
    """Link a mounted live panel as an automation, or read a linked one back."""
    try:
        return _stream_rpc(local, action, arguments)
    except AutomationError as error:
        raise BridgeProtocolError(error.code, error.detail) from error
    except Rejected as error:
        raise BridgeProtocolError(control_error_code(error), str(error)) from error


def _stream_rpc(local: LocalSession, action: str, arguments: Mapping[str, object]) -> dict[str, object]:
    invalid = "invalid_stream_request"
    controller = controller_for_local(local)
    if action == "temper-stream-receipt":
        if arguments.keys() != {"subscription_id"}:
            raise BridgeProtocolError(invalid, "Expected subscription_id.")
        automation_id = _text(arguments, "subscription_id", invalid)
        detail = controller.projection().detail(automation_id)
        if detail is None:
            raise BridgeProtocolError("automation_not_found", "This automation is not in the list.")
        return {"run": local.client.run, "automation_id": automation_id, "automation": detail.to_dict()}
    if action != "temper-stream-deploy" or not _LINK_KEYS <= arguments.keys() <= _LINK_KEYS | {"monitor"}:
        raise BridgeProtocolError(invalid, "Expected a stream, its panel and its label.")
    receipt = controller.link(LinkRequest(
        automation_id=_text(arguments, "subscription_id", invalid), label=_text(arguments, "label", invalid),
        source_id=_text(arguments, "source_id", invalid), view_id=_text(arguments, "view_id", invalid),
        panel_id=_text(arguments, "panel_id", invalid),
        monitor=_pin(arguments["monitor"]) if "monitor" in arguments else None))
    return {
        "run": receipt.run, "automation_id": receipt.automation_id, "revision": receipt.revision,
        "action": receipt.action, "operation": receipt.operation, "state": receipt.state, "seq": receipt.seq,
    }
