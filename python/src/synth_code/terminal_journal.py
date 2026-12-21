"""Apply committed journal events and maintain the state derived from it."""

from __future__ import annotations

import sqlite3
import subprocess
from bisect import bisect_left
from concurrent.futures import Future
from typing import Any

from .agent_panels import AgentPanelView
from .client import Client
from .history_wire import owner_steer_record, steering_receipt
from .live_turns import LiveTurns
from .model_picker import model_binding
from .protocol import Event
from .render_types import PanelState
from .renderer_events import EventKind, RenderEvent, render_event
from .research_events import research_event
from .side_panel import profile_side_agents
from .turn_status import JournalConnection
from .view import InputHistory
from .wire import FrameType, WireRefusal, decode_frame, history_rows

__all__ = ["JOURNAL_ERRORS", "TerminalJournal"]

JOURNAL_ERRORS = (OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired)


class TerminalJournal:
    def __init__(
        self,
        client: Client,
        input_history: InputHistory,
        live: LiveTurns,
        panels: AgentPanelView,
        subscription,
    ) -> None:
        self.client = client
        self.input_history = input_history
        self.live = live
        self.panels = panels
        self.subscription = subscription
        self.connection_status = ""
        self.connection = JournalConnection.CONNECTING
        self.live_revision = 0
        self.cursor = 0
        self.history_at: int | None = None
        self.history_before: int | None = None
        self.inspected_event: Event | None = None
        self.earlier_history: Future | None = None
        self._activity_revision = 0
        self._activity_read: tuple[int, Future] | None = None
        self._activity_shown: int | None = None
        self.event_request: tuple[int, Future] | None = None
        self.timeline: list[RenderEvent] = []
        self.workflow: dict[str, Any] | None = None
        self.profile: dict[str, Any] = {}
        self.profile_revision: str | None = None
        self.models: dict[tuple[str, str], dict[str, Any]] = {}
        self.service_tiers: dict[tuple[str, str, str], str] = {}
        self.notification_floor: int | None = None
        # Persistent delivery-gap count for the footer status (`gaps N`).
        # One disconnect/resync episode counts once; backoff retries while
        # already down do not inflate it. `last_gap_after` is the durable
        # cursor before the latest gap, shown with the resyncing status.
        self.delivery_gaps = 0
        self.last_gap_after: int | None = None

    def update(self, status: str, steering_operation: tuple[str, str] | str | None, surface_listener=lambda _: None) -> tuple[str, str]:
        for raw in self.subscription.drain():
            decoded = decode_frame(raw)
            if isinstance(decoded, WireRefusal):
                status = self._refuse(decoded)
                continue
            frame = decoded.body
            surface_listener(frame)
            kind = decoded.type
            if kind in (FrameType.DISCONNECTED, FrameType.REFUSED, FrameType.RESYNCING):
                if not self.connection.reconnecting:
                    self.delivery_gaps += 1
                    gap_after = frame.get("gap_after")
                    self.last_gap_after = (
                        gap_after
                        if type(gap_after) is int and gap_after >= 0
                        else self.cursor
                    )
                self.connection = (
                    JournalConnection.RESYNCING
                    if kind is FrameType.RESYNCING
                    else JournalConnection.DISCONNECTED
                )
                self.connection_status = (
                    (
                        "Resyncing journal…"
                        if self.last_gap_after is None
                        else f"Resyncing journal… · gap after #{self.last_gap_after}"
                    )
                    if kind is FrameType.RESYNCING
                    else f"Read journal after #{self.cursor} · {frame['error']}"
                )
                self.live.reset_live()
                self.live_revision += 1
            elif kind is FrameType.HISTORY:
                history = frame["history"]
                status = self._seed(history, frame["state"], status, steering_operation)
                if self.client.viewer is None:
                    self.notification_floor = self.cursor
            elif kind is FrameType.CAUGHT_UP:
                self.connection = JournalConnection.LIVE
                self.connection_status = ""
                if self.client.viewer is None and self.notification_floor is None:
                    self.notification_floor = self.cursor
            elif kind is FrameType.LIVE:
                try:
                    self.live.observe_live(frame["frame"], self.cursor)
                    self.panels.observe_live(frame["frame"])
                except (KeyError, TypeError, ValueError) as error:
                    self.live.reset_live()
                    self.connection_status = f"Live transcript after #{self.cursor} · {error}"
                self.live_revision += 1
            elif kind is FrameType.EVENT:
                if frame["event"]["seq"] <= self.cursor:
                    # A replay after a resync re-sends events already applied; applying
                    # one again would duplicate its transcript rows.
                    continue
                status = self._observe(frame["event"], status, steering_operation)
        return status, self.connection_status

    def refresh_activity(self, submit) -> None:
        """Read a committed next deadline after a wake. Never predict it from cadence."""
        visible = (
            self.panels.group == "side" and self.panels.detail
            and self.client.viewer is None and self.connection is JournalConnection.LIVE
        )
        if not visible:
            self._activity_shown = None
            if self._activity_read is not None:
                # Invalidate the in-flight result without issuing a second concurrent read.
                revision, request = self._activity_read
                if request.done():
                    self._activity_read = None
                elif revision >= 0:
                    self._activity_read = -1, request
            return
        if self._activity_read is not None:
            revision, request = self._activity_read
            if not request.done():
                return
            self._activity_read = None
            if revision == self._activity_revision:
                self._activity_shown = revision
                try:
                    cursor, automation = request.result()
                except JOURNAL_ERRORS as error:
                    self.connection_status = f"Read agent activity · {error}"
                    return
                if cursor >= revision and automation is not None:
                    self.panels.restore_automation(automation, [])
                    self.live_revision += 1
        if self._activity_shown != self._activity_revision:
            self._activity_read = self._activity_revision, submit(self._read_activity)

    def _read_activity(self):
        state = self.client.send("owner_view")
        return state["cursor"], state.get("automation")

    def _refuse(self, refusal: WireRefusal) -> str:
        """Show a refused frame as a timeline row; the stream continues past it."""
        if refusal.type is FrameType.LIVE:
            self.live.reset_live()
            self.live_revision += 1
            self.connection_status = f"Live transcript after #{self.cursor} · {refusal.label}"
            return self.connection_status
        sequence = refusal.sequence if refusal.sequence is not None else self.cursor
        self.cursor = max(self.cursor, sequence)
        self.timeline.append(render_event({
            "seq": sequence,
            "kind": EventKind.WIRE_REFUSED.value,
            "turn": None,
            "payload": {
                "label": refusal.label,
                "fault": refusal.fault.value,
                "path": refusal.path,
                "event_kind": refusal.kind,
            },
        }))
        return refusal.label

    def _seed(self, history, state, status: str, steering_operation: tuple[str, str] | str | None) -> str:
        self.history_at = history["cursor"]
        self.history_before = history.get("before")
        seeded = history_rows(history, state)
        for refusal in seeded.refused:
            status = self._refuse(refusal)
        rows, blocks = seeded.events, seeded.blocks
        open_tools = []
        tool_clocks = state.get("open_tool_clocks") or {}
        for sequence in sorted(rows.keys() | blocks.keys()):
            event, block = rows.get(sequence), blocks.get(sequence)
            change = {"cursor": sequence, "display": True, "upsert": block}
            if event is not None:
                if block is not None:
                    event = {**event, "history_change": change}
            else:
                # An active tool can outlive the initial display page.
                event = {
                    "seq": sequence, "kind": "tool.started", "turn": block.get("turn"),
                    "payload": {**block, "kind": block.get("tool_kind")},
                    "run": history["run"], "cause": 0, "history_change": change,
                    "at": tool_clocks.get(str(sequence)),
                }
            decoded = decode_frame({"type": FrameType.EVENT.value, "event": event})
            if isinstance(decoded, WireRefusal):
                status = self._refuse(decoded)
            elif rows.get(sequence) is not None:
                status = self._observe(event, status, steering_operation)
            else:
                typed = render_event(event)
                self.timeline.append(typed)
                if block.get("finish") is None:
                    self.live.observe(typed)
                    open_tools.append(event)
        self.cursor = history["cursor"]
        if state["profile"] is not None:
            self.profile = state["profile"]
        self.panels.restore_snapshot(
            self.profile, state.get("side_activity") or [], nodes=tuple(state.get("nodes") or ())
        )
        earlier = state.get("earlier", ())
        for page in earlier:
            self.prepend_history((page, {}))
        # Pages arrive newest first. Retain only delivered messages by sequence.
        messages = {
            event["seq"]: event for page in (*earlier, history) for event in page["rows"]
            if isinstance(event, dict) and event.get("kind") == "agent.message"
            and type(event.get("seq")) is int
            and isinstance(event.get("payload"), dict)
        }
        if messages:
            self.panels.restore_handoffs([messages[seq] for seq in sorted(messages)])
        if state.get("automation") is not None:
            self.panels.restore_automation(state["automation"], history["rows"])
        self._activity_revision = self.cursor
        for event in open_tools:
            self.panels.observe(event)
        for target in state["model_targets"]:
            role, provider, model = target["role"], target["provider"], target["model"]
            existing = self.models.get((role, provider))
            if (
                "effort" not in target
                and existing is not None
                and existing.get("effort") is not None
            ):
                target = {**target, "effort": existing["effort"]}
            self.models[role, provider] = target
            if tier := target.get("service_tier"):
                self.service_tiers[role, provider, model] = tier
        return status

    def _observe(self, event: Event, status: str, steering_operation: tuple[str, str] | str | None) -> str:
        if (event.get("kind") in {"companion.changed", "advisor.question"} and self.client.viewer is None
                and self.notification_floor is not None and event["seq"] > self.notification_floor
                and "side_angel_v1" in getattr(self.client, "capabilities", ())):
            try:
                from .companion.terminal import alert
                status = alert(self.client) or status
            except (ImportError, ValueError, OSError, KeyError, EOFError, RuntimeError):
                pass  # The owner can inspect the queued decision after recovery.
        typed = render_event(event)
        self.cursor = typed.sequence
        kind, payload = typed.kind, event["payload"]
        if (
            kind in {EventKind.NOTIFICATION_REQUESTED, EventKind.CORE_NOTIFICATION_REQUESTED}
            and self.notification_floor is not None
            and self.cursor > self.notification_floor
        ):
            try:
                receipt = self.client.send("acknowledge", notice=self.cursor)
            except JOURNAL_ERRORS as error:
                status = f"Acknowledge notification #{self.cursor} · {error}"
            else:
                if receipt["first"] and payload.get("summary") is not None:
                    status = payload["summary"]
        self.timeline.append(typed)
        self.input_history.observe(event)
        typed_monitor = kind == EventKind.AGENT_PANEL_REQUESTED and payload["panel"] == "monitor"
        if typed_monitor:
            workflow = payload["status"]
            self.workflow = (
                {**workflow, "updated_at": event.get("at"), "seq": self.cursor}
                if workflow is not None
                else None
            )
        self.live.observe(typed)
        self.panels.observe(event)
        if event["kind"].startswith(("wake.", "monitor.", "agent_wakes.", "agent.profile.", "machine.")):
            self._activity_revision = self.cursor
        if self.workflow is not None and "watch" in self.workflow:
            if typed_monitor:
                durable_states = {
                    "Queued": PanelState.QUEUED,
                    "Running": PanelState.RUNNING,
                    "Done": PanelState.DONE,
                    "Failed": PanelState.BLOCKED,
                    "Cancelled": PanelState.STOPPED,
                    "Blocked": PanelState.BLOCKED,
                }
                agents = {}
                for node in self.workflow["watch"]:
                    agent = self.panels.agents.get(node)
                    agents[node] = (
                        durable_states.get(agent.state, PanelState.UNKNOWN)
                        if agent else PanelState.QUEUED
                    )
                self.workflow["agents"] = agents
            else:
                self._observe_monitor_node(typed)
        key = (event.get("turn"), payload.get("operation"))
        matches_steering = (
            key == steering_operation if isinstance(steering_operation, tuple)
            else payload.get("operation") == steering_operation and steering_operation is not None
        )
        if matches_steering:
            if (
                kind is EventKind.INPUT_STEER_STEP_INCLUDED
                and owner_steer_record(event) is not None
            ):
                status = "Steering · awaiting provider receipt"
            elif event["kind"] == "core.steer.receipt" and steering_receipt(event):
                status = "Steering · " + payload["outcome"]
            elif (
                kind in {
                    EventKind.INPUT_STEERED, EventKind.INPUT_NOT_DELIVERED,
                    EventKind.INPUT_QUARANTINED, EventKind.INPUT_WITHDRAWN,
                }
                and (record := owner_steer_record(event)) is not None
            ):
                status = "Steering · " + record.status.value.replace("_", " ")
        if kind == EventKind.CORE_PROFILE_ACTIVE:
            self.profile = payload["config"]
            self.profile_revision = payload["revision"]
        elif kind == EventKind.CORE_MODEL_CHANGED:
            self.models[payload["role"], payload["provider"]] = payload
        elif kind == EventKind.CORE_SERVICE_TIER_CHANGED:
            binding = payload["role"], payload["provider"], payload["model"]
            self.service_tiers[binding] = payload["service_tier"]
        elif kind == EventKind.CONFIG_CHANGED:
            self._configuration_changed(payload)
        return status

    def _observe_monitor_node(self, event: RenderEvent) -> None:
        if event.kind not in {EventKind.NODE_STATUS, EventKind.NODE_CLOSED} or event.node is None:
            return
        agents = self.workflow["agents"]
        if event.node.name in agents:
            agents[event.node.name] = event.node.phase.monitor

    def model_bindings(self, capabilities) -> tuple[str, str]:
        if not self.profile:
            return "", ""
        core, side = self.profile["core"], self.profile.get("side")
        return (
            model_binding("core", core, self.models, self.service_tiers, capabilities),
            model_binding("side", side, self.models, self.service_tiers, capabilities)
            if side is not None
            else "",
        )

    def side_model_bindings(self) -> dict[str, str]:
        if not self.profile or not (provider := self.profile.get("side")):
            return {}
        roles = {"side": "side"}
        roles.update({key: name for name, key in profile_side_agents(self.profile).items()})
        return {
            key: model_binding(
                role if (role, provider) in self.models else key,
                provider, self.models, self.service_tiers, {},
            )
            for key, role in roles.items()
        }

    def _configuration_changed(self, change) -> None:
        scope, value = change["scope"], change["to"]
        match change["field"]:
            case "profile":
                self.profile = value["config"]
                self.profile_revision = value["revision"]
            case "model":
                self.models[scope["role"], scope["provider"]] = value
            case "service_tier":
                self.service_tiers[scope["role"], scope["provider"], scope["model"]] = value

    def request_earlier(self, submit) -> None:
        if self.earlier_history is None and self.history_before is not None:
            self.earlier_history = submit(
                self.client.history_page, at=self.history_at, before=self.history_before
            )

    @staticmethod
    def research_link(event: Event | RenderEvent, link: str) -> int:
        target = research_event(event)["payload"].get(link)
        if type(target) is not int or not 0 < target < event["seq"]:
            raise ValueError(f"Event #{event['seq']} has no {link} link")
        return target

    def inspect(self, sequence: int, submit) -> Event | RenderEvent | None:
        if not 0 < sequence <= self.cursor:
            return None
        event = self.event(sequence)
        if event is None and self.event_request is None:
            self.event_request = sequence, submit(self.client.event, sequence)
        return event

    def apply_history_requests(self, status: str, selected: int) -> tuple[bool, str, int]:
        history_inserted = False
        if self.earlier_history is not None and self.earlier_history.done():
            try:
                self.prepend_history(self.earlier_history.result())
                history_inserted = True
            except JOURNAL_ERRORS as error:
                status = f"Read earlier transcript · {error}"
            self.earlier_history = None
        if self.event_request is not None and self.event_request[1].done():
            sequence, future = self.event_request
            self.event_request = None
            if sequence == selected:
                try:
                    self.inspected_event = future.result()
                except JOURNAL_ERRORS as error:
                    status = f"Read event #{sequence} · {error}"
                    selected = 0
        return history_inserted, status, selected

    def prepend_history(self, page) -> None:
        history, _state = page
        if history["cursor"] != self.history_at:
            raise ValueError("Earlier transcript page changed history cursor")
        self.history_before = history.get("before")
        existing = {event.sequence for event in self.timeline}
        blocks = {block["seq"]: block for block in history["transcript"]}
        older = []
        for event in history["rows"]:
            sequence = event["seq"]
            if sequence in existing:
                continue
            if block := blocks.get(sequence):
                event = {**event, "history_change": {
                    "cursor": sequence, "display": True, "upsert": block,
                }}
            older.append(render_event(event))
        if older:
            self.timeline[:] = sorted((*older, *self.timeline), key=lambda event: event.sequence)
            self.input_history.prepend(older)

    def event(self, sequence: int) -> Event | RenderEvent | None:
        if self.inspected_event is not None and self.inspected_event["seq"] == sequence:
            return self.inspected_event
        index = bisect_left(self.timeline, sequence, key=lambda event: event.sequence)
        if index < len(self.timeline) and self.timeline[index].sequence == sequence:
            return self.timeline[index]
        return None
