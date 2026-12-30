"""Discover one approved event view without evaluating package code.

events.ts exports an EventContract literal and re-exports its projector. The
projection id is the module stem. Only the embedding view runs TypeScript.
Mounted delivery still uses the enrolled, sandboxed Python projection.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from ..plugin_sdk import EventContract, EventDenied, EventLedger, EventLifetime, EventReceipt, EventScope
from ..plugin_sdk.approvals import approves
from ..plugin_sdk.contracts import Capability
from .mcp_client import VERSION, EventClient

__all__ = ("ManagedSubscription",)


def _declaration(folder: Path) -> tuple[str, EventContract]:
    """Accept only the static export. Never guess the meaning of computed TypeScript."""
    from ..plugin_runtime.active_packages import unique_keys
    from ..plugin_runtime.package_files import capture_file

    source = capture_file(folder, "events.ts").decode("utf-8").strip()
    prefix = "export const declaration = "
    if not source.startswith(prefix):
        raise EventDenied("unsupported_declaration")
    raw, end = json.JSONDecoder(object_pairs_hook=unique_keys).raw_decode(source, len(prefix))
    export = re.fullmatch(
        r' as const;\s+export \{ project \} from "\./([A-Za-z0-9_][A-Za-z0-9_-]*)\.ts";',
        source[end:],
    )
    if export is None or export[1] == "events" or not capture_file(folder, export[1] + ".ts").strip():
        raise EventDenied("unsupported_projector")
    if (
        type(raw) is not dict
        or type(raw["arguments"]) is not dict
        or type(raw["payload"]) is not dict
        or type(raw["delivery"]) is not list
        or type(raw["audiences"]) is not list
        or len(set(raw["audiences"])) != len(raw["audiences"])
    ):
        raise EventDenied("invalid_declaration")
    raw["delivery"] = tuple(raw["delivery"])
    raw["audiences"] = frozenset(raw["audiences"])
    raw["lifetime"] = EventLifetime(raw["lifetime"])
    return export[1], EventContract(**raw)


class ManagedSubscription:
    """One host-selected package, authenticated peer and ledger. No transport or implicit grant."""

    def __init__(self, ledger: EventLedger, scope: EventScope, workspace: Path, package: str):
        from ..plugin_runtime.active_packages import ActivePackages, read_activation, stage_package
        from .mounted import MountedRoute

        ledger.discover(scope, "local")
        try:
            activation = read_activation(workspace)
            active = None if activation is None else ActivePackages.decode(workspace, activation)
            if active is None or package not in active.admission.specs:
                raise EventDenied("package_off")
            record = active.records[package]
            if not approves(record, Capability.EVENT_SUBSCRIBE):
                raise EventDenied("missing_subscription_approval")
            with TemporaryDirectory(prefix="event-declaration-") as directory:
                folder = Path(directory) / "package"
                stage_package(workspace, record, folder, active.versions)
                handler, declared = _declaration(folder)
        except EventDenied:
            raise
        except (KeyError, OSError, TypeError, ValueError, RecursionError):
            raise EventDenied("invalid_declaration") from None
        contract = ledger.catalog.resolve(declared.name, declared.version)
        if contract.fingerprint != declared.fingerprint:
            raise EventDenied("incompatible_declaration")
        self.route = MountedRoute(workspace, scope, package, handler, contract.name, contract.version)
        if self.route._resolve()[2] != activation:
            raise EventDenied("activation_changed")
        self._activation = activation
        self._client = EventClient(ledger, scope)
        self._contract = contract
        self._version = record.version
        self._revision = record.content_digest
        self._mode: str | None = None

    def _check(self) -> None:
        from ..plugin_runtime.active_packages import read_activation

        if read_activation(self.route.workspace) != self._activation:
            raise EventDenied("activation_changed")
        self._client.ledger.discover(self.route.scope, "local")

    def discover(self) -> dict:
        self._check()
        self._mode = None
        return self._client.discover()

    def listen(self) -> dict:
        """Ask the discovered peer for list changes. Send any refreshed list request from accept()."""
        self._check()
        return self._client.listen()

    def accept(self, frame: dict) -> list[dict]:
        """Return follow-up requests, including a mutually supported poll fallback."""
        self._check()
        requests = self._client.accept(frame)
        for request in requests:
            if request["method"] == "events/list":
                self._mode = None
            elif request["method"] == "events/poll":
                self._mode = "poll"
        return requests

    def subscribe(self, *, preferred: str | None = None, replay: bool = False) -> dict:
        self._check()
        mode = self._client._mode(self._contract, preferred)
        self.route.subscribe(self._client.ledger)
        self._check()
        try:
            request = self._client.subscribe(
                self.route.name, self.route.version, {"resource": self.route.scope.resource},
                preferred=mode, replay=replay,
            )
        except EventDenied as denied:
            # A fresh catalog can be ready while the saved cursor still requires a snapshot.
            if str(denied) == "resync_required":
                self._client.status = "resync_required"
            raise
        if self._client.status == "resync_required":
            self._client.status = "ready"
        self._mode = mode
        return request

    def cancel(self, identifier: int) -> dict:
        return self._client.cancel(identifier)

    @property
    def receipts(self) -> tuple[EventReceipt, ...]:
        """For the trusted host only. Other consumers on this channel are independent."""
        self._check()
        return tuple(item for item in self._client.receipts if item.target == self.route.target)

    def trace(self) -> dict:
        """Safe protocol summary. No instance identifiers, arguments, payloads or cursor."""
        return {
            "protocol": VERSION,
            "package_version": self._version,
            "package_digest": self._revision,
            "contract": self._contract.fingerprint,
            "mode": self._mode,
            "status": self._client.status,
            "operations": len(self.receipts),
        }
