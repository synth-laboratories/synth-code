"""Explicit local delivery from a scoped ledger to one approved package per worker."""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from synth_code_plugins._sdk.backend_process import BackendRefused, invoke_backend

from ..limits import LIMITS
from ..plugin_runtime.active_packages import Activation, ActivePackages, read_activation, stage_package
from ..plugin_sdk import EventAction, EventConsumer, EventDenied, EventLedger, EventReceipt, EventScope
from ..plugin_sdk.approvals import approves
from ..plugin_sdk.contracts import Capability
from ..plugin_sdk.event_catalog import (
    SUPPORTED_HOST_ACTIONS,
    EventLifetime,
    digest,
    require_supported_host_action,
)

if TYPE_CHECKING:
    from ..client import Client

__all__ = (
    "NEXT_TURN_MAX_BYTES",
    "NEXT_TURN_MAX_ITEMS",
    "SUPPORTED_MOUNT_ACTIONS",
    "MountedDeliveryInDoubt",
    "MountedRoute",
    "NextTurnContext",
    "NextTurnItem",
    "assemble_next_turn_context",
)


class MountedDeliveryInDoubt(EventDenied):
    """Worker outcome is uncertain after claim; preserves operation and attempt for reconciliation."""

    def __init__(self, reason: str, *, operation: str, attempt: int) -> None:
        super().__init__(reason)
        self.reason = reason
        self.operation = operation
        self.attempt = attempt


class _MountedInvokeFailure(EventDenied):
    """Internal classification carrying structured BackendRefused metadata from `_invoke`."""

    def __init__(self, reason: str, *, backend_code: str, backend_stage: str, backend_cause: str) -> None:
        super().__init__(reason)
        self.backend_code = backend_code
        self.backend_stage = backend_stage
        self.backend_cause = backend_cause

SUPPORTED_MOUNT_ACTIONS: frozenset[EventAction] = SUPPORTED_HOST_ACTIONS
NEXT_TURN_MAX_ITEMS = 8
NEXT_TURN_MAX_BYTES = 4096
_NEXT_TURN_ITEMS_CEILING = 64
_NEXT_TURN_BYTES_CEILING = 32768
_INACTIVE_MOUNT_REASONS = frozenset(
    {
        "package_off",
        "missing_subscription_approval",
        "activation_changed",
    }
)
_INACTIVE_SCOPE_REASONS = frozenset(
    {
        "revoked_or_stale",
        "provider_expired",
        "paused_or_changed_selection",
        "missing_action_permission",
        "missing_permission",
    }
)


def _format_next_turn_block(name: str, version: int, revision: int, event_id: str, context: str) -> str:
    return f"[event:{name}@{version} rev={revision} id={event_id}] {context}"


@dataclass(frozen=True, slots=True)
class NextTurnItem:
    """One settled NEXT_TURN claim ready for next-turn prompt assembly."""

    operation: str
    event_id: str
    name: str
    version: int
    target: str
    revision: int
    context: str
    receipt: EventReceipt

    @property
    def prompt_block(self) -> str:
        return _format_next_turn_block(self.name, self.version, self.revision, self.event_id, self.context)


@dataclass(frozen=True, slots=True)
class NextTurnContext:
    """Bounded, revocable batch of live NEXT_TURN claims assembled for the next turn."""

    items: tuple[NextTurnItem, ...]
    receipts: tuple[EventReceipt, ...]
    total_bytes: int
    truncated: bool = False
    excluded: int = 0

    @property
    def prompt_blocks(self) -> tuple[str, ...]:
        return tuple(item.prompt_block for item in self.items)

    def render(self) -> str:
        return "\n".join(self.prompt_blocks)


def _private_file(path: Path) -> tuple[int, int]:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_nlink != 1):
        raise EventDenied("private_storage_required")
    return info.st_dev, info.st_ino


@dataclass(frozen=True, slots=True)
class ProjectionReader:
    """The mounting thread identifies storage. A worker can only open its own read-only connection."""

    path: Path
    identity: tuple[int, int]
    ledger: EventLedger

    @classmethod
    def capture(cls, ledger: EventLedger) -> ProjectionReader:
        path = Path(ledger.db.execute("PRAGMA database_list").fetchone()[2])
        return cls(path, _private_file(path), ledger)

    def current(self, route: MountedRoute, revision: str) -> dict | None:
        if _private_file(self.path) != self.identity:
            raise EventDenied("ledger_changed")
        with closing(EventLedger.read_only(self.path, self.ledger.catalog, clock=self.ledger._clock)) as reader:
            if _private_file(self.path) != self.identity:
                raise EventDenied("ledger_changed")
            value = route.current(reader, revision)
            if _private_file(self.path) != self.identity:
                raise EventDenied("ledger_changed")
            return route.confirm_projection(reader, revision, value)



@dataclass(frozen=True, slots=True)
class MountedRoute:
    """Host configuration only. A role opts into a trigger, otherwise delivery is a projection.

    The trigger runs locally with no model, network, state writes or tools. Its receipt
    acknowledges a local handler only. Never treat it as authorization for another effect.
    """

    workspace: Path
    scope: EventScope
    package: str
    handler: str
    name: str
    version: int
    role: str | None = None
    delivery_action: EventAction | None = None

    def __post_init__(self) -> None:
        if self.delivery_action is not None:
            action = require_supported_host_action(self.delivery_action)
            if action == EventAction.WAKE and self.role is None:
                raise EventDenied("trigger_not_scoped")
            if action == EventAction.PROJECT and self.role is not None:
                raise EventDenied("projection_required")

    def _check_manifest_route(self, manifest) -> None:
        if self.role is None:
            if not any(p.id == self.handler and self.name in p.source_events for p in manifest.projections):
                raise EventDenied("projection_not_declared")
        else:
            # LocalPluginHost broadcasts by name. Refuse an ambiguous mount before loading any code.
            matches = [t for t in manifest.triggers if t.event_type == self.name]
            if len(matches) != 1 or matches[0].id != self.handler or tuple(matches[0].target_roles) != (self.role,):
                raise EventDenied("trigger_not_scoped")

    def _resolve(self):
        require_supported_host_action(self.action)
        activation = read_activation(self.workspace)
        active = None if activation is None else ActivePackages.decode(self.workspace, activation)
        if active is None or self.package not in active.admission.specs:
            raise EventDenied("package_off")
        record = active.records[self.package]
        if not approves(record, Capability.EVENT_SUBSCRIBE):
            raise EventDenied("missing_subscription_approval")
        self._check_manifest_route(active.manifests[self.package])
        return record, active.versions, activation

    @property
    def target(self) -> str:
        return self.role if self.role is not None else f"{self.package}/{self.handler}"

    @property
    def action(self) -> EventAction:
        if self.delivery_action is not None:
            return self.delivery_action
        return EventAction.WAKE if self.role is not None else EventAction.PROJECT

    def _rule(self, revision: str) -> str:
        parts: list[object] = [
            "mount-v1",
            str(self.workspace.resolve()),
            self.package,
            revision,
            self.handler,
            self.name,
            self.version,
            self.role,
        ]
        if self.action == EventAction.NEXT_TURN:
            parts.append(self.action.value)
        return digest(parts)

    def subscribe(self, ledger: EventLedger, *, session: Client | None = None) -> None:
        """Pass the owner session to select this Core route for its future provider steps."""
        require_supported_host_action(self.action)
        if session is not None and (
            session.viewer is not None or session.run != self.scope.session
            or self.role != "core" or self.action != EventAction.NEXT_TURN
        ):
            raise EventDenied("wrong_destination")
        # Mounted delivery claims a durable operation. Volatile streams are
        # available through the live event server only.
        if ledger.catalog.resolve(self.name, self.version).lifetime != EventLifetime.OCCURRENCE:
            raise EventDenied("occurrence_required")
        record, _, _ = self._resolve()
        consumer = EventConsumer(self.target, self.action, self._rule(record.content_digest))
        ledger.subscribe(self.scope, self.name, self.version, {"resource": self.scope.resource}, consumer)
        if session is not None:
            from .core_turn import mount

            mount(session, self, ledger)

    def bind_core_turn(self, ledger: EventLedger, *, journal: str, turn: str) -> Callable[[str], tuple[str, ...]]:
        """One trusted host binding for a new journal/run/turn. No lookup from wire or project data."""
        if self.action != EventAction.NEXT_TURN or self.role != "core":
            raise EventDenied("wrong_destination")
        if not all(part and "/" not in part for part in (journal, self.scope.session, turn)):
            raise EventDenied("invalid_identifier")
        expected = f"{journal}/{self.scope.session}/{turn}"
        activation = self._resolve()[2]
        used = False

        def collect(identity: str) -> tuple[str, ...]:
            nonlocal used
            if used or identity != expected or self.workspace.resolve() != Path.cwd().resolve():
                return ()
            used = True
            # Assembly must use the original mount even if it is replaced before the first claim.
            context = assemble_next_turn_context(ledger, self.scope, route=self, expected_activation=activation)
            return tuple(item.operation for item in context.items)

        return collect

    def assemble_next_turn(
        self,
        ledger: EventLedger,
        *,
        max_items: int = NEXT_TURN_MAX_ITEMS,
        max_bytes: int = NEXT_TURN_MAX_BYTES,
        stopped_streams: frozenset[str] = frozenset(),
        cancelled_operations: frozenset[str] = frozenset(),
        withdrawn_targets: frozenset[str] = frozenset(),
    ) -> NextTurnContext:
        """Assemble bounded, live NEXT_TURN context for this mounted route."""
        return assemble_next_turn_context(
            ledger,
            self.scope,
            route=self,
            max_items=max_items,
            max_bytes=max_bytes,
            stopped_streams=stopped_streams,
            cancelled_operations=cancelled_operations,
            withdrawn_targets=withdrawn_targets,
        )

    def deliver(self, ledger: EventLedger, operation: str) -> EventReceipt:
        """Only a queued operation can start. Lost replies stay in doubt for reconciliation."""
        action = require_supported_host_action(self.action)
        if action == EventAction.NEXT_TURN:
            raise EventDenied("next_turn_requires_assembly")
        item = ledger.receipt(self.scope, operation)
        if (item.target, item.action) != (self.target, self.action):
            raise EventDenied("wrong_destination")
        message = ledger.read(self.scope, operation)
        if (message["name"], message["version"]) != (self.name, self.version):
            raise EventDenied("wrong_contract")
        if item.status != "queued":
            return item
        record, versions, activation = self._resolve()
        def _settle_not_applied(attempt: int, reason_tag: str) -> None:
            ledger.finish(
                self.scope,
                operation,
                attempt=attempt,
                receipt=f"not_applied:{digest([operation, attempt, reason_tag])}",
                not_applied=True,
            )

        with TemporaryDirectory(prefix="event-mount-") as directory:
            folder = Path(directory) / "package"
            stage_package(self.workspace, record, folder, versions)
            if self._resolve()[2] != activation:
                raise EventDenied("activation_changed")
            claim = ledger.claim(self.scope, operation, rule=self._rule(record.content_digest))
            try:
                answer = self._invoke(folder, record.content_digest, operation, message)
            except _MountedInvokeFailure as failure:
                if failure.backend_code == "plugin_backend_timeout":
                    raise MountedDeliveryInDoubt(
                        "mounted_handler_timeout",
                        operation=operation,
                        attempt=claim.attempt,
                    ) from failure
                pre_effect = failure.backend_stage in ("encode", "launch")
                if pre_effect or self.role is None:
                    # Worker never launched, or read-only projection failed before any snapshot
                    # commit; settle not_applied=True so in_doubt concurrency slots are not stranded.
                    _settle_not_applied(
                        claim.attempt,
                        f"{failure.backend_code}:{failure.backend_stage}:{failure.backend_cause}",
                    )
                    raise EventDenied("mounted_handler_failed") from failure
                raise MountedDeliveryInDoubt(
                    "mounted_handler_failed",
                    operation=operation,
                    attempt=claim.attempt,
                ) from failure
        if self._resolve()[2] != activation:
            if self.role is None:
                _settle_not_applied(claim.attempt, "activation_changed")
            raise EventDenied("activation_changed")
        if self.role is None:
            if not isinstance(answer.get("state"), dict):
                _settle_not_applied(claim.attempt, "invalid_projection")
                raise EventDenied("invalid_projection")
            snapshot = answer["state"]
        else:
            if answer not in ({"status": "woke"}, {"status": "skipped"}):
                raise MountedDeliveryInDoubt(
                    "invalid_trigger_response",
                    operation=operation,
                    attempt=claim.attempt,
                )
            snapshot = None
        disposition = answer.get("status", "projected") if self.role is not None else "projected"
        return ledger.finish(
            self.scope,
            operation,
            attempt=claim.attempt,
            receipt=f"{disposition}:{digest([operation, answer])}",
            snapshot=snapshot,
        )

    def replay_previous(
        self,
        ledger: EventLedger,
        operation: str,
        *,
        expected_digest: str,
        allow_inactive: bool = False,
    ) -> dict:
        """Preview a pending decision at an explicitly selected, still-approved historical revision.

        Survives deletion of the active revision (and disabled active revisions when
        ``allow_inactive=True``) by resolving retained history from ``StoreLayout`` and
        ``ApprovalBook`` while still refusing revoked/unapproved revisions and verifying
        bundle digests, grants, and route declarations.

        This never claims or settles work, changes the active installation or issues a wake.
        The old handler runs in the same read-only, offline worker as a normal delivery.
        """
        from ..companion.storage import decode
        from ..plugin_runtime.package_files import capture_file
        from ..plugin_sdk.approvals import ApprovalBook
        from ..plugin_sdk.store_layout import StoreLayout

        if require_supported_host_action(self.action) == EventAction.NEXT_TURN:
            raise EventDenied("next_turn_requires_assembly")

        layout = StoreLayout(self.workspace / ".synth/plugins")

        def capture_state() -> tuple[object, bytes, bytes | None]:
            activation = read_activation(self.workspace)
            if activation is not None:
                return activation, activation.store, activation.approvals
            try:
                store_bytes = capture_file(self.workspace, ".synth/plugins/state.json")
            except FileNotFoundError:
                raise EventDenied("package_off") from None
            approvals_raw, stamp = ApprovalBook.of_person().capture(layout.root)
            return (store_bytes, approvals_raw, stamp), store_bytes, approvals_raw

        token, store_bytes, approvals_raw = capture_state()
        try:
            store_state = decode(store_bytes)
        except ValueError:
            raise EventDenied("pinned_behavior_unavailable") from None
        if store_state.get("schema") != "synth-plugin-store/v1":
            raise EventDenied("pinned_behavior_unavailable")

        active_table = store_state.get("active")
        in_active = isinstance(active_table, dict) and self.package in active_table
        if in_active and not allow_inactive:
            current, versions, activation = self._resolve()
            token = activation
            store_bytes = activation.store
            approvals_raw = activation.approvals
            require_active = True
        else:
            require_active = False
            current = None
            if not isinstance(token, tuple):
                active = ActivePackages.decode(self.workspace, token)
                versions = active.versions
                if self.package in active.admission.specs:
                    current = active.records[self.package]
            else:
                versions = {}

        active_raw = active_table.get(self.package) if isinstance(active_table, dict) else None
        if (
            (current is not None and current.content_digest == expected_digest)
            or (isinstance(active_raw, dict) and active_raw.get("content_digest") == expected_digest)
        ):
            raise EventDenied("pinned_behavior_unavailable")

        history = store_state.get("history", {})
        entries = history.get(self.package) if isinstance(history, dict) else None
        if not isinstance(entries, list) or not entries:
            raise EventDenied("pinned_behavior_unavailable")
        approvals = ApprovalBook.of_person().of(layout.root, approvals_raw)
        previous = None
        for entry in reversed(entries):
            if not isinstance(entry, dict):
                continue
            try:
                candidate = approvals.applied(layout.record(self.package, entry))
            except ValueError:
                continue
            if candidate.content_digest == expected_digest:
                previous = candidate
                break
        if previous is None:
            raise EventDenied("pinned_behavior_unavailable")
        if not approves(previous, Capability.EVENT_SUBSCRIBE):
            raise EventDenied("missing_subscription_approval")

        def checked_message() -> dict:
            auth = ledger._authority(self.scope, "subscribe", "read")
            effect = ledger._effect(self.scope, operation)
            if (effect["target"], effect["action"]) != (self.target, self.action):
                raise EventDenied("wrong_destination")
            ledger._allow(auth, self.action, self.target)
            if auth["paused"] or auth["selection"] != effect["selection"]:
                raise EventDenied("paused_or_changed_selection")
            if effect["status"] != "queued" or effect["cost"] != 0:
                raise EventDenied("not_dispatchable")
            if effect["rule"] != self._rule(expected_digest):
                raise EventDenied("pinned_behavior_unavailable")
            message = ledger.read(self.scope, operation)
            if (message["name"], message["version"]) != (self.name, self.version):
                raise EventDenied("wrong_contract")
            contract = ledger.catalog.resolve(self.name, self.version)
            arguments = {"resource": self.scope.resource}
            ledger.check_subscription(self.scope, contract, arguments)
            ledger.cursor(self.scope, contract, arguments)
            if require_active:
                if self._resolve()[2] != token:
                    raise EventDenied("activation_changed")
            elif capture_state()[0] != token:
                raise EventDenied("activation_changed")
            return message

        def verify_pair(root: Path) -> None:
            # Activation pins store and approval files, not edits inside either package tree.
            try:
                if current is not None:
                    stage_package(self.workspace, current, root / "current", versions)
                verified = stage_package(self.workspace, previous, root / "previous", versions)
            except (OSError, ValueError):
                raise EventDenied("pinned_behavior_unavailable") from None
            if verified.manifest is None:
                raise EventDenied("pinned_behavior_unavailable")
            self._check_manifest_route(verified.manifest)
            required = verified.metadata.requested_grants.capabilities
            if not required <= previous.approved_grants:
                raise EventDenied("missing_subscription_approval")
            if current is not None and not required <= current.approved_grants:
                raise EventDenied("missing_subscription_approval")

        message = checked_message()
        with TemporaryDirectory(prefix="event-replay-") as directory:
            root = Path(directory)
            verify_pair(root)
            if checked_message() != message:
                raise EventDenied("activation_changed")
            answer = self._invoke(root / "previous", expected_digest, operation, message)
        with TemporaryDirectory(prefix="event-recheck-") as directory:
            verify_pair(Path(directory))
        if checked_message() != message:
            raise EventDenied("activation_changed")
        if self.role is None:
            if not isinstance(answer.get("state"), dict):
                raise EventDenied("invalid_projection")
            return {"preview": answer["state"]}
        if answer not in ({"status": "woke"}, {"status": "skipped"}):
            raise EventDenied("invalid_trigger_response")
        return {"would_wake": answer["status"] == "woke"}

    def check_projection(self, ledger: EventLedger, revision: str) -> None:
        """A saved view must name an enrolled projection, even before its first occurrence."""
        from ..plugin_sdk._event_ledger import channel

        if self.action != EventAction.PROJECT:
            raise EventDenied("projection_required")
        contract = ledger.catalog.resolve(self.name, self.version)
        args = {"resource": self.scope.resource}
        ledger.check_subscription(self.scope, contract, args)
        enrolled = ledger.db.execute(
            """SELECT 1 FROM routes WHERE scope=? AND generation=? AND channel=?
               AND target=? AND action='project' AND rule=? AND pin=? AND cost=0""",
            (self.scope.key, self.scope.generation, channel(contract, args),
             self.target, self._rule(revision), contract.fingerprint),
        ).fetchone()
        if enrolled is None:
            raise EventDenied("not_enrolled")

    def current(self, ledger: EventLedger, revision: str) -> dict | None:
        """Read the latest settled projection. Refreshes cannot dispatch, claim or settle work."""
        if self.action != EventAction.PROJECT:
            raise EventDenied("projection_required")
        record, _, _ = self._resolve()
        if record.content_digest != revision:
            raise EventDenied("activation_changed")
        value = ledger.snapshot(self.scope, self.target)
        return self.confirm_projection(ledger, revision, value)

    def confirm_projection(
        self, ledger: EventLedger, revision: str, value: dict | None, *, accepting: bool = False
    ) -> dict | None:
        """A poll may have stalled. Match its result to this scope's live grant and latest receipt."""
        if self.action != EventAction.PROJECT:
            raise EventDenied("projection_required")
        if ledger._authority(self.scope, "read", "subscribe")["paused"]:
            if accepting:
                raise EventDenied("projection_unavailable")
            return None
        if value is None:
            return None
        # A target can survive an upgrade. Require its exact producer, pinned rule,
        # current selection, schema and settlement before drawing this snapshot.
        # Resync can advance the channel without settling a replacement card.
        row = ledger.db.execute(
            """SELECT e.operation,e.receipt,p.gap,p.revision=v.revision AS current FROM views v
               JOIN grants g USING(scope,generation)
               JOIN effects e USING(scope,generation,target)
               JOIN journal j ON j.seq=e.seq AND j.revision=v.revision
               JOIN positions p ON p.scope=j.scope AND p.generation=j.generation AND p.channel=j.channel
               WHERE v.scope=? AND v.generation=? AND v.target=? AND g.active=1 AND g.paused=0
               AND e.action='project' AND e.status='done' AND e.selection IS g.selection
               AND e.rule=? AND e.pin=? AND j.producer=?""",
            (self.scope.key, self.scope.generation, self.target, self._rule(revision),
             ledger.catalog.resolve(self.name, self.version).fingerprint, self.scope.installation),
        ).fetchone()
        if row is not None and row["gap"]:
            if accepting:
                raise EventDenied("resync_required")
            return None
        if row is None or not row["current"] or row["receipt"] != "projected:" + digest([row["operation"], {"state": value}]):
            if accepting:
                raise EventDenied("projection_unavailable")
            return None
        return value

    def _invoke(self, folder: Path, revision: str, operation: str, message: dict) -> dict:
        request = {"package_path": str(folder), "package": self.package, "revision": revision}
        if self.role is None:
            request.update(projection=self.handler, state=None, events=[message])
        else:
            request.update(trigger=self.handler, role=self.role, operation=operation, message=message)
        try:
            return invoke_backend(
                Path(sys.executable),
                Path(sys.base_prefix),
                "synth_code.plugin_events._worker",
                folder.with_name("state"),
                frozenset(),
                request,
                timeout=LIMITS.plugin_event_page_seconds,
                read_paths=(folder,),
                writable_state=False,
            )
        except BackendRefused as error:
            reason = "mounted_handler_timeout" if error.code == "plugin_backend_timeout" else "mounted_handler_failed"
            raise _MountedInvokeFailure(
                reason,
                backend_code=error.code,
                backend_stage=error.stage,
                backend_cause=error.cause,
            ) from error


def _empty_next_turn(excluded: int = 0) -> NextTurnContext:
    return NextTurnContext(items=(), receipts=(), total_bytes=0, truncated=False, excluded=excluded)


def _route_live(route: MountedRoute, expected_activation: object) -> bool:
    try:
        return route._resolve()[2] == expected_activation
    except EventDenied as error:
        if str(error) in _INACTIVE_MOUNT_REASONS:
            return False
        raise


def assemble_next_turn_context(
    ledger: EventLedger,
    scope: EventScope,
    *,
    route: MountedRoute | None = None,
    expected_activation: Activation | None = None,
    target: str | None = None,
    rule: str | None = None,
    max_items: int = NEXT_TURN_MAX_ITEMS,
    max_bytes: int = NEXT_TURN_MAX_BYTES,
    stopped_streams: frozenset[str] = frozenset(),
    cancelled_operations: frozenset[str] = frozenset(),
    withdrawn_targets: frozenset[str] = frozenset(),
) -> NextTurnContext:
    """Consume live, non-withdrawn NEXT_TURN claims into bounded next-turn prompt context.

    Honors grant revocation/expiry, pause (`stop-stream`), cancellation (`cancel-queued`),
    selection changes, channel gaps, and package withdrawal (`withdraw`) with zero stale text.
    """
    if (
        type(max_items) is not int
        or not 1 <= max_items <= _NEXT_TURN_ITEMS_CEILING
        or type(max_bytes) is not int
        or not 1 <= max_bytes <= _NEXT_TURN_BYTES_CEILING
    ):
        raise EventDenied("invalid_limits")

    activation = None
    effective_target = target
    effective_rule = rule
    effective_pin: str | None = None

    if route is not None:
        if require_supported_host_action(route.action) != EventAction.NEXT_TURN:
            raise EventDenied("next_turn_required")
        if route.scope != scope:
            raise EventDenied("wrong_destination")
        if target is not None and target != route.target:
            raise EventDenied("wrong_destination")
        if (
            route.package in withdrawn_targets
            or route.target in withdrawn_targets
            or route.name in stopped_streams
            or scope.key in stopped_streams
        ):
            return _empty_next_turn()
        try:
            record, _, activation = route._resolve()
        except EventDenied as error:
            if str(error) in _INACTIVE_MOUNT_REASONS:
                return _empty_next_turn()
            raise
        if expected_activation is not None and activation != expected_activation:
            return _empty_next_turn()
        contract = ledger.catalog.resolve(route.name, route.version)
        effective_target = route.target
        effective_rule = route._rule(record.content_digest)
        effective_pin = contract.fingerprint
    elif scope.key in stopped_streams or (target is not None and target in withdrawn_targets):
        return _empty_next_turn()

    try:
        candidates, excluded = ledger.next_turn_candidates(
            scope,
            target=effective_target,
            rule=effective_rule,
            pin=effective_pin,
        )
    except EventDenied as error:
        if str(error) in _INACTIVE_SCOPE_REASONS:
            return _empty_next_turn()
        raise

    items: list[NextTurnItem] = []
    total_bytes = 0
    truncated = False

    for candidate in candidates:
        operation = candidate["operation"]
        if (
            operation in cancelled_operations
            or operation in stopped_streams
            or candidate["name"] in stopped_streams
            or candidate["target"] in withdrawn_targets
        ):
            excluded += 1
            continue
        if len(items) >= max_items:
            truncated = True
            break
        block = _format_next_turn_block(
            candidate["name"],
            candidate["version"],
            candidate["revision"],
            candidate["event"],
            candidate["data"],
        )
        added_bytes = len(block.encode("utf-8")) + (1 if items else 0)
        if total_bytes + added_bytes > max_bytes:
            truncated = True
            if items:
                break
            excluded += 1
            continue
        if route is not None and not _route_live(route, activation):
            return _empty_next_turn(excluded + len(items) + 1)
        try:
            claim = ledger.claim(scope, operation, rule=candidate["rule"])
        except EventDenied as error:
            if str(error) in _INACTIVE_SCOPE_REASONS:
                return _empty_next_turn(excluded + len(items) + 1)
            if str(error) in {"not_dispatchable", "pinned_behavior_unavailable"}:
                excluded += 1
                continue
            raise
        if claim.action != EventAction.NEXT_TURN or claim.context != candidate["data"]:
            raise EventDenied("wrong_destination")
        if route is not None and not _route_live(route, activation):
            return _empty_next_turn(excluded + len(items) + 1)
        receipt_id = f"next_turn:{digest([claim.operation, claim.attempt, claim.context])}"
        try:
            settled = ledger.finish(scope, claim.operation, receipt=receipt_id, attempt=claim.attempt)
        except EventDenied as error:
            if str(error) in _INACTIVE_SCOPE_REASONS:
                return _empty_next_turn(excluded + len(items) + 1)
            raise
        items.append(
            NextTurnItem(
                operation=claim.operation,
                event_id=candidate["event"],
                name=candidate["name"],
                version=candidate["version"],
                target=claim.target,
                revision=claim.revision,
                context=claim.context,
                receipt=settled,
            )
        )
        total_bytes += added_bytes

    if route is not None and not _route_live(route, activation):
        return _empty_next_turn(excluded + len(items))
    try:
        auth = ledger._authority(scope, "subscribe")
        if auth["paused"]:
            return _empty_next_turn(excluded + len(items))
    except EventDenied as error:
        if str(error) in _INACTIVE_SCOPE_REASONS:
            return _empty_next_turn(excluded + len(items))
        raise

    assembled = tuple(items)
    return NextTurnContext(
        items=assembled,
        receipts=tuple(item.receipt for item in assembled),
        total_bytes=total_bytes,
        truncated=truncated,
        excluded=excluded,
    )
