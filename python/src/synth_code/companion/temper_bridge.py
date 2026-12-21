"""Live Temper Automations session controller, projection bridge, and Desktop RPCs (SUB-641/642/644)."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from ..client import Rejected
from ..temper import (
    AutomationDetailView,
    AutomationDrawerProjection,
    AutomationKind,
    ControlAction,
    CronScheduler,
    CronWakeSpec,
    DagRunner,
    DagRunStatus,
    EventTriggerRouter,
    EventTriggerSpec,
    MachineLifecycle,
    NodeStatus,
    OutputRefView,
    StateMachineRuntime,
    StreamHealth,
    StreamItem,
    StreamSinkKind,
    StreamSourceKind,
    StreamSubscription,
    StreamSubscriptionSpec,
    SubscriptionLifecycle,
    TemperControlRefusalError,
    TemperError,
    assert_control_allowed,
    project_automation_drawer,
    project_cron_detail,
    project_dag_detail,
    project_machine_detail,
    project_stream_detail,
    sha256_digest,
)
from ..temper.errors import TEMPER_LIMITS, validate_semantic_id, validate_timestamp_ms
from .bridge_stream import BridgeProtocolError
from .storage import decode
from . import temper_monitor_link as monitor_link
from . import temper_native_stream as native_stream
from .temper_store_lock import store_write_lock
from .temper_store_codec import (
    TEMPER_STORE_SCHEMA,
    atomic_write_json,
    cron_spec_from_dict,
    cron_spec_to_dict,
    dag_spec_from_dict,
    dag_spec_to_dict,
    event_trigger_from_dict,
    event_trigger_to_dict,
    output_from_dict,
    resolve_store_path,
    stream_from_dict,
    workspace_temper_store_path,
)

__all__ = (
    "AUTOMATION_RPC_ACTIONS",
    "TEMPER_STORE_SCHEMA",
    "AutomationChangeEvent",
    "TemperBridgeError",
    "TemperSessionController",
    "controller_for_local",
    "dispatch_automation_rpc",
    "dispatch_native_stream_rpc",
    "NATIVE_STREAM_RPC_ACTIONS",
    "temper_thread_payload",
    "workspace_temper_store_path",
)

AUTOMATION_RPC_ACTIONS: Final[frozenset[str]] = frozenset({
    "desktop-automation",
    "automation-action",
})

NATIVE_STREAM_RPC_ACTIONS = frozenset({
    "temper-stream-deploy", "temper-stream-bind", "temper-stream-poll", "temper-stream-receipt",
})

_ACTION_ALIASES: Final[Mapping[str, str]] = {
    "pause": ControlAction.PAUSE.value,
    "resume": ControlAction.RESUME.value,
    "run_now": ControlAction.RUN_NOW.value,
    "trigger": ControlAction.RUN_NOW.value,
    "retry": "retry",
    "cancel": ControlAction.CANCEL.value,
    "inspect": ControlAction.INSPECT.value,
    "remove": ControlAction.REMOVE.value,
}

_ALLOWED_RPC_KEYS: Final[frozenset[str]] = frozenset({
    "automation_id",
    "id",
    "action",
    "epoch",
    "node_id",
    "event_kind",
    "payload",
    "reason",
})


class TemperBridgeError(BridgeProtocolError):
    """Typed refusal for Temper Desktop bridge requests, controls, and store validation."""


def _now_ms() -> int:
    return max(1, int(time.time_ns() // 1_000_000))


@dataclass(frozen=True, slots=True)
class AutomationChangeEvent:
    """Push event payload emitted over `push.v1` whenever Temper automation state changes."""

    kind: str
    reason: str
    automation_id: str | None
    action: str | None
    projection: AutomationDrawerProjection

    def to_dict(self) -> dict[str, Any]:
        proj_dict = self.projection.to_dict()
        return {
            "kind": self.kind,
            "reason": self.reason,
            "automation_id": self.automation_id,
            "action": self.action,
            "automations": proj_dict["rows"],
            "automations_projection": proj_dict,
        }


class TemperSessionController:
    """Thread-safe session Temper store, canonical projection builder, and control executor."""

    def __init__(
        self,
        store_path: Path | None = None,
        *,
        clock_ms: Callable[[], int] = _now_ms,
    ) -> None:
        self._lock = threading.RLock()
        self._store_path = store_path
        self._clock_ms = clock_ms
        self._machines: dict[str, StateMachineRuntime] = {}
        self._streams: dict[str, StreamSubscription] = {}
        self._native_streams: dict[str, dict] = {}
        self._crons: dict[str, CronWakeSpec] = {}
        self._cron_scheduler = CronScheduler()
        self._dags: dict[str, DagRunner] = {}
        self._event_triggers: dict[str, EventTriggerSpec] = {}
        self._event_router = EventTriggerRouter()
        self._outputs: dict[str, list[OutputRefView]] = {}
        self._clients: dict[str, Callable[[AutomationChangeEvent], Any]] = {}
        self._file_stamp: tuple[int, int] | None = None
        self._file_inode: int | None = None
        self._last_digest: str | None = None
        if store_path is not None and store_path.is_file():
            self._load_locked(store_path)

    @property
    def store_path(self) -> Path | None:
        return self._store_path

    def register_client(
        self,
        client_id: str,
        callback: Callable[[AutomationChangeEvent], Any],
    ) -> None:
        with self._lock:
            self._clients[client_id] = callback

    def unregister_client(self, client_id: str) -> None:
        with self._lock:
            self._clients.pop(client_id, None)

    def _emit_locked(
        self,
        *,
        kind: str,
        reason: str,
        automation_id: str | None = None,
        action: str | None = None,
        projection: AutomationDrawerProjection | None = None,
    ) -> AutomationChangeEvent:
        proj = projection if projection is not None else self._project_locked()
        self._last_digest = sha256_digest(proj.to_dict())
        event = AutomationChangeEvent(
            kind=kind,
            reason=reason,
            automation_id=automation_id,
            action=action,
            projection=proj,
        )
        for cb in list(self._clients.values()):
            cb(event)
        return event

    def register_machine(
        self,
        runtime: StateMachineRuntime,
        *,
        recent_outputs: tuple[OutputRefView, ...] = (),
        persist: bool = True,
        emit: bool = True,
    ) -> None:
        with self._writer(persist=persist):
            aid = runtime.spec.automation_id
            self._machines[aid] = runtime
            if recent_outputs:
                self._outputs[aid] = list(recent_outputs)
            if persist:
                self._save_locked()
            if emit:
                self._emit_locked(kind="delta", reason="registered", automation_id=aid)

    def register_stream(
        self,
        subscription: StreamSubscription,
        *,
        recent_outputs: tuple[OutputRefView, ...] = (),
        persist: bool = True,
        emit: bool = True,
    ) -> None:
        with self._writer(persist=persist):
            aid = subscription.spec.subscription_id
            if aid in self._native_streams:
                raise TemperBridgeError("temper_stream_bound", "Remove the bound native stream before replacement.")
            self._streams[aid] = subscription
            if recent_outputs:
                self._outputs[aid] = list(recent_outputs)
            if persist:
                self._save_locked()
            if emit:
                self._emit_locked(kind="delta", reason="registered", automation_id=aid)

    def deploy_native_stream(
        self, client, *, subscription_id: str, label: str, source_id: str, view_id: str,
        panel_id: str, monitor: dict | None = None,
    ) -> dict:
        """Create one owner-panel stream and its immutable native binding in one commit."""
        if self._store_path is None:
            raise TemperBridgeError("temper_store_required", "Native stream deployment needs durable storage.")
        spec = StreamSubscriptionSpec(
            subscription_id=subscription_id,
            label=label,
            source_kind=StreamSourceKind.JOURNAL_EVENTS,
            source_id=source_id,
            sink_kind=StreamSinkKind.PANEL,
            sink_target=panel_id,
            owner_role="owner",
            linked_panels=(panel_id,),
        )
        candidate = native_stream.binding(client, source=spec.source_id, view=view_id, panel=spec.sink_target)
        aid = spec.subscription_id
        if monitor is not None:
            return self._deploy_linked_stream(client, spec, candidate, monitor)
        with self._writer():
            current = self._streams.get(aid)
            if current is not None:
                existing = self._native_streams.get(aid)
                if (
                    current.spec == spec and existing is not None and "monitor_link" not in existing
                    and self._same_native_binding(existing, candidate)
                ):
                    return {
                        "status": "already_deployed", "subscription_id": aid,
                        "lifecycle": current.lifecycle.value, "binding": deepcopy(existing),
                    }
                raise TemperBridgeError("temper_automation_exists", "Automation ID already has another deployment.")
            if aid in self._machines or aid in self._crons or aid in self._dags:
                raise TemperBridgeError("temper_automation_exists", "Automation ID already has another deployment.")
            self._check_native_target_available(candidate, aid)
            stream = StreamSubscription(spec, connected_at_ms=self._clock_ms())
            self._streams[aid] = stream
            self._native_streams[aid] = candidate
            try:
                self._save_locked()
            except (OSError, ValueError):
                self._streams.pop(aid)
                self._native_streams.pop(aid)
                raise
            self._emit_locked(kind="delta", reason="native_stream_deployed", automation_id=aid)
            return {
                "status": "deployed", "subscription_id": aid,
                "lifecycle": stream.lifecycle.value, "binding": deepcopy(candidate),
            }

    def _deploy_linked_stream(self, client, spec, candidate, pin):
        aid = spec.subscription_id
        bound = monitor_link.identity(client, aid, pin)
        with self._writer():
            existing = self._native_streams.get(aid)
            current = self._streams.get(aid)
            if current is not None:
                link = existing.get("monitor_link") if existing is not None else None
                if (
                    current.spec != spec or link is None or link["binding"] != bound
                    or not self._same_native_binding(existing, candidate)
                ):
                    raise TemperBridgeError("temper_automation_exists", "Automation ID already has another deployment.")
                if link["receipt"] is not None and link["pending"] is None:
                    return self._linked_deploy_result(aid, "already_deployed")
                if link["pending"]["action"] != "bind":
                    raise TemperBridgeError("temper_monitor_control_pending", "Another monitor control is pending.")
            else:
                if aid in self._machines or aid in self._crons or aid in self._dags:
                    raise TemperBridgeError("temper_automation_exists", "Automation ID already has another deployment.")
                self._check_native_target_available(candidate, aid)
                link = {"binding": bound, "receipt": None, "pending": monitor_link.make_intent("bind")}
                self._streams[aid] = StreamSubscription(spec, connected_at_ms=self._clock_ms())
                self._native_streams[aid] = {**candidate, "monitor_link": link}
                try:
                    self._save_locked()
                except (OSError, ValueError):
                    self._streams.pop(aid)
                    self._native_streams.pop(aid)
                    raise
        panel = {
            "id": candidate["panel"], "source": candidate["source"], "view": candidate["view"],
            "registration_sha256": candidate["registration_sha256"],
        }
        receipt = monitor_link.control(client, bound, link["pending"], panel=panel)
        with self._writer():
            current_link = self._monitor_link_locked(aid, candidate["run"])
            if current_link is not None and current_link["receipt"] == receipt and current_link["pending"] is None:
                return self._linked_deploy_result(aid, "already_deployed")
            self._require_same_monitor_intent(current_link, link)
            self._commit_monitor_control_locked(aid, current_link, receipt)
            self._emit_locked(kind="delta", reason="native_stream_deployed", automation_id=aid)
            return self._linked_deploy_result(aid, "deployed")

    def _linked_deploy_result(self, aid, status):
        return {
            "status": status, "subscription_id": aid,
            "lifecycle": self._streams[aid].lifecycle.value,
            "binding": deepcopy(self._native_streams[aid]),
        }

    @staticmethod
    def _same_native_binding(existing, candidate):
        return all(
            candidate[key] == existing[key] for key in candidate.keys() - {"after", "receipts"}
        )

    def _check_native_target_available(self, candidate, subscription_id):
        if any(
            aid != subscription_id and item["run"] == candidate["run"]
            and item["panel"] == candidate["panel"]
            for aid, item in self._native_streams.items()
        ):
            raise TemperBridgeError("temper_native_panel_bound", "Native panel already has a Temper stream.")

    def bind_native_stream(self, client, subscription_id: str, view: str) -> dict:
        """Bind a pristine existing stream after owner read-back of its native mounted source."""
        if self._store_path is None:
            raise TemperBridgeError("temper_store_required", "Native stream binding needs durable storage.")
        with self._lock:
            self._sync_from_disk_locked()
            stream = self._native_target(subscription_id)
            spec = stream.spec
        candidate = native_stream.binding(client, source=spec.source_id, view=view, panel=spec.sink_target)
        with self._writer():
            stream = self._native_target(subscription_id)
            if stream.spec != spec:
                raise TemperBridgeError("temper_stream_changed", "Temper stream changed while binding.")
            existing = self._native_streams.get(subscription_id)
            if existing is not None:
                if "monitor_link" in existing or not self._same_native_binding(existing, candidate):
                    raise TemperBridgeError("temper_stream_bound", "Temper stream has another native binding.")
                return deepcopy(existing)
            if (
                stream.last_committed_cursor or stream.delivered_total or stream.buffered_count
                or stream.lifecycle is not SubscriptionLifecycle.ACTIVE or not stream.handle_attached
            ):
                raise TemperBridgeError(
                    "temper_stream_not_pristine", "Native binding requires an active stream with an empty cursor."
                )
            self._check_native_target_available(candidate, subscription_id)
            self._native_streams[subscription_id] = candidate
            try:
                self._save_locked()
            except (OSError, ValueError):
                self._native_streams.pop(subscription_id)
                raise
            return deepcopy(candidate)

    def _native_target(self, subscription_id):
        stream = self._streams.get(subscription_id)
        if (
            stream is None or stream.spec.sink_kind.value != "panel"
            or stream.spec.linked_panels != (stream.spec.sink_target,)
        ):
            raise TemperBridgeError(
                "temper_native_stream_target_invalid", "Native delivery requires a stream with one linked panel."
            )
        return stream

    def native_stream_receipt(self, client, subscription_id: str) -> dict:
        """Read the durable binding and bounded fact-delivery receipts."""
        with self._lock:
            if self._store_path is None or not self._store_path.is_file():
                raise TemperBridgeError("temper_store_required", "Native stream receipts need durable storage.")
            self._sync_from_disk_locked()
            stream = self._native_target(subscription_id)
            bound = self._native_streams.get(subscription_id)
            if bound is None or client.viewer is not None or bound["run"] != client.run:
                raise TemperBridgeError("temper_native_stream_unbound", "No native binding for this owner run.")
            return {
                "binding": deepcopy(bound), "lifecycle": stream.lifecycle.value,
                "stream_cursor": stream.last_committed_cursor,
            }

    def active_native_stream_ids(self, run: str) -> tuple[str, ...]:
        """Return only persisted active bindings for this exact owner run."""
        with self._lock:
            if self._store_path is None or not self._store_path.is_file():
                return ()
            self._sync_from_disk_locked()
            return tuple(sorted(
                aid for aid, binding in self._native_streams.items()
                if binding["run"] == run
                and not binding.get("monitor_link", {}).get("pending")
                and self._streams[aid].lifecycle is SubscriptionLifecycle.ACTIVE
                and self._streams[aid].handle_attached
            ))

    def poll_native_stream(self, client, subscription_id: str, *, cancelled=lambda: False) -> dict:
        """Read one owner source page and commit actual stream consumption with its receipt."""
        observed = self.native_stream_receipt(client, subscription_id)
        if cancelled():
            return {**observed, "status": "cancelled", "deliveries": []}
        if observed["lifecycle"] != "active":
            return {**observed, "status": "inactive", "deliveries": []}
        previous = observed["binding"]
        if previous.get("monitor_link", {}).get("pending") is not None:
            return {**observed, "status": "control_pending", "deliveries": []}
        through, items = native_stream.page(client, previous)
        with self._writer():
            if cancelled():
                return {**observed, "status": "cancelled", "deliveries": []}
            stream = self._native_target(subscription_id)
            if self._native_streams.get(subscription_id) != previous:
                raise TemperBridgeError("temper_stream_changed", "Native binding changed during source read.")
            if stream.lifecycle is not SubscriptionLifecycle.ACTIVE or not stream.handle_attached:
                return {
                    "binding": deepcopy(previous), "lifecycle": stream.lifecycle.value,
                    "stream_cursor": stream.last_committed_cursor,
                    "status": "inactive", "deliveries": [],
                }
            if through == previous["after"]:
                return {**observed, "status": "caught_up", "deliveries": []}
            next_stream = stream_from_dict(stream.to_dict())
            deliveries = []
            last_committed_item = previous.get("last_committed_item")
            filtered_since_projection = previous.get("filtered_since_projection")
            for item in items:
                accepted = next_stream.publish(item)
                if accepted.filtered:
                    outcome = "filtered"
                    if last_committed_item is not None:
                        count = 0 if filtered_since_projection is None else filtered_since_projection["count"]
                        filtered_since_projection = {"count": count + 1, "through": item.cursor}
                else:
                    if not accepted.accepted or accepted.backpressure_applied:
                        raise TemperBridgeError("temper_stream_delivery_refused", accepted.reason)
                    consumed = next_stream.drain(max_items=1)
                    if consumed != (item,) or next_stream.last_committed_cursor != item.cursor:
                        raise TemperBridgeError(
                            "temper_stream_commit_invalid", "Temper stream did not consume the exact native fact."
                        )
                    outcome = "committed"
                    last_committed_item = item.to_dict()
                    filtered_since_projection = None
                deliveries.append({"outcome": outcome, "item": item.to_dict()})
            next_binding = {
                **previous,
                "after": through,
                "receipts": (previous["receipts"] + deliveries)[-native_stream.PAGE_LIMIT:],
            }
            if last_committed_item is not None:
                next_binding.update(
                    last_committed_item=last_committed_item, projection_cursor=last_committed_item["cursor"],
                )
            if filtered_since_projection is None:
                next_binding.pop("filtered_since_projection", None)
            else:
                next_binding["filtered_since_projection"] = filtered_since_projection
            if cancelled():
                return {**observed, "status": "cancelled", "deliveries": []}
            self._streams[subscription_id] = next_stream
            self._native_streams[subscription_id] = next_binding
            try:
                self._save_locked()
            except (OSError, ValueError):
                self._streams[subscription_id] = stream
                self._native_streams[subscription_id] = previous
                raise
            self._emit_locked(kind="delta", reason="native_stream_commit", automation_id=subscription_id)
            return {
                "status": "recorded", "binding": deepcopy(next_binding),
                "lifecycle": next_stream.lifecycle.value, "stream_cursor": next_stream.last_committed_cursor,
                "deliveries": deepcopy(deliveries),
            }

    def register_cron(
        self,
        spec: CronWakeSpec,
        *,
        now_ms: int | None = None,
        recent_outputs: tuple[OutputRefView, ...] = (),
        persist: bool = True,
        emit: bool = True,
    ) -> int:
        with self._writer(persist=persist):
            ts = self._clock_ms() if now_ms is None else now_ms
            self._cron_scheduler.unregister(spec.automation_id)
            next_wake = self._cron_scheduler.register(spec, now_ms=ts)
            self._crons[spec.automation_id] = spec
            if recent_outputs:
                self._outputs[spec.automation_id] = list(recent_outputs)
            if persist:
                self._save_locked()
            if emit:
                self._emit_locked(kind="delta", reason="registered", automation_id=spec.automation_id)
            return next_wake

    def register_dag(
        self,
        runner: DagRunner,
        *,
        recent_outputs: tuple[OutputRefView, ...] = (),
        persist: bool = True,
        emit: bool = True,
    ) -> None:
        with self._writer(persist=persist):
            aid = runner.spec.dag_id
            self._dags[aid] = runner
            if recent_outputs:
                self._outputs[aid] = list(recent_outputs)
            if persist:
                self._save_locked()
            if emit:
                self._emit_locked(kind="delta", reason="registered", automation_id=aid)

    def register_event_trigger(
        self,
        spec: EventTriggerSpec,
        *,
        persist: bool = True,
        emit: bool = False,
    ) -> None:
        with self._writer(persist=persist):
            self._event_triggers[spec.trigger_id] = spec
            self._rebuild_event_router_locked()
            if persist:
                self._save_locked()
            if emit:
                self._emit_locked(kind="delta", reason="trigger_registered", automation_id=spec.automation_id)

    def _rebuild_event_router_locked(self) -> None:
        router = EventTriggerRouter()
        for tid in sorted(self._event_triggers):
            router.register(self._event_triggers[tid])
        self._event_router = router

    @contextmanager
    def _writer(self, *, persist: bool = True, reload: bool = True):
        with self._lock:
            if not persist or self._store_path is None:
                yield
                return
            with store_write_lock(self._store_path):
                if not self._store_path.is_file() and self._file_stamp is not None:
                    raise TemperBridgeError("temper_store_missing", "The active Temper store disappeared.")
                if reload:
                    self._sync_from_disk_locked()
                elif self._store_path.is_file():
                    metadata = self._store_path.stat()
                    if (metadata.st_mtime_ns, metadata.st_size, metadata.st_ino) != (
                        *(self._file_stamp or (None, None)), self._file_inode,
                    ):
                        raise TemperBridgeError("temper_store_changed", "Temper store changed before commit.")
                yield

    def _sync_from_disk_locked(self) -> bool:
        path = self._store_path
        if path is None or not path.is_file():
            return False
        st = path.stat()
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp == self._file_stamp and st.st_ino == self._file_inode:
            return False
        self._load_locked(path)
        return True

    @staticmethod
    def _restore_last_native_item(bound, stream_cursor):
        if "last_committed_item" not in bound:
            # An older store may still retain all receipts since the last delivery.
            tail = []
            for receipt in reversed(bound["receipts"]):
                if receipt["outcome"] == "committed" and receipt["item"]["cursor"] <= stream_cursor:
                    item = receipt["item"]
                    if item["cursor"] == stream_cursor or (
                        tail and tail[0]["item"]["cursor"] == stream_cursor
                        and all(entry["outcome"] == "filtered" for entry in tail)
                    ):
                        bound["last_committed_item"] = item
                        bound["projection_cursor"] = item["cursor"]
                        if tail:
                            bound["filtered_since_projection"] = {"count": len(tail), "through": stream_cursor}
                    break
                tail.append(receipt)
        if "last_committed_item" not in bound:
            if "projection_cursor" in bound or "filtered_since_projection" in bound:
                raise ValueError("native projection metadata lacks a committed item")
            return

        item = StreamItem(**bound["last_committed_item"])
        cursor = bound.get("projection_cursor")
        if (
            type(cursor) is not int or cursor != item.cursor
            or not cursor <= stream_cursor <= bound["after"]
            or item.payload.get("native_event_id") != f"{bound['run']}/{cursor}"
        ):
            raise ValueError("last native item does not match the projected cursor")
        filtered = bound.get("filtered_since_projection")
        if cursor == stream_cursor:
            if filtered is not None:
                raise ValueError("native filter evidence advances past a current projection")
        elif not (
            isinstance(filtered, dict) and filtered.keys() == {"count", "through"}
            and type(filtered["through"]) is int and filtered["through"] == stream_cursor
            and type(filtered["count"]) is int and 0 < filtered["count"] <= stream_cursor - cursor
        ):
            raise ValueError("native projection is missing filtered cursor evidence")

    def _load_locked(self, path: Path) -> None:
        try:
            with path.open("rb") as stream:
                raw = stream.read()
                metadata = os.fstat(stream.fileno())
            data = decode(raw)
        except (OSError, ValueError) as exc:
            raise TemperBridgeError("invalid_temper_store", f"Failed to read Temper store: {exc}") from exc
        if data.get("schema_version") != TEMPER_STORE_SCHEMA:
            raise TemperBridgeError(
                "unsupported_temper_store_schema",
                f"Expected schema {TEMPER_STORE_SCHEMA!r}.",
            )
        machines: dict[str, StateMachineRuntime] = {}
        streams: dict[str, StreamSubscription] = {}
        native_streams = {}
        crons: dict[str, CronWakeSpec] = {}
        scheduler = CronScheduler()
        dags: dict[str, DagRunner] = {}
        triggers: dict[str, EventTriggerSpec] = {}
        outputs: dict[str, list[OutputRefView]] = {}

        try:
            for item in data.get("machines", ()):
                rt = StateMachineRuntime.from_dict(item)
                machines[rt.spec.automation_id] = rt
            for item in data.get("streams", ()):
                sub = stream_from_dict(item)
                streams[sub.spec.subscription_id] = sub
                if "native_binding" in item:
                    bound = item["native_binding"]
                    native_stream.validate_binding(bound)
                    if "monitor_link" in bound:
                        monitor_link.validate(
                            bound["monitor_link"], sub.spec.subscription_id, bound["run"], sub.lifecycle.value,
                        )
                    if bound["source"] != sub.spec.source_id or bound["panel"] != sub.spec.sink_target:
                        raise ValueError("native binding differs from the Temper stream spec")
                    self._restore_last_native_item(bound, sub.last_committed_cursor)
                    native_streams[sub.spec.subscription_id] = bound
            cron_states: dict[str, Any] = {}
            for item in data.get("crons", ()):
                spec = cron_spec_from_dict(item["spec"])
                state = item.get("state") or {}
                seed_now = state.get("next_committed_wake_ms") or self._clock_ms()
                scheduler.register(spec, now_ms=max(1, int(seed_now) - 1))
                crons[spec.automation_id] = spec
                if state:
                    cron_states[spec.automation_id] = state
            if cron_states or data.get("cron_committed_dedupe_keys"):
                scheduler.restore_state(
                    {
                        "entries": cron_states,
                        "committed_dedupe_keys": data.get("cron_committed_dedupe_keys", []),
                    }
                )
            for item in data.get("dags", ()):
                spec = dag_spec_from_dict(item["spec"])
                runner, _ = DagRunner.recover_from_snapshot(spec, item["snapshot"])
                dags[spec.dag_id] = runner
            for item in data.get("event_triggers", ()):
                trig = event_trigger_from_dict(item)
                triggers[trig.trigger_id] = trig
            for aid, items in (data.get("outputs") or {}).items():
                outputs[str(aid)] = [output_from_dict(entry) for entry in items]
        except (KeyError, TypeError, ValueError, TemperError, BridgeProtocolError) as exc:
            raise TemperBridgeError("invalid_temper_store", f"Corrupt Temper store entry: {exc}") from exc

        self._machines = machines
        self._streams = streams
        self._native_streams = native_streams
        self._crons = crons
        self._cron_scheduler = scheduler
        self._dags = dags
        self._event_triggers = triggers
        self._rebuild_event_router_locked()
        self._outputs = outputs
        # Another owner can replace the path during decode. Stamp the bytes we read.
        self._file_stamp = (metadata.st_mtime_ns, metadata.st_size)
        self._file_inode = metadata.st_ino

    def to_store_dict(self) -> dict[str, Any]:
        with self._lock:
            return self._to_store_dict_locked()

    def _to_store_dict_locked(self) -> dict[str, Any]:
        cron_snap = self._cron_scheduler.snapshot()
        cron_entries = cron_snap.get("entries", {})
        return {
            "schema_version": TEMPER_STORE_SCHEMA,
            "updated_at_ms": self._clock_ms(),
            "machines": [self._machines[aid].to_dict() for aid in sorted(self._machines)],
            "streams": [
                {
                    **self._streams[aid].to_dict(),
                    **({"native_binding": deepcopy(self._native_streams[aid])} if aid in self._native_streams else {}),
                }
                for aid in sorted(self._streams)
            ],
            "crons": [
                {
                    "spec": cron_spec_to_dict(self._crons[aid]),
                    "state": cron_entries.get(aid, {}),
                }
                for aid in sorted(self._crons)
            ],
            "cron_committed_dedupe_keys": cron_snap.get("committed_dedupe_keys", []),
            "dags": [
                {
                    "spec": dag_spec_to_dict(self._dags[aid].spec),
                    "snapshot": self._dags[aid].snapshot(),
                }
                for aid in sorted(self._dags)
            ],
            "event_triggers": [
                event_trigger_to_dict(self._event_triggers[tid]) for tid in sorted(self._event_triggers)
            ],
            "outputs": {
                aid: [o.to_dict() for o in items]
                for aid, items in sorted(self._outputs.items())
                if items
            },
        }

    def save(self) -> Path | None:
        with self._writer(reload=False):
            return self._save_locked()

    def _save_locked(self) -> Path | None:
        if self._store_path is None:
            return None
        self._file_stamp = atomic_write_json(self._store_path, self._to_store_dict_locked())
        self._file_inode = self._store_path.stat().st_ino
        return self._store_path

    def _project_locked(self, *, now_ms: int | None = None) -> AutomationDrawerProjection:
        observed_ms = self._clock_ms() if now_ms is None else validate_timestamp_ms(now_ms, "now_ms")
        details: list[AutomationDetailView] = []
        for aid in sorted(self._streams):
            details.append(
                project_stream_detail(
                    self._streams[aid],
                    now_ms=observed_ms,
                    recent_outputs=self._outputs.get(aid, ()),
                )
            )
        for aid in sorted(self._machines):
            details.append(
                project_machine_detail(
                    self._machines[aid],
                    event_router=self._event_router,
                    recent_outputs=self._outputs.get(aid, ()),
                )
            )
        for aid in sorted(self._crons):
            details.append(
                project_cron_detail(
                    self._crons[aid],
                    self._cron_scheduler,
                    recent_outputs=self._outputs.get(aid, ()),
                )
            )
        for aid in sorted(self._dags):
            details.append(
                project_dag_detail(
                    self._dags[aid],
                    recent_outputs=self._outputs.get(aid, ()),
                )
            )
        return project_automation_drawer(details, observed_at_ms=observed_ms)

    def projection(
        self,
        *,
        now_ms: int | None = None,
        emit_if_changed: bool = False,
    ) -> AutomationDrawerProjection:
        with self._lock:
            reloaded = self._sync_from_disk_locked()
            proj = self._project_locked(now_ms=now_ms)
            digest = sha256_digest(proj.to_dict())
            if emit_if_changed and (reloaded or (self._last_digest is not None and digest != self._last_digest)):
                self._emit_locked(kind="delta", reason="store_updated", projection=proj)
            else:
                self._last_digest = digest
            return proj

    def snapshot_event(self, *, reason: str = "initial_snapshot") -> dict[str, Any]:
        proj = self.projection()
        return AutomationChangeEvent(
            kind="snapshot",
            reason=reason,
            automation_id=None,
            action=None,
            projection=proj,
        ).to_dict()

    def _locate_locked(self, automation_id: str) -> tuple[AutomationKind, Any]:
        if automation_id in self._streams:
            return AutomationKind.STREAM, self._streams[automation_id]
        if automation_id in self._machines:
            return AutomationKind.STATE_MACHINE, self._machines[automation_id]
        if automation_id in self._crons:
            return AutomationKind.CRON, self._crons[automation_id]
        if automation_id in self._dags:
            return AutomationKind.DAG, self._dags[automation_id]
        raise TemperBridgeError("automation_not_found", f"Automation {automation_id!r} was not found.")

    def perform_action(
        self,
        automation_id: str,
        raw_action: str,
        *,
        node_id: str | None = None,
        event_kind: str | None = None,
        payload: Mapping[str, Any] | None = None,
        reason: str | None = None,
        now_ms: int | None = None,
        owner_run: str | None = None,
        owner_client=None,
    ) -> dict[str, Any]:
        """Validate and execute one Desktop automation control action with push propagation."""
        try:
            clean_id = validate_semantic_id(automation_id, "automation_id")
        except TemperError as exc:
            raise TemperBridgeError("invalid_automation_id", exc.detail) from exc
        if not isinstance(raw_action, str) or raw_action not in _ACTION_ALIASES:
            raise TemperBridgeError("invalid_automation_action", f"Unsupported automation action {raw_action!r}.")
        normalized = _ACTION_ALIASES[raw_action]

        if normalized != ControlAction.INSPECT.value:
            with self._lock:
                self._sync_from_disk_locked()
                linked = self._monitor_link_locked(clean_id, owner_run) is not None
                missing = not self._has_automation_locked(clean_id)
            if linked:
                if monitor_link.owner_run(owner_client) != owner_run:
                    raise TemperBridgeError("temper_native_owner_run_mismatch", "Monitor control requires the bound owner.")
                return self._perform_linked_action(clean_id, normalized, owner_client, reason, now_ms)
            if (
                missing and normalized == ControlAction.REMOVE.value and owner_run
                and callable(getattr(owner_client, "send", None))
            ):
                try:
                    result = self._replay_linked_remove(clean_id, owner_client)
                except (Rejected, ConnectionError, TimeoutError):
                    # Older native services have no linked-removal lookup.
                    result = None
                if result is not None:
                    return result

        with self._writer(persist=normalized != ControlAction.INSPECT.value):
            if normalized == ControlAction.INSPECT.value:
                self._sync_from_disk_locked()
            ts = self._clock_ms() if now_ms is None else validate_timestamp_ms(now_ms, "now_ms")
            kind, target = self._locate_locked(clean_id)
            binding = self._native_streams.get(clean_id)
            if binding is not None and binding["run"] != owner_run:
                raise TemperBridgeError(
                    "temper_native_owner_run_mismatch", "Native Temper controls require the bound owner run."
                )
            if normalized != ControlAction.INSPECT.value and binding and "monitor_link" in binding:
                raise TemperBridgeError("temper_stream_changed", "Stream now requires linked monitor controls.")
            before = self._project_locked(now_ms=ts)
            detail = before.detail(clean_id)
            if detail is None:
                raise TemperBridgeError("automation_not_found", f"Automation {clean_id!r} was not found.")

            if normalized == ControlAction.INSPECT.value:
                proj_dict = before.to_dict()
                return {
                    "ok": True,
                    "automation_id": clean_id,
                    "action": normalized,
                    "detail": detail.to_dict(),
                    "automations": proj_dict["rows"],
                    "automations_projection": proj_dict,
                }

            if normalized != "retry":
                try:
                    assert_control_allowed(detail, ControlAction(normalized))
                except TemperControlRefusalError as exc:
                    raise TemperBridgeError(exc.refusal_code, exc.reason) from exc

            try:
                self._apply_mutation_locked(
                    clean_id,
                    kind,
                    target,
                    normalized,
                    node_id=node_id,
                    event_kind=event_kind,
                    payload=payload,
                    reason=reason,
                    ts=ts,
                )
            except TemperBridgeError:
                raise
            except TemperError as exc:
                raise TemperBridgeError(exc.code, exc.detail) from exc

            self._save_locked()
            after = self._project_locked(now_ms=ts)
            self._emit_locked(
                kind="delta",
                reason=normalized,
                automation_id=clean_id,
                action=normalized,
                projection=after,
            )
            after_dict = after.to_dict()
            updated_detail = after.detail(clean_id)
            return {
                "ok": True,
                "automation_id": clean_id,
                "action": normalized,
                "detail": updated_detail.to_dict() if updated_detail is not None else None,
                "automations": after_dict["rows"],
                "automations_projection": after_dict,
            }

    def _has_automation_locked(self, aid):
        return aid in self._streams or aid in self._machines or aid in self._crons or aid in self._dags

    def _monitor_link_locked(self, aid, run):
        stored = self._native_streams.get(aid, {})
        link = stored.get("monitor_link")
        if link is not None and stored["run"] != run:
            raise TemperBridgeError(
                "temper_native_owner_run_mismatch", "Native Temper controls require the bound owner run.",
            )
        return link

    @staticmethod
    def _require_same_monitor_intent(current, expected):
        if current != expected:
            raise TemperBridgeError("temper_monitor_control_changed", "Linked monitor intent changed before commit.")

    def _commit_monitor_control_locked(self, aid, link, receipt, *, reason=None, ts=None):
        bound = self._native_streams[aid]
        previous = self._streams[aid]
        outputs = self._outputs.get(aid)
        action = receipt["action"]
        try:
            if action != "bind":
                # Apply to a copy so a failed write retains the durable pending intent.
                self._streams[aid] = stream_from_dict(previous.to_dict())
                self._apply_mutation_locked(
                    aid, AutomationKind.STREAM, self._streams[aid], action,
                    node_id=None, event_kind=None, payload=None, reason=reason, ts=ts,
                )
            if action != ControlAction.REMOVE.value:
                self._native_streams[aid] = {
                    **bound, "monitor_link": {**link, "pending": None, "receipt": receipt},
                }
            self._save_locked()
        except (OSError, ValueError, TemperError):
            self._streams[aid] = previous
            self._native_streams[aid] = bound
            if outputs is not None:
                self._outputs[aid] = outputs
            raise

    def _linked_action_result_locked(self, aid, action, receipt, *, now_ms, emit=False):
        projection = self._project_locked(now_ms=now_ms)
        if emit:
            self._emit_locked(kind="delta", reason=action, automation_id=aid, action=action, projection=projection)
        detail = projection.detail(aid)
        value = projection.to_dict()
        return {
            "ok": True, "automation_id": aid, "action": action,
            "detail": detail.to_dict() if detail is not None else None,
            "automations": value["rows"], "automations_projection": value,
            "monitor_receipt": deepcopy(receipt),
        }

    def _replay_linked_remove(self, aid, client, expected=None):
        status = monitor_link.removed_status(client, aid)
        if status is None or (expected is not None and status != expected):
            return None
        with self._lock:
            self._sync_from_disk_locked()
            if self._has_automation_locked(aid):
                return None
            return self._linked_action_result_locked(aid, "remove", expected or status, now_ms=self._clock_ms())

    def _clear_refused_intent(self, aid, run, link) -> None:
        with self._writer():
            current = self._monitor_link_locked(aid, run)
            if current is None or current["pending"] != link["pending"]:
                return
            previous = self._native_streams[aid]
            self._native_streams[aid] = {**previous, "monitor_link": {**current, "pending": None}}
            try:
                self._save_locked()
            except (OSError, ValueError):
                self._native_streams[aid] = previous
                raise

    def _perform_linked_action(self, aid, action, client, reason, now_ms):
        if action not in {"pause", "resume", "remove"}:
            raise TemperBridgeError("temper_monitor_link_control_invalid", "Linked streams support Pause, Resume, and Remove.")
        run = monitor_link.owner_run(client)
        with self._writer():
            link = self._monitor_link_locked(aid, run)
            ts = self._clock_ms() if now_ms is None else validate_timestamp_ms(now_ms, "now_ms")
            if link is not None:
                pending, prior = link["pending"], link["receipt"]
                if pending is not None and pending["action"] != action:
                    raise TemperBridgeError("temper_monitor_control_pending", "Another monitor control is pending.")
                if pending is None:
                    if prior["action"] == action:
                        return self._linked_action_result_locked(aid, action, prior, now_ms=ts)
                    detail = self._project_locked(now_ms=ts).detail(aid)
                    try:
                        assert_control_allowed(detail, ControlAction(action))
                    except TemperControlRefusalError as exc:
                        raise TemperBridgeError(exc.refusal_code, exc.reason) from exc
                    previous = self._native_streams[aid]
                    link = {**link, "pending": monitor_link.make_intent(action)}
                    self._native_streams[aid] = {**previous, "monitor_link": link}
                    try:
                        self._save_locked()
                    except (OSError, ValueError):
                        self._native_streams[aid] = previous
                        raise
        if link is None:
            if action == "remove":
                replay = self._replay_linked_remove(aid, client)
                if replay is not None:
                    return replay
            raise TemperBridgeError("temper_monitor_control_changed", "Linked monitor intent changed before dispatch.")

        try:
            receipt = monitor_link.control(client, link["binding"], link["pending"], link["receipt"]["seq"])
        except Rejected:
            # The runtime refused it: nothing was applied, so its intent must not block the next
            # control on this check (qha39: a refused Resume left Remove refused for good). A lost
            # or unmatched reply keeps the intent: only a replay of the same action may settle it.
            self._clear_refused_intent(aid, run, link)
            raise
        with self._writer():
            current = self._monitor_link_locked(aid, run)
            if current is not None and current["receipt"] == receipt and current["pending"] is None:
                return self._linked_action_result_locked(aid, action, receipt, now_ms=ts)
            if current is not None or action != "remove":
                self._require_same_monitor_intent(current, link)
                self._commit_monitor_control_locked(aid, link, receipt, reason=reason, ts=ts)
                return self._linked_action_result_locked(aid, action, receipt, now_ms=ts, emit=True)
        replay = self._replay_linked_remove(aid, client, expected=receipt)
        if replay is not None:
            return replay
        raise TemperBridgeError("temper_monitor_control_changed", "Linked monitor changed before removal could be confirmed.")

    def _apply_mutation_locked(
        self,
        automation_id: str,
        kind: AutomationKind,
        target: Any,
        action: str,
        *,
        node_id: str | None,
        event_kind: str | None,
        payload: Mapping[str, Any] | None,
        reason: str | None,
        ts: int,
    ) -> None:
        if action == ControlAction.PAUSE.value:
            note = reason or "owner_paused"
            if kind is AutomationKind.CRON:
                self._cron_scheduler.pause(automation_id, timestamp_ms=ts)
            else:
                target.pause(reason=note, timestamp_ms=ts)
            return

        if action == ControlAction.RESUME.value:
            if kind is AutomationKind.CRON:
                self._cron_scheduler.resume(automation_id, timestamp_ms=ts)
            else:
                target.resume(timestamp_ms=ts)
            return

        if action == ControlAction.RUN_NOW.value:
            if kind is AutomationKind.STATE_MACHINE:
                chosen = event_kind
                if chosen is None:
                    outgoing = [t for t in target.spec.transitions if t.from_state == target.current_state]
                    chosen = outgoing[0].on_event if outgoing else "manual.trigger"
                target.apply_event(chosen, payload or {}, trigger_seq=target.seq + 1, timestamp_ms=ts)
            elif kind is AutomationKind.CRON:
                self._record_output_locked(
                    automation_id,
                    OutputRefView(
                        ref_id=f"manual-{automation_id}-{ts}",
                        kind="cron_trigger",
                        label=target.label,
                        summary="Manual run triggered",
                        timestamp_ms=ts,
                    ),
                )
            elif kind is AutomationKind.DAG:
                if target.status is DagRunStatus.PENDING:
                    target._status = DagRunStatus.RUNNING
                self._record_output_locked(
                    automation_id,
                    OutputRefView(
                        ref_id=f"manual-{automation_id}-{ts}",
                        kind="dag_trigger",
                        label=target.spec.label,
                        summary="Manual DAG run triggered",
                        timestamp_ms=ts,
                    ),
                )
            return

        if action == "retry":
            self._apply_retry_locked(automation_id, kind, target, node_id=node_id, ts=ts)
            return

        if action == ControlAction.CANCEL.value:
            note = reason or "owner_cancelled"
            if kind is AutomationKind.STREAM:
                target.disable(reason=note, timestamp_ms=ts)
            elif kind is AutomationKind.CRON:
                self._cron_scheduler.pause(automation_id, timestamp_ms=ts)
            else:
                target.cancel(reason=note, timestamp_ms=ts)
            return

        if action == ControlAction.REMOVE.value:
            note = reason or "owner_removed"
            if kind is AutomationKind.STREAM:
                target.remove(reason=note, timestamp_ms=ts)
                self._streams.pop(automation_id, None)
                self._native_streams.pop(automation_id, None)
            elif kind is AutomationKind.STATE_MACHINE:
                self._machines.pop(automation_id, None)
            elif kind is AutomationKind.CRON:
                self._cron_scheduler.unregister(automation_id)
                self._crons.pop(automation_id, None)
            elif kind is AutomationKind.DAG:
                self._dags.pop(automation_id, None)
            self._outputs.pop(automation_id, None)
            return

        raise TemperBridgeError("invalid_automation_action", f"Unhandled action {action!r}.")

    def _apply_retry_locked(
        self,
        automation_id: str,
        kind: AutomationKind,
        target: Any,
        *,
        node_id: str | None,
        ts: int,
    ) -> None:
        if kind is AutomationKind.DAG:
            if node_id is not None:
                target.retry_node(node_id, timestamp_ms=ts)
                return
            failed = [nid for nid, st in target.node_statuses.items() if st is NodeStatus.FAILED]
            if not failed:
                raise TemperBridgeError("not_failed", f"DAG {automation_id!r} has no failed nodes to retry.")
            for nid in failed:
                target.retry_node(nid, timestamp_ms=ts)
            return
        if kind is AutomationKind.STATE_MACHINE:
            if target.lifecycle is not MachineLifecycle.FAILED:
                raise TemperBridgeError("not_failed", f"Automation {automation_id!r} is not in a failed state.")
            target._lifecycle = MachineLifecycle.ACTIVE
            target._failed_reason = None
            target._attempt_generation += 1
            target._last_event_at_ms = ts
            return
        if kind is AutomationKind.STREAM:
            if target.health is not StreamHealth.FAILED:
                raise TemperBridgeError("not_failed", f"Stream {automation_id!r} is not in a failed state.")
            target.pause(reason="retry_reset", timestamp_ms=ts)
            target.resume(timestamp_ms=ts)
            return
        raise TemperBridgeError(
            "not_failed",
            f"Automation {automation_id!r} does not support retry in its current state.",
        )

    def _record_output_locked(self, automation_id: str, output: OutputRefView) -> None:
        bucket = self._outputs.setdefault(automation_id, [])
        bucket.insert(0, output)
        if len(bucket) > TEMPER_LIMITS.history_entries_max:
            del bucket[TEMPER_LIMITS.history_entries_max :]


def controller_for_local(local: Any) -> TemperSessionController:
    """Return or initialize the shared `TemperSessionController` bound to `local`."""
    existing = getattr(local, "temper_controller", None)
    if isinstance(existing, TemperSessionController):
        return existing
    controller = TemperSessionController(store_path=resolve_store_path(local))
    local.temper_controller = controller
    return controller


def temper_thread_payload(local: Any, *, now_ms: int | None = None) -> dict[str, Any]:
    """Build `automations` and `automations_projection` fields for `desktop-thread` frames."""
    controller = controller_for_local(local)
    proj = controller.projection(now_ms=now_ms, emit_if_changed=True)
    proj_dict = proj.to_dict()
    return {
        "automations": proj_dict["rows"],
        "automations_projection": proj_dict,
    }


def dispatch_automation_rpc(
    local: Any,
    action: str,
    arguments: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate and execute one Desktop automation control RPC."""
    if action not in AUTOMATION_RPC_ACTIONS:
        raise TemperBridgeError("unknown_automation_rpc_action", f"Unknown RPC {action!r}.")
    if not isinstance(arguments, Mapping):
        raise TemperBridgeError("invalid_automation_arguments", "Arguments must be a JSON object.")
    unknown = set(arguments) - _ALLOWED_RPC_KEYS
    if unknown:
        raise TemperBridgeError("invalid_automation_arguments", f"Unexpected arguments: {sorted(unknown)!r}.")
    client = getattr(local, "client", None)
    if getattr(client, "viewer", None) is not None:
        raise TemperBridgeError("desktop_owner_required", "Automation controls require an owner session.")

    epoch = arguments.get("epoch")
    if epoch is not None and (not isinstance(epoch, str) or not epoch):
        raise TemperBridgeError("invalid_automation_arguments", "epoch must be a non-empty string.")

    raw_id = arguments.get("automation_id") if "automation_id" in arguments else arguments.get("id")
    if not isinstance(raw_id, str) or not raw_id:
        raise TemperBridgeError("invalid_automation_id", "automation_id must be a non-empty string.")

    raw_action = arguments.get("action")
    if not isinstance(raw_action, str) or not raw_action:
        raise TemperBridgeError("invalid_automation_action", "action must be a non-empty string.")

    node_id = arguments.get("node_id")
    if node_id is not None and (not isinstance(node_id, str) or not node_id):
        raise TemperBridgeError("invalid_automation_arguments", "node_id must be a non-empty string.")

    event_kind = arguments.get("event_kind")
    if event_kind is not None and (not isinstance(event_kind, str) or not event_kind):
        raise TemperBridgeError("invalid_automation_arguments", "event_kind must be a non-empty string.")

    payload = arguments.get("payload")
    if payload is not None and not isinstance(payload, Mapping):
        raise TemperBridgeError("invalid_automation_arguments", "payload must be a JSON object.")

    reason = arguments.get("reason")
    if reason is not None and (not isinstance(reason, str) or not reason):
        raise TemperBridgeError("invalid_automation_arguments", "reason must be a non-empty string.")

    return controller_for_local(local).perform_action(
        raw_id,
        raw_action,
        node_id=node_id,
        event_kind=event_kind,
        payload=payload,
        reason=reason,
        owner_run=getattr(client, "run", None),
        owner_client=client,
    )


def dispatch_native_stream_rpc(local, action: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Bind or poll only the owner-run native source. The caller never provides a fact body."""
    if action not in NATIVE_STREAM_RPC_ACTIONS or not isinstance(arguments, Mapping):
        raise TemperBridgeError("invalid_native_stream_request", "Invalid native Temper stream RPC.")
    if action == "temper-stream-deploy":
        keys = {"subscription_id", "label", "source_id", "view_id", "panel_id"}
    elif action == "temper-stream-bind":
        keys = {"subscription_id", "view_id"}
    else:
        keys = {"subscription_id"}
    optional = {"monitor"} if action == "temper-stream-deploy" else set()
    if not keys <= set(arguments) <= keys | optional or any(
        not isinstance(arguments[key], str) or not arguments[key] for key in keys
    ):
        raise TemperBridgeError("invalid_native_stream_request", "Expected only a stream ID and the binding view.")
    if "monitor" in arguments and not monitor_link.pin_is_valid(arguments["monitor"]):
        raise TemperBridgeError("invalid_native_stream_request", "Expected an exact native monitor identity.")
    client = local.client
    if client.viewer is not None:
        raise TemperBridgeError("desktop_owner_required", "Native Temper stream controls require an owner.")
    controller = controller_for_local(local)
    subscription_id = arguments["subscription_id"]
    if action == "temper-stream-deploy":
        workspace = getattr(local, "workspace", None)
        if workspace is not None and controller.store_path != workspace_temper_store_path(Path(workspace)):
            raise TemperBridgeError(
                "temper_workspace_store_required",
                "Native stream deployment requires the canonical workspace Temper store.",
            )
        try:
            return controller.deploy_native_stream(client, **arguments)
        except TemperError as error:
            raise TemperBridgeError(error.code, error.detail) from error
    if action == "temper-stream-bind":
        return controller.bind_native_stream(client, subscription_id, arguments["view_id"])
    if action == "temper-stream-poll":
        return controller.poll_native_stream(client, subscription_id)
    return controller.native_stream_receipt(client, subscription_id)
