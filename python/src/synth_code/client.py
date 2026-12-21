"""Local protocol transport and read-only inspection for SYN-6245."""

import hashlib
import json
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from threading import Condition, Lock, Thread
from threading import Event as StopSignal

from .edition import Edition, edition_from_initialize
from .history_generated import DurableEvent, HistorySnapshot
from .history_wire import message_text, read_event, read_history
from .limits import LIMITS
from .playbook_history import PlaybookHistory, read_playbook_history
from .protocol import Event
from .transport import CommandCapacity, Connection


def _subagent_rows(nodes):
    """Extract child rows from the existing snapshot without replaying past tool calls."""
    for node in nodes or ():
        if not isinstance(node, dict):
            continue
        try:
            assignment = json.loads(node.get("assignment", ""))
        except (TypeError, ValueError):
            continue
        if (not isinstance(assignment, list) or len(assignment) != 3
                or assignment[1] != "subagent" or not isinstance(assignment[2], str)
                or not isinstance(node.get("id"), str) or not isinstance(node.get("parent"), str)
                or not isinstance(node.get("state"), str) or not isinstance(node.get("result") or "", str)):
            continue
        yield {"id": node["id"], "parent": node["parent"], "assignment": assignment[2],
               "state": node["state"], "result": node.get("result")}


class Rejected(ValueError):
    def __init__(self, message, *, refusal=None, fault=None):
        super().__init__(message)
        self.refusal = refusal
        self.fault = fault


def previous_display_page(history, state):
    """Seek over quiet checks without changing the inspection cursor or live feed."""
    before = history.get("before")
    if before is None or "previous_display_anchor" not in state:
        return before
    anchor = state["previous_display_anchor"]
    if anchor is None:
        return None
    if type(anchor) is not int or not 0 < anchor < before:
        raise ConnectionError("Invalid earlier transcript anchor")
    return anchor + 1


def _backfill_core(client, history, state=None):
    """Recover context when background checks occupied the whole first page.

    The subscription thread reads at the original cursor. Older pages are
    display-only and must never replay approvals, tools or notifications.
    """
    pages = []
    page = history
    for _ in range(6):
        # A page may end between a question and its answer. Include the question.
        if any(row["kind"] == "input" and row.get("target") == "core"
               for row in page.get("transcript", ())):
            break
        before = previous_display_page(page, state or {})
        if before is None:
            break
        page, state = client.history_page(at=history["cursor"], before=before)
        next_before = page.get("before")
        if page["cursor"] != history["cursor"] or (next_before is not None and next_before >= before):
            raise ConnectionError("Earlier transcript changed during reconnect")
        pages.append(page)
    return pages


class Client:
    _transport: Connection | None = None

    def __init__(self, state: Path, run: str, version: int = 2, viewer=None):
        self.viewer = viewer
        self.state = state.absolute()
        self.run = run
        self.version = version
        self._lock = Lock()
        self._transport = None
        self._closed = False
        self._subscription = None
        self.edition = Edition.BETA
        self.terminal_policy = None
        self.capabilities = frozenset()
        self._model_ui_picker = None
        self._model_ui_picker_cursor = None
        self._rate_limit_tracker = None

    @property
    def model_ui_picker(self):
        return self._model_ui_picker

    @model_ui_picker.setter
    def model_ui_picker(self, value) -> None:
        self._model_ui_picker = value
        self._model_ui_picker_cursor = None

    @property
    def rate_limit_tracker(self):
        return self._rate_limit_tracker

    @rate_limit_tracker.setter
    def rate_limit_tracker(self, value) -> None:
        self._rate_limit_tracker = value

    def ensure_model_picker(self, *, snapshot: dict | None = None):
        """Return the session picker, reconciling a supplied runtime snapshot in place."""
        from .model_ui import TuiModelPicker, UnifiedModelPicker

        with self._lock:
            existing = self._model_ui_picker
            if isinstance(existing, TuiModelPicker):
                existing = existing.picker
            if isinstance(existing, UnifiedModelPicker) and snapshot is None:
                return existing

        supplied_snapshot = snapshot is not None
        if snapshot is None:
            runtime_snapshot = self.send("snapshot")
            snapshot = runtime_snapshot if isinstance(runtime_snapshot, dict) else {}
        picker = build_session_model_picker(self, snapshot=snapshot)
        cursor = snapshot.get("cursor")
        with self._lock:
            existing = self._model_ui_picker
            if isinstance(existing, TuiModelPicker):
                existing = existing.picker
            if isinstance(existing, UnifiedModelPicker):
                if not supplied_snapshot:
                    return existing
                if (
                    type(cursor) is int
                    and self._model_ui_picker_cursor is not None
                    and cursor < self._model_ui_picker_cursor
                ):
                    return existing
                existing.reconcile_runtime_snapshot(picker)
                picker = existing
            else:
                self._model_ui_picker = picker
            if type(cursor) is int:
                self._model_ui_picker_cursor = cursor
            return picker

    def ensure_rate_limit_tracker(
        self,
        *,
        provider: str | None = None,
        account_id: str | None = None,
        workspace: str | None = None,
    ):
        """Return or lazily initialize the session-bound Core `RateLimitTracker`."""
        from .model_ui import RateLimitScope, RateLimitTracker, TuiModelPicker, UnifiedModelPicker

        with self._lock:
            if isinstance(self._rate_limit_tracker, RateLimitTracker):
                return self._rate_limit_tracker
            eff_provider = provider
            eff_account = account_id
            picker = self._model_ui_picker
            if isinstance(picker, TuiModelPicker):
                picker = picker.picker
            if isinstance(picker, UnifiedModelPicker) and "core" in picker.roles:
                core_binding = picker.binding("core")
                eff_provider = eff_provider or core_binding.provider_id
                eff_account = eff_account or core_binding.account_id
            scope = RateLimitScope(
                provider=eff_provider or "inkling-2-mini",
                account_id=eff_account,
                workspace=workspace,
                session=self.run,
            )
            tracker = RateLimitTracker(scope)
            self._rate_limit_tracker = tracker
            return tracker

    def apply_model_selection(self, receipt) -> dict | None:
        """Push a committed `UnifiedModelPicker` selection receipt to the live runtime."""
        if self.viewer is not None:
            raise ValueError("Changing models requires the owner terminal")
        hook = getattr(self, "on_model_select", None)
        if callable(hook):
            hook(receipt)
        target_effort = (
            receipt.pending_effort.value
            if receipt.pending_effort is not None
            else (receipt.effort.value if receipt.effort is not None else None)
        )
        return self.send(
            "set_model",
            role=receipt.role,
            provider=receipt.provider_id,
            model=receipt.model_id,
            effort=target_effort,
        )

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def __del__(self):
        if self._transport is not None:
            self._transport.close()

    def close(self):
        with self._lock:
            self._closed = True
            subscription, transport = self._subscription, self._transport
            self._transport = None
        if transport is not None:
            transport.close()
        if subscription is not None:
            subscription.close()

    def page(self, after: int) -> list[Event]:
        events = self.send("events", after=after, limit=LIMITS.client_event_page_rows)["events"]
        if self.viewer is None:
            for event in events:
                read_event(event, self.run)
        return events

    def event(self, sequence: int) -> DurableEvent:
        if type(sequence) is not int or sequence < 1:
            raise ValueError("Invalid event sequence")
        records = self.send("events", after=sequence - 1, limit=1)["events"]
        if not records or records[0]["seq"] != sequence:
            raise ValueError(f"Unknown event #{sequence}")
        return read_event(records[0], self.run)

    def snapshot(self, *, at: int | None = None, before: int | None = None) -> HistorySnapshot:
        _, history = self._snapshot(at=at, before=before)
        return history

    def playbook(self, agent: str) -> PlaybookHistory:
        """The ``agent.playbook`` revisions of side agent ``agent``, oldest first."""
        if not isinstance(agent, str) or not agent:
            raise ValueError("Playbook read requires an agent name")
        return read_playbook_history(self.send("playbook", agent=agent))

    def companion(self, action: str, **fields: object) -> dict:
        """Use the owner-only paired session protocol on a negotiated connection."""
        self._connection()
        if self.viewer is not None or "side_angel_v1" not in self.capabilities:
            raise Rejected("side_angel_unavailable")
        return self.send("side_angel", request={"action": action, **fields})

    def record_mcp_event(
        self,
        *,
        server: str,
        event_id: str,
        method: str,
        kind: str | None = None,
        event_name: str | None = None,
        subscription_id: str | None = None,
        cursor: str | None = None,
        truncated: bool | None = None,
        resource_uri: str | None = None,
        level: str | None = None,
        summary: str | None = None,
        payload: dict | None = None,
        observed_at: int | None = None,
    ) -> dict:
        """Record a typed MCP server event into the run journal via ``mcp.event.record``."""
        body: dict[str, object] = {
            "server": server,
            "event_id": event_id,
            "method": method,
        }
        if kind is not None:
            body["kind"] = kind
        if event_name is not None:
            body["event_name"] = event_name
        if subscription_id is not None:
            body["subscription_id"] = subscription_id
        if cursor is not None:
            body["cursor"] = cursor
        if truncated is not None:
            body["truncated"] = truncated
        if resource_uri is not None:
            body["resource_uri"] = resource_uri
        if level is not None:
            body["level"] = level
        if summary is not None:
            body["summary"] = summary
        if payload is not None:
            body["payload"] = payload
        if observed_at is not None:
            body["observed_at"] = observed_at
        return self.send("mcp.event.record", **body)

    def _connection(self):
        with self._lock:
            if self._closed:
                raise ConnectionError("Local engine client closed")
            if self._transport is None or self._transport.closed:
                name = "view.sock" if self.viewer is not None else "agent.sock"
                transport = Connection(self.state / name, self.run, self.viewer, self.version)
                try:
                    metadata = _result(
                        transport.request(
                            "initialize",
                            {
                                "client_version": "0.0.4",
                                "capabilities": [
                                    "subscribe",
                                    "live_frames",
                                    "multiplexed_commands",
                                ],
                            },
                            timeout=LIMITS.client_hello_timeout_seconds,
                        )
                    )
                    if (
                        not isinstance(metadata, dict)
                        or metadata.get("schema") != 2
                        or not isinstance(metadata.get("capabilities"), list)
                        or "subscribe" not in metadata["capabilities"]
                    ):
                        raise ConnectionError("Local engine does not support v2 subscriptions")
                    self.edition = edition_from_initialize(metadata)
                    self.capabilities = frozenset(metadata["capabilities"])
                    limits = metadata.get("limits")
                    limit = limits.get("in_flight") if isinstance(limits, dict) else None
                    if type(limit) is int and limit > 0:
                        transport.pending_limit = min(transport.pending_limit, limit)
                except (OSError, ValueError):
                    transport.close()
                    raise
                self._transport = transport
            return self._transport

    def send(self, op, **fields):
        # A busy journal can delay a live publisher's health acknowledgement.
        timeout = {"turn": 910, "execute": 55, "source.health": 55}.get(op, 12)
        connection = self._connection()
        if op == "source.register" and "agent_ui_views" not in self.capabilities:
            fields.pop("views", None)
        try:
            return _result(connection.request(op, fields, timeout))
        except CommandCapacity as error:
            limit = connection.pending_limit
            raise Rejected(
                str(error),
                refusal={
                    "code": "invalid_request",
                    "stage": "request",
                    "retryable": True,
                    "failed_check": "in_flight_commands_lt",
                    "expected": limit,
                    "actual": limit,
                    "ids": {"run": self.run},
                },
            ) from error

    def subscribe(self, after=0, *, wake=lambda: None, with_history=False, source=None):
        if source is not None and (
            with_history
            or not isinstance(source, tuple)
            or len(source) != 2
            or any(not isinstance(identity, str) or not identity for identity in source)
        ):
            raise ValueError("Scoped subscription requires a source and view identity")
        with self._lock:
            if self._closed:
                raise ConnectionError("Local engine client closed")
            if self._subscription is not None:
                raise ValueError("This client already has an active subscription")
            self._subscription = Subscription(
                self, after, wake, with_history=with_history, source=source
            )
            return self._subscription

    def _snapshot(self, *, at, before):
        fields = {}
        if at is not None:
            fields["at"] = at
        if before is not None:
            fields["before"] = before
        snapshot = self.send("snapshot", **fields)
        if not isinstance(snapshot, dict):
            raise ConnectionError("Invalid snapshot from the local engine")
        return snapshot, read_history(snapshot.get("history"), self.run, at=at, before=before)

    def history_page(self, *, at=None, before=None):
        snapshot, history = self._snapshot(at=at, before=before)
        resolved: dict[tuple[str, int], str] = {}
        rows = [self._hydrate_event(event, resolved) for event in history["rows"]]
        transcript = [self._hydrate_block(block, resolved) for block in history["transcript"]]
        state = {
            "profile": snapshot.get("profile"),
            "side_activity": snapshot.get("side_activity"),
            "automation": snapshot.get("automation"),
            "nodes": list(_subagent_rows(snapshot.get("nodes"))),
            "open_tool_clocks": snapshot.get("open_tool_clocks"),
            "model_targets": snapshot.get("model_targets", ()),
            "workflow_event": snapshot.get("workflow_event"),
            "view_state": snapshot.get("view_state"),
            "agent_ui": snapshot.get("agent_ui"),
            "sources": snapshot.get("sources", ()),
            "tool_pins": snapshot.get("tool_pins", ()),
        }
        if "previous_display_anchor" in snapshot:
            state["previous_display_anchor"] = snapshot["previous_display_anchor"]
        return {**history, "rows": rows, "transcript": transcript}, state

    def _hydrate_event(self, event, resolved=None):
        if resolved is None:
            resolved = {}
        change = event.get("history_change")
        block = change["upsert"] if change else None
        if block is not None:
            # The upsert carries the canonical display row, including its original anchor.
            block = self._hydrate_block(block, resolved)
            event = {**event, "history_change": {**change, "upsert": block}}
        if event["kind"] not in {"message.completed", "reasoning.summary"}:
            return event
        payload = event["payload"]
        if payload.get("text_ref") is None or isinstance(payload.get("text"), str):
            return event
        if block is not None and "text" in block:
            text = block["text"]
        else:
            text = self._history_text(payload, resolved)
        return {**event, "payload": {**payload, "text": text}}

    def _hydrate_block(self, block, resolved):
        if block["kind"] in {"message", "reasoning"} and block.get("text_ref") is not None:
            return {**block, "text": self._history_text(block, resolved)}
        return block

    def _history_text(self, body, resolved):
        reference = body["text_ref"]
        key = reference["sha256"], reference["bytes"]
        if key not in resolved:
            resolved[key] = message_text(self, body)
        return resolved[key]


def _result(reply):
    if reply.get("ok") is False:
        raise _rejection(reply)
    if reply.get("ok") is not True:
        raise ConnectionError("Invalid reply from the local engine")
    if "result" not in reply:
        raise ConnectionError("Incomplete reply from the local engine")
    return reply["result"]


def _rejection(frame):
    refusal, fault = frame.get("refusal"), frame.get("fault")
    error = frame.get("error")
    if not isinstance(error, str):
        detail = refusal or fault or error
        error = detail.get("code") if isinstance(detail, dict) else frame.get("code")
        if not isinstance(error, str):
            error = "Local engine refused request"
    return Rejected(error, refusal=refusal, fault=fault)


SUBSCRIPTION_BATCH = LIMITS.client_subscription_batch_events


class Subscription:
    """Queue ordered push frames and resume from the last queued durable row."""

    def __init__(self, client, after, wake, *, with_history=False, source=None):
        if type(after) is not int or after < 0:
            raise ValueError("Invalid subscription cursor")
        self._client = client
        self._cursor = after
        self._source = source
        self._with_history = with_history
        self._seed_history = with_history
        self._wake = wake
        self._condition = Condition()
        self._queue = deque()
        self._stopped = StopSignal()
        self._worker = Thread(target=self._follow, daemon=True, name="synth-subscription")
        self._worker.start()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        with self._condition:
            self._stopped.set()
            self._queue.clear()
            self._condition.notify_all()
        # Closing this socket also releases a server-side replay that is blocked
        # on our consumer. A subsequent command opens a fresh connection.
        with self._client._lock:
            if self._client._subscription is self:
                self._client._subscription = None
                if self._client._transport is not None:
                    self._client._transport.close()

    def drain(self):
        with self._condition:
            batch = list(self._queue)
            self._queue.clear()
            self._condition.notify_all()
            return batch

    def __iter__(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._queue or self._stopped.is_set())
                if not self._queue:
                    return
                frame = self._queue.popleft()
                self._condition.notify_all()
            yield frame
            if frame["type"] == "refused":
                return

    def _publish(self, frame):
        with self._condition:
            self._condition.wait_for(
                lambda: self._stopped.is_set() or len(self._queue) < SUBSCRIPTION_BATCH
            )
            if self._stopped.is_set():
                return False
            self._queue.append(frame)
            self._condition.notify_all()
        self._wake()
        return True

    def _follow(self):
        delay = 0.1
        while not self._stopped.is_set():
            transport = None
            try:
                transport = self._client._connection()
                if self._stopped.is_set():
                    transport.close()
                    return
                if self._seed_history:
                    history, state = self._client.history_page()
                    if history["cursor"] < self._cursor:
                        raise ConnectionError(f"Transcript snapshot precedes #{self._cursor}")
                    if self._source is None and self._client.viewer is None and history.get("before"):
                        state["earlier"] = _backfill_core(self._client, history, state)
                    if not self._publish({"type": "history", "history": history, "state": state}):
                        return
                    self._cursor = history["cursor"]
                    self._seed_history = False
                if self._source is None:
                    fields = {"after": self._cursor}
                    if self._client.terminal_policy is not None and "agent_ui" in self._client.capabilities:
                        fields["agent_ui"] = self._client.terminal_policy
                    _result(transport.request("subscribe", fields, timeout=LIMITS.client_subscribe_timeout_seconds))
                else:
                    source, view = self._source
                    _result(
                        transport.request(
                            "source.subscribe",
                            {"after": self._cursor, "source": source, "view_id": view},
                            timeout=LIMITS.client_subscribe_timeout_seconds,
                        )
                    )
                while frame := transport.next_push(self._stopped):
                    kind = frame["type"]
                    if kind == "refused":
                        raise _rejection(frame)
                    if kind == "lagged":
                        resync_from = frame.get("resync_from")
                        gap_after = (
                            resync_from
                            if type(resync_from) is int and resync_from >= 0
                            else self._cursor
                        )
                        if not self._publish({"type": "resyncing", "gap_after": gap_after}):
                            return
                        break
                    if kind == "event":
                        event = self._event(frame)
                        if self._with_history:
                            frame = {**frame, "event": self._client._hydrate_event(event)}
                    if kind == "caught_up" and frame.get("seq") != self._cursor:
                        raise ConnectionError(f"Inconsistent catch-up cursor after #{self._cursor}")
                    if kind == "live":
                        body = frame.get("frame")
                        if not isinstance(body, dict):
                            raise ConnectionError("Invalid live frame from the local engine")
                        if self._source is not None and (
                            body.get("kind") != "view.changed"
                            and (
                                body.get("kind") not in {"source.frame", "source.health"}
                                or body.get("source") != self._source[0]
                            )
                        ):
                            raise ConnectionError(
                                "Live frame exceeded its authenticated source scope"
                            )
                    if not self._publish(frame):
                        return
                    if kind == "event":
                        self._cursor = event["seq"]
                    if kind in {"event", "caught_up"}:
                        delay = 0.1
            except Rejected as error:
                if transport is not None:
                    transport.close()
                detail = error.refusal or error.fault or {}
                if detail.get("retryable") is not True:
                    self._publish({"type": "refused", "error": error})
                    return
                delay = self._backoff(error, delay)
            except CommandCapacity as error:
                delay = self._backoff(error, delay)
            except (OSError, ValueError) as error:
                if transport is not None:
                    transport.close()
                delay = self._backoff(error, delay)

    def _backoff(self, error, delay):
        if self._publish({"type": "disconnected", "error": error}):
            with self._condition:
                self._condition.wait_for(self._stopped.is_set, timeout=delay)
        return min(delay * 2, LIMITS.client_reconnect_backoff_max_seconds)

    def _valid_cursor(self, sequence: int) -> bool:
        if self._source is not None:
            return sequence > self._cursor
        return sequence == self._cursor + 1

    def _event(self, frame) -> Event:
        event = frame.get("event")
        if (
            not isinstance(event, dict)
            or event.get("run") != self._client.run
            or type(event.get("seq")) is not int
            or not self._valid_cursor(event["seq"])
            or not isinstance(event.get("kind"), str)
            or not isinstance(event.get("payload"), dict)
        ):
            raise ConnectionError(f"Discontinuous or invalid journal after #{self._cursor}")
        if self._source is not None and (
            event["kind"] not in {"source.registered", "source.fact"}
            or event["payload"].get("source") != self._source[0]
        ):
            raise ConnectionError("Source subscription exceeded its authenticated scope")
        return event


def _infer_transport(provider: str | None, explicit: str | None = None):
    from .model_capabilities import TransportKind

    if explicit:
        try:
            return TransportKind(str(explicit))
        except ValueError:
            pass
    return {
        "inkling-2-mini": TransportKind.SHOAL_STEP_V3,
        "synth": TransportKind.SHOAL_STEP_V3,
        "chatgpt-subscription": TransportKind.CHATGPT_CODEX_RESPONSES,
        "codex": TransportKind.CHATGPT_CODEX_RESPONSES,
        "openai": TransportKind.OPENAI_RESPONSES,
        "openai-responses": TransportKind.OPENAI_RESPONSES,
        "openai-chat": TransportKind.OPENAI_CHAT_COMPLETIONS,
    }.get((provider or "").strip().lower(), TransportKind.CUSTOM)


def _session_role_label(role: str) -> str:
    return {
        "core": "Core",
        "side": "Side",
        "advisor": "Advisor",
        "manager": "Manager",
        "visualizer": "Visualizer",
    }.get(role, role)


def _parse_catalog_efforts(raw) -> tuple | None:
    from .model_catalog import ReasoningEffort as CatalogEffort

    if not raw:
        return None
    parsed = []
    for item in raw:
        try:
            parsed.append(item if isinstance(item, CatalogEffort) else CatalogEffort(str(item).strip().lower()))
        except ValueError:
            continue
    return tuple(parsed) if parsed else None


def _parse_service_tiers(raw) -> tuple | None:
    from .model_catalog import ServiceTier

    if not raw:
        return None
    parsed = []
    for item in raw:
        try:
            parsed.append(item if isinstance(item, ServiceTier) else ServiceTier(str(item).strip().lower()))
        except ValueError:
            continue
    return tuple(parsed) if parsed else None


def _session_catalog_entry(
    provider: str,
    model_id: str,
    *,
    is_default: bool,
    grant_scope: str,
    fallback_efforts,
    fallback_tiers,
    dispatch_refusal: tuple[str, str] | None = None,
):
    from dataclasses import replace

    from .model_capabilities import documented_capability, documented_catalog_entry
    from .model_catalog import (
        AvailabilityReason,
        CatalogOrigin,
        CommercialMetadata,
        EffortSupport,
        FeatureSupport,
        FundingSource,
        Modality,
        ModalitySupport,
        ModelCatalogEntry,
        ModelIdentity,
        ModelLifecycle,
        ModelLimits,
        PickerVisibility,
        ServiceTier,
        ServiceTierSupport,
        SupportState,
    )

    if documented_capability(model_id) is not None:
        entry = documented_catalog_entry(model_id)
        if entry.identity.provider_id != provider:
            entry = replace(
                entry,
                identity=ModelIdentity(
                    provider_id=provider,
                    model_id=model_id,
                    snapshot_id=entry.identity.snapshot_id,
                ),
            )
        if (
            is_default
            and not entry.visibility.default
            and entry.visibility.lifecycle is not ModelLifecycle.SHUT_DOWN
        ):
            entry = replace(entry, visibility=replace(entry.visibility, default=True))
        if entry.efforts.supported is None and fallback_efforts:
            entry = replace(
                entry,
                efforts=EffortSupport(
                    supported=fallback_efforts,
                    default=entry.efforts.default or fallback_efforts[0],
                    rejected=entry.efforts.rejected,
                ),
            )
    else:
        tiers = fallback_tiers or (ServiceTier.STANDARD,)
        efforts = EffortSupport(
            supported=fallback_efforts,
            default=fallback_efforts[0] if fallback_efforts else None,
        )
        funding = (
            FundingSource.CHATGPT_SUBSCRIPTION
            if provider in ("chatgpt-subscription", "codex")
            else FundingSource.SYNTH_ALLOWANCE
        )
        entry = ModelCatalogEntry(
            identity=ModelIdentity(provider_id=provider, model_id=model_id),
            display_name=model_id,
            description=None,
            visibility=PickerVisibility(hidden=False, default=is_default, lifecycle=ModelLifecycle.ACTIVE),
            efforts=efforts,
            service_tiers=ServiceTierSupport(supported=tiers, default=tiers[0]),
            modalities=ModalitySupport(inputs=(Modality.TEXT,), outputs=(Modality.TEXT,)),
            features=FeatureSupport(streaming=SupportState.SUPPORTED, tool_calling=SupportState.SUPPORTED),
            limits=ModelLimits(),
            commercial=CommercialMetadata(funding_source=funding),
        )
    if dispatch_refusal is not None:
        code, reason = dispatch_refusal
        availability = (
            AvailabilityReason.SHUT_DOWN if code == "model_not_shut_down"
            else AvailabilityReason.UNAVAILABLE
        )
        return entry.with_runtime_authorization(
            authorized=False, availability=availability, origin=CatalogOrigin.LIVE,
            reason_detail=reason,
        )
    return entry.with_runtime_authorization(
        authorized=True, availability=AvailabilityReason.AVAILABLE, origin=CatalogOrigin.LIVE,
        grant_scope=grant_scope,
    )


def build_session_model_picker(client, *, snapshot: dict | None = None):
    """Build a session-scoped `UnifiedModelPicker` from live targets, provider, and transport."""
    from .core_eligibility import projected_core_refusal
    from .model_capabilities import (
        AdapterSupport,
        RoleModelPermissions,
        documented_capability,
    )
    from .model_catalog import (
        CatalogFreshness,
        CatalogOrigin,
        CatalogScope,
        Modality,
        ModelListResponse,
        ReasoningEffort as CatalogEffort,
        ServiceTier,
        SupportState,
    )
    from .model_ui import PickerError, PickerRoleKind, RoleRouteConfig, UnifiedModelPicker
    from .subscriptions import tier_label

    if snapshot is None:
        raw_snapshot = client.send("snapshot") if callable(getattr(client, "send", None)) else {}
        snapshot = raw_snapshot if isinstance(raw_snapshot, dict) else {}
    profile = snapshot.get("profile") if isinstance(snapshot.get("profile"), dict) else {}
    raw_targets = [
        row
        for row in (snapshot.get("model_targets") or ())
        if isinstance(row, dict) and row.get("role")
    ]
    if not raw_targets:
        core_provider = profile.get("core") or "inkling-2-mini"
        raw_targets = [{"role": "core", "provider": core_provider, "model": None}]

    seen_roles: set[str] = set()
    targets: list[dict] = []
    for row in raw_targets:
        role = str(row["role"])
        if role not in seen_roles:
            seen_roles.add(role)
            targets.append(row)

    history = snapshot.get("history") if isinstance(snapshot.get("history"), dict) else None
    run_id = str(getattr(client, "run", "local") or "local")
    workspace_id = str(snapshot.get("workspace") or getattr(client, "state", "local"))
    default_codex_efforts = (CatalogEffort.LOW, CatalogEffort.MEDIUM, CatalogEffort.HIGH)

    routes: list[RoleRouteConfig] = []
    target_meta: list[tuple[dict, str, tuple | None, tuple]] = []
    for row in targets:
        role = str(row["role"])
        provider = str(row.get("provider") or profile.get(role) or "inkling-2-mini")
        model_id = str(row["model"]) if row.get("model") else None
        transport = _infer_transport(provider, row.get("transport"))
        doc = documented_capability(model_id) if model_id else None

        efforts = _parse_catalog_efforts(row.get("supported_efforts"))
        if efforts is None and doc is not None:
            efforts = doc.harness_picker_efforts or doc.documented_efforts
        if efforts is None and (row.get("effort") is not None or provider in ("chatgpt-subscription", "codex")):
            efforts = default_codex_efforts

        tiers = _parse_service_tiers(row.get("supported_tiers"))
        if tiers is None and doc is not None and doc.harness_tiers:
            tiers = doc.harness_tiers
        if tiers is None:
            tiers = (ServiceTier.STANDARD, ServiceTier.FAST)

        raw_cache = row.get("cache_preserving_effort_change")
        try:
            cache_safe = (
                raw_cache
                if isinstance(raw_cache, SupportState)
                else (SupportState(str(raw_cache)) if raw_cache is not None else SupportState.UNKNOWN)
            )
        except ValueError:
            cache_safe = SupportState.UNKNOWN

        if "has_history" in row:
            has_history = bool(row["has_history"])
        elif history is not None:
            has_history = bool(history.get("cursor") or history.get("transcript"))
        elif "cursor" in snapshot:
            has_history = bool(snapshot["cursor"])
        else:
            has_history = bool(model_id)

        adapter = AdapterSupport(
            transport=transport,
            supported_efforts=efforts,
            supported_tiers=tiers,
            supported_modalities=(Modality.TEXT,),
            streaming=SupportState.SUPPORTED,
            tool_calling=SupportState.SUPPORTED,
            cache_preserving_effort_change=cache_safe,
        )
        routes.append(
            RoleRouteConfig(
                role=role,
                role_kind=PickerRoleKind.CORE if role == "core" else PickerRoleKind.SIDE_AGENT,
                target_label=_session_role_label(role),
                harness="synth-core" if role == "core" else f"synth-side-{role}",
                transport=transport,
                adapter_support=adapter,
                role_permissions=RoleModelPermissions(role=role),
                has_history=has_history,
            )
        )
        target_meta.append((row, provider, efforts, tiers))

    picker = UnifiedModelPicker(routes)
    observed_at = datetime.now(UTC).isoformat()
    for row, provider, efforts, tiers in target_meta:
        role = str(row["role"])
        model_id = str(row["model"]) if row.get("model") else None
        candidates: list[str] = []
        if model_id:
            candidates.append(model_id)
        for extra in row.get("supported_model_ids") or ():
            extra_id = str(extra)
            if extra_id and extra_id not in candidates:
                candidates.append(extra_id)
        if not candidates:
            continue
        grant_scope = f"session:{run_id}"
        refusal = projected_core_refusal(row)
        check = row.get("dispatch_refusal")
        if refusal is None and role == "core" and isinstance(check, str):
            refusal = (check, "Model unavailable")
        entries = tuple(
            _session_catalog_entry(
                provider,
                mid,
                is_default=(mid == model_id),
                grant_scope=grant_scope,
                fallback_efforts=efforts,
                fallback_tiers=tiers,
                dispatch_refusal=refusal if mid == model_id else None,
            )
            for mid in candidates
        )
        target_revision = hashlib.sha256(
            json.dumps(row, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        catalog = ModelListResponse(
            scope=CatalogScope(
                provider=provider,
                account=str(row.get("account_id") or run_id),
                workspace=workspace_id,
                session=run_id,
                role=role,
            ),
            revision=f"session-{run_id}-{role}-{target_revision}",
            freshness=CatalogFreshness.FRESH,
            origin=CatalogOrigin.LIVE,
            models=entries,
            total_count=len(entries),
            observed_at=observed_at,
        )
        picker.apply_catalog(role, catalog)
        if model_id and refusal is not None:
            picker.observe_unavailable_target(
                role,
                model_id=model_id,
                effort=row.get("effort"),
                service_tier=tier_label(row.get("service_tier"), {}),
            )
        elif model_id:
            try:
                picker.select(
                    role,
                    provider_id=provider,
                    model_id=model_id,
                    effort=row.get("effort"),
                    service_tier=tier_label(row.get("service_tier"), {}),
                )
            except PickerError:
                try:
                    picker.select(role, provider_id=provider, model_id=model_id)
                except PickerError:
                    pass
    return picker


def bound_workspace(client: Client) -> Path:
    """Resolve the journal's workspace through the owning daemon."""
    return Path(client.send("describe")["target"])


class DesktopPanelClient(Client):
    """Keep the Mac panel grant scoped to this owner pipe, including reconnects."""

    def send(self, op, **fields):
        if op == "submit_input" and fields.get("target") == "core" and self.viewer is None:
            from .view import desktop_panels_enabled

            self._connection()
            if "mac_panel_host" in self.capabilities and self.run.startswith("code-"):
                super().send("mac_panel_host", enabled=desktop_panels_enabled(self.state, self.run))
        return super().send(op, **fields)
