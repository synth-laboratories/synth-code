"""Apply committed journal events and maintain the state derived from it."""

from __future__ import annotations

import sqlite3
import subprocess
from bisect import bisect_left
from concurrent.futures import Future
from typing import Any

from .agent_panels import AgentPanelView
from .client import Client
from .history_wire import steering_receipt
from .live_turns import LiveTurns
from .model_picker import model_binding
from .protocol import Event
from .research_events import research_event
from .view import InputHistory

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
        self.live_revision = 0
        self.cursor = 0
        self.history_at: int | None = None
        self.history_before: int | None = None
        self.inspected_event: Event | None = None
        self.earlier_history: Future | None = None
        self.event_request: tuple[int, Future] | None = None
        self.timeline: list[Event] = []
        self.workflow: dict[str, Any] | None = None
        self.profile: dict[str, Any] = {}
        self.profile_revision: str | None = None
        self.models: dict[tuple[str, str], dict[str, Any]] = {}
        self.service_tiers: dict[tuple[str, str, str], str] = {}
        self.notification_floor: int | None = None

    def update(self, status: str, steering_operation: str | None, surface_listener=lambda _: None) -> tuple[str, str]:
        for frame in self.subscription.drain():
            surface_listener(frame)
            kind = frame["type"]
            if kind in {"disconnected", "refused", "resyncing"}:
                self.connection_status = (
                    "Resyncing journal…"
                    if kind == "resyncing"
                    else f"Read journal after #{self.cursor} · {frame['error']}"
                )
                self.live.reset_live()
                self.live_revision += 1
            elif kind == "history":
                history = frame["history"]
                status = self._seed(history, frame["state"], status, steering_operation)
                if self.client.viewer is None:
                    self.notification_floor = self.cursor
            elif kind == "caught_up":
                self.connection_status = ""
                if self.client.viewer is None and self.notification_floor is None:
                    self.notification_floor = self.cursor
            elif kind == "live":
                try:
                    self.live.observe_live(frame["frame"], self.cursor)
                    self.panels.observe_live(frame["frame"])
                except (KeyError, TypeError, ValueError) as error:
                    self.live.reset_live()
                    self.connection_status = f"Live transcript after #{self.cursor} · {error}"
                self.live_revision += 1
            elif kind == "event":
                status = self._observe(frame["event"], status, steering_operation)
        return status, self.connection_status

    def _seed(self, history, state, status: str, steering_operation: str | None) -> str:
        self.history_at = history["cursor"]
        self.history_before = history.get("before")
        rows = {event["seq"]: event for event in history["rows"]}
        rows.update((event["seq"], event) for event in history["active_turns"])
        rows.update((event["seq"], event) for event in history["approvals"])
        if (workflow := state["workflow_event"]) is not None:
            rows[workflow["seq"]] = workflow
        blocks = {block["seq"]: block for block in history["transcript"]}
        blocks.update((block["seq"], block) for block in history["open_tools"])
        for sequence in sorted(rows.keys() | blocks.keys()):
            event, block = rows.get(sequence), blocks.get(sequence)
            if event is not None:
                if block is not None:
                    event = {**event, "history_change": {
                        "cursor": sequence, "display": True, "upsert": block,
                    }}
                status = self._observe(event, status, steering_operation)
            else:
                # An active tool can outlive the initial display page.
                payload = {**block, "kind": block["tool_kind"]}
                event = {
                    "seq": sequence, "kind": "tool.started", "turn": block["turn"],
                    "payload": payload, "run": history["run"], "cause": 0,
                    "history_change": {"cursor": sequence, "display": True, "upsert": block},
                }
                self.timeline.append(event)
        self.cursor = history["cursor"]
        if state["profile"] is not None:
            self.profile = state["profile"]
        for target in state["model_targets"]:
            role, provider, model = target["role"], target["provider"], target["model"]
            self.models[role, provider] = target
            if tier := target.get("service_tier"):
                self.service_tiers[role, provider, model] = tier
        return status

    def _observe(self, event: Event, status: str, steering_operation: str | None) -> str:
        self.cursor = event["seq"]
        kind, payload = event["kind"], event["payload"]
        if (
            kind in {"notification.requested", "core.notification.requested"}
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
        self.timeline.append(event)
        self.input_history.observe(event)
        typed_monitor = kind == "agent.panel_requested" and payload["panel"] == "monitor"
        if typed_monitor:
            workflow = payload["status"]
            self.workflow = (
                {**workflow, "updated_at": event.get("at"), "seq": self.cursor}
                if workflow is not None
                else None
            )
        self.live.observe(event)
        self.panels.observe(event)
        if self.workflow is not None and "watch" in self.workflow:
            if typed_monitor:
                durable_states = {
                    "Queued": "queued", "Running": "running", "Done": "done",
                    "Failed": "blocked", "Cancelled": "stopped", "Blocked": "blocked",
                }
                agents = {}
                for node in self.workflow["watch"]:
                    agent = self.panels.agents.get(node)
                    agents[node] = durable_states.get(agent.state, "queued") if agent else "queued"
                self.workflow["agents"] = agents
            else:
                self._observe_monitor_node(event)
        if steering_receipt(event) and payload.get("operation") == steering_operation:
            status = "Steering · " + payload["outcome"]
        if kind == "core.profile.active":
            self.profile = payload["config"]
            self.profile_revision = payload["revision"]
        elif kind == "core.model.changed":
            self.models[payload["role"], payload["provider"]] = payload
        elif kind == "core.service_tier.changed":
            binding = payload["role"], payload["provider"], payload["model"]
            self.service_tiers[binding] = payload["service_tier"]
        elif kind == "config.changed":
            self._configuration_changed(payload)
        return status

    def _observe_monitor_node(self, event: Event) -> None:
        if event["kind"] not in {"node.status", "node.closed"}:
            return
        agents = self.workflow["agents"]
        payload = event["payload"]
        if payload["node"] in agents:
            agents[payload["node"]] = {
                "pending_init": "queued",
                "running": "running",
                "interrupted": "stopped",
                "completed": "done",
                "errored": "blocked",
                "shutdown": "stopped",
            }[payload["status"]]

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
    def research_link(event: Event, link: str) -> int:
        target = research_event(event)["payload"].get(link)
        if type(target) is not int or not 0 < target < event["seq"]:
            raise ValueError(f"Event #{event['seq']} has no {link} link")
        return target

    def inspect(self, sequence: int, submit) -> Event | None:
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
        existing = {event["seq"] for event in self.timeline}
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
            older.append(event)
        if older:
            self.timeline[:] = sorted((*older, *self.timeline), key=lambda event: event["seq"])
            self.input_history.prepend(older)

    def event(self, sequence: int) -> Event | None:
        if self.inspected_event is not None and self.inspected_event["seq"] == sequence:
            return self.inspected_event
        index = bisect_left(self.timeline, sequence, key=lambda event: event["seq"])
        if index < len(self.timeline) and self.timeline[index]["seq"] == sequence:
            return self.timeline[index]
        return None
