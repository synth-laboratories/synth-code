"""One session's automations: read from the runtime's journal, controlled there.

Nothing is stored here but the last read and the one control whose reply was lost. That
control keeps its operation key, and the next press replays it before anything else, so the
runtime's saved receipt decides what happened.
"""

from __future__ import annotations

import secrets
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import tzinfo
from types import MappingProxyType
from typing import Final, Protocol

from .automation_model import (
    AutomationAction,
    AutomationReceipt,
    AutomationRefusal,
    Snapshot,
)
from .automation_view import NO_NAMES, AutomationsView, view_automations
from .automation_wire import (
    AutomationError,
    AutomationWireError,
    decode_receipt,
    decode_snapshot,
)
from .client import Rejected
from .runtime_refusal import RuntimeUnreachable

__all__ = [
    "READ_ERRORS",
    "AutomationChange",
    "LinkRequest",
    "MonitorPin",
    "RuntimeClient",
    "TemperSessionController",
]

# What reading the list can raise; a control adds `AutomationError`.
READ_ERRORS: Final = (Rejected, AutomationWireError, OSError, EOFError)
_LINK: Final = "link"


class RuntimeClient(Protocol):
    @property
    def run(self) -> str: ...

    @property
    def viewer(self) -> str | None: ...

    def send(self, op: str, **fields: object) -> object: ...


@dataclass(frozen=True, slots=True)
class MonitorPin:
    """The exact check a linked panel is held to."""

    monitor_id: str
    owner_role: str
    spec_revision: int
    spec_sha256: str

    def to_wire(self) -> dict[str, object]:
        return {
            "monitor_id": self.monitor_id, "owner_role": self.owner_role, "spec_revision": self.spec_revision,
            "spec_sha256": self.spec_sha256,
        }


@dataclass(frozen=True, slots=True)
class LinkRequest:
    """A live panel to follow as one automation."""

    automation_id: str
    label: str
    source_id: str
    view_id: str
    panel_id: str
    monitor: MonitorPin | None


@dataclass(frozen=True, slots=True)
class AutomationChange:
    """The drawer changed: every attached client gets the whole of it."""

    reason: str
    view: AutomationsView

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": "automations.changed", "reason": self.reason, "automations_projection": self.view.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class _Request:
    op: str
    automation_id: str
    action: str
    fields: Mapping[str, object]
    operation: str

    def asks(self, other: _Request) -> bool:
        return (self.op, self.automation_id, self.action, self.fields) == (
            other.op, other.automation_id, other.action, other.fields)


class TemperSessionController:
    """Reads and controls the automations of the run its owner client is attached to."""

    def __init__(self, client: RuntimeClient, *, zone: tzinfo | None = None) -> None:
        if client.viewer is not None:
            raise AutomationError("automation_owner_required", "Automations belong to the session's owner.")
        self._client = client
        self._zone = zone
        self._state = threading.Lock()
        self._controls = threading.Lock()
        self._publishing = threading.Lock()
        self._snapshot: Snapshot | None = None
        self._shown: tuple[object, ...] | None = None
        self._panel_names: Mapping[str, str] = NO_NAMES
        self._undecided: _Request | None = None
        self._subscribers: dict[str, Callable[[AutomationChange], object]] = {}

    @property
    def latest(self) -> Snapshot | None:
        """The last list read, without reading again."""
        with self._state:
            return self._snapshot

    def name_panels(self, names: Mapping[str, str]) -> bool:
        """Name panels as this client shows them; true when a name changed."""
        with self._state:
            if self._panel_names == names:
                return False
            self._panel_names = MappingProxyType(dict(names))
            return True

    def register_client(self, client_id: str, callback: Callable[[AutomationChange], object]) -> None:
        with self._state:
            self._subscribers[client_id] = callback

    def unregister_client(self, client_id: str) -> None:
        with self._state:
            self._subscribers.pop(client_id, None)

    def projection(self, *, emit_if_changed: bool = False) -> AutomationsView:
        """Every automation as the journal has it now."""
        read = decode_snapshot(self._client.send("automation.list"), self._client.run)
        # Held until every client has the change, so an older one never arrives after a newer one.
        with self._publishing:
            with self._state:
                # Two reads can finish out of order; the later one stays.
                if self._snapshot is None or read.observed_at_ms >= self._snapshot.observed_at_ms:
                    self._snapshot = read
                view = view_automations(self._snapshot, self._zone, self._panel_names)
                changed = emit_if_changed and view.details != self._shown
                if changed:
                    self._shown = view.details
                subscribers = tuple(self._subscribers.values()) if changed else ()
            for publish in subscribers:
                publish(AutomationChange("journal", view))
        return view

    def snapshot_event(self) -> AutomationChange:
        """The first frame of a client that just attached."""
        view = self.projection()
        with self._state:
            self._shown = view.details
        return AutomationChange("attached", view)

    def perform_action(self, automation_id: str, action: AutomationAction) -> AutomationReceipt:
        """Send one control for the revision the owner saw, and return the receipt it saved."""
        with self._controls:
            asked = self._control(automation_id, action)
            settled = self._settle()
            if settled is not None and (settled.automation_id, settled.action) == (automation_id, action.value):
                return settled
            return self._deliver(asked)

    def link(self, request: LinkRequest) -> AutomationReceipt:
        """Follow one live panel as an automation."""
        asked = _Request("automation.link", request.automation_id, _LINK, {
            "label": request.label, "source_id": request.source_id, "view_id": request.view_id,
            "panel_id": request.panel_id, "monitor": None if request.monitor is None else request.monitor.to_wire(),
        }, secrets.token_hex(16))
        with self._controls:
            repeated = self._undecided is not None and self._undecided.asks(asked)
            settled = self._settle()
            return settled if repeated and settled is not None else self._deliver(asked)

    def _control(self, automation_id: str, action: AutomationAction) -> _Request:
        with self._state:
            seen = self._snapshot
        if seen is None:
            seen = decode_snapshot(self._client.send("automation.list"), self._client.run)
        row = seen.find(automation_id)
        if row is None:
            raise AutomationError(AutomationRefusal.NOT_FOUND.value, "This automation is not in the list.")
        return _Request(
            "automation.control", automation_id, action.value,
            {"revision": row.revision, "action": action.value}, secrets.token_hex(16))

    def _settle(self) -> AutomationReceipt | None:
        """Replay the control whose reply was lost. The runtime answers it with its saved receipt."""
        undecided = self._undecided
        if undecided is None:
            return None
        try:
            return self._deliver(undecided)
        except Rejected as error:
            if self._undecided is None:
                return None
            raise AutomationError("automation_control_pending", str(error)) from error
        except (AutomationWireError, OSError, EOFError) as error:
            raise AutomationError("automation_control_pending", str(error)) from error

    def _deliver(self, request: _Request) -> AutomationReceipt:
        replay = self._undecided is request
        self._undecided = request
        try:
            raw = self._client.send(
                request.op, automation_id=request.automation_id, operation=request.operation, **request.fields)
        except Rejected as error:
            # A refusal of its own decides a control. Any other (a full command queue) says only
            # that this send was not taken, which leaves an earlier lost send in doubt.
            if not replay or _refusal(error) is not None:
                self._undecided = None
            raise
        except RuntimeUnreachable:
            if not replay:
                self._undecided = None  # never reached the runtime
            raise
        receipt = decode_receipt(
            raw, run=self._client.run, automation_id=request.automation_id, action=request.action,
            operation=request.operation)
        self._undecided = None
        return receipt


def _refusal(error: Rejected) -> AutomationRefusal | None:
    code = error.refusal.get("code") if isinstance(error.refusal, Mapping) else None
    return AutomationRefusal(code) if code in AutomationRefusal.__members__.values() else None
