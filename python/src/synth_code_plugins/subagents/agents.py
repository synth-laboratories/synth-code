"""Keyboard navigation and journal-backed agent lists for the terminal."""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from rich.cells import cell_len
from synth_code.advice_words import advice_text
from synth_code.agent_incidents import SIGN_IN_NEEDED, AgentIncident, Incident
from synth_code.agent_labels import (
    HANDOFF_LABELS,
    NODE_LABELS,
    RECOVERY_KEY_WORDS,
    Cause,
    Handoff,
    ago_label,
    elapsed_label,
    public_role,
    wake_label,
)
from synth_code.agent_progress import AgentProgress
from synth_code.agent_stall import RESUMED as RESUMED_FACT
from synth_code.agent_stall import STALLED as STALLED_FACT
from synth_code.agent_stall import Stall
from synth_code.agent_state import AgentState
from synth_code.automation_view import AutomationsView
from synth_code.labels import code_label, known_refusal
from synth_code.limits import LIMITS
from synth_code.render_types import Attention
from synth_code.renderer_events import DelegationRefusal
from synth_code.side_panel import ADVISOR_AGENT, handoff_lines, profile_side_agents
from synth_code.side_quiet import is_quiet_acknowledgement
from synth_code.subscriptions import tier_label
from synth_code.terminal_automations import (
    AutomationControlOutcome,
    AutomationsPane,
    DrawerGroup,
    SendControl,
    ThreeGroupDrawerState,
    render_three_group_drawer,
)
from synth_code.view import fit_cells
from synth_code.wire import SideTurnPhase

from .agent_rows import AgentRow, Standing, first_line, refusal_lines, render, standing_of
from .member_waits import (
    ACTIVE,
    APPROVAL_NEEDED,
    DENIED_FACT,
    STALLED,
    LostLink,
    MemberWaits,
    member_summary,
    reported_words,
    settled_words,
    stopped_by,
    tool_words,
)
from .panels import SidePanels
from .playbook_view import PlaybookView
from .source import delegation_capacity, format_next_scheduled, normalize_monitor_scope
from .turn_end import PHASE_STATES, ended_state, restored_state

_MILLISECOND = timedelta(milliseconds=1)
_INCIDENTS = {
    Incident.UNAVAILABLE: Standing.UNAVAILABLE,
    Incident.BLOCKED: Standing.BLOCKED,
    Incident.DECLINED: Standing.DECLINED,
    Incident.LATE: Standing.LATE,
    Incident.STALLED: Standing.STALLED,
}
_RECENT_GRADES = 3
# The profile agent the configured advisor row (the profile's `side`) reads its playbook as.
ADVISOR_PLAYBOOK = ADVISOR_AGENT

_FAILED = frozenset({"Failed", "Refused", "Blocked", "Timed out", "Budget exceeded", "Status unavailable"})
# The states a snapshot reports for a node (`src/topology.rs`, `NodePhase`).
_NODE_STATES = frozenset({"open", "complete", "cancelled", "failed"})
_TOOL_STATES = {
    "running": "Running",
    "completed": "Ran",
    "failed": "Failed",
    "declined": "Declined",
    "cancelled": "Cancelled",
}


def _wake_label(value: object) -> str:
    if isinstance(value, dict):
        value = value.get("reason") or value.get("label") or value.get("key") or value.get("kind")
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.split())[:96]
    if not cleaned:
        return ""
    if known := wake_label(cleaned):
        return known
    words = cleaned.removeprefix("signal:")
    # A raw event kind (`wake.fired`, `job.settled`) or key is not a reason: show nothing (qft39).
    if any(mark in words for mark in ".:_") or words.lower() == words and "-" in words:
        return ""
    return words


def _config_delegation_limit(config: dict) -> int | None:
    for key in ("agent_assignment_limit", "delegation_limit"):
        value = config.get(key)
        if type(value) is int and value >= 0:
            return value
    delegation = config.get("delegation")
    if isinstance(delegation, dict):
        for key in ("concurrent", "limit", "agent_assignment_limit"):
            value = delegation.get(key)
            if type(value) is int and value >= 0:
                return value
    return None


def _preview(text: str, width: int) -> str:
    normalized = " ".join(text.split())
    line = fit_cells(normalized, width)
    return (
        line if line == normalized or width <= 0 else fit_cells(line, width - 1) + "…"
    )


def _panel_title(label: str, width: int | None, *hints: str) -> str:
    for hint in hints:
        title = f"{label} · {hint}"
        if width is None or fit_cells(title, width) == title:
            return title
    return label if width is None else fit_cells(label, width)


_SHIPPED_SCOPES = frozenset({"", "Own"})
_SHIPPED_POLICY = frozenset({"Agent profile · v1", "Cadence · Off", "Waiting reviews · Default"})


def _clean_policy_rows(policy: Iterable[str]) -> list[str]:
    """The settings of a side agent worth reading: what is off, zero or as shipped is left out."""
    cleaned: list[str] = []
    scope = ""
    for row in policy:
        name, _, value = row.partition(" · ")
        if name == "Monitor access":
            scope = value.removesuffix(" monitors")
        elif name == "Owned monitors":
            counts = [count for count in value.split(" · ") if not count.startswith("0 ")]
            if counts or scope not in _SHIPPED_SCOPES:
                cleaned.append(" · ".join(filter(None, ("Monitors", scope, *counts))))
            scope = ""
        elif row not in _SHIPPED_POLICY and not row.endswith(" max · Default"):
            cleaned.append(row)
    if scope not in _SHIPPED_SCOPES:
        cleaned.append(f"Monitors · {scope}")
    return cleaned


def _model_line(data: dict) -> str:
    model = data.get("model")
    if not model:
        return ""
    # A null effort uses the model's own default, which has no name of its own.
    return " · ".join(filter(None, (model, data.get("effort"))))


@dataclass
class Agent:
    name: str
    group: str
    state: str
    goal: str = ""
    parent: str = ""
    result: str = ""
    finding: int = 0
    feedback: str = ""
    history: deque = field(default_factory=lambda: deque(maxlen=64))
    closed: bool = False
    activity: str = ""
    model: str = ""
    tier: str = ""
    opened_by_turn: str | None = None
    tool_id: str | None = None
    turn: str | None = None
    tool: tuple[str, tuple[str, ...]] | None = None
    active_tool: str | None = None
    tool_target: str = ""
    stopped_by: str = ""
    # The latest turn and, unless it completed or still runs, the state it ended in.
    last_turn: str | None = None
    ended: str = ""
    failure: str = ""
    """Why that turn failed or was refused, in the runtime's words."""
    denied: str = ""
    """The last thing the owner did not allow, until the agent gets something else done."""
    # The profile agent whose `agent.playbook` the detail view reads; `None` for subagents.
    playbook: str | None = None
    # False once the run's profile no longer enables this profile agent: F2 hides it.
    enabled: bool = True

    started_at: datetime | None = None
    elapsed_ms: int | None = None
    last_inference_at: str | None = None
    last_inference_summary: str = ""
    sign_in_required: bool = False
    skipped_unchanged: bool = False
    launch_disposition: str = "admitted"
    wake_reason: str = ""
    woken_by: str = ""
    """What started its last turn; `wake_reason` can name a wake that is only planned."""
    monitor_scope: str = ""
    next_scheduled: str = ""
    delegation_limit: int | None = None
    delegation_open: int | None = None
    # When the running turn began, when the agent last said something, and when it fell silent.
    turn_started_at: datetime | None = None
    said_at: datetime | None = None
    silent_since: datetime | None = None
    silent_reason: str = ""

    def finish_timing(self, at: str | None) -> None:
        if self.started_at is not None and at and self.elapsed_ms is None:
            elapsed = datetime.fromisoformat(at) - self.started_at
            if elapsed.days >= 0:
                self.elapsed_ms = elapsed // _MILLISECOND

    def restore_timing(self, started: str | None, finished: str | None) -> None:
        """Fill the clock a short history page lost. A time already seen live wins."""
        if self.started_at is None and started:
            self.started_at = datetime.fromisoformat(started)
        if finished:
            self.finish_timing(finished)

    def fell_silent(self, stall: Stall, at: str | None) -> None:
        self.silent_since = datetime.fromisoformat(at) - timedelta(milliseconds=stall.silent_ms) if at else None
        self.silent_reason = stall.cause

    def elapsed(self, now: datetime) -> str:
        """How long the task ran, or how long the running turn or the silence lasts so far."""
        if self.state == STALLED and self.silent_since is not None:
            return elapsed_label(max(0, (now - self.silent_since) // _MILLISECOND))
        if self.group == "subagents" and self.elapsed_ms is not None:
            return elapsed_label(self.elapsed_ms)
        began = self.started_at if self.group == "subagents" else self.turn_started_at
        if began is None or self.state not in ACTIVE:
            return ""
        return elapsed_label(max(0, (now - began) // _MILLISECOND))

    @property
    def standing(self) -> str:
        """Its state in the word a list shows: a member that only got a "no" is not done."""
        if self.state == "Done" and self.denied:
            return Standing.DENIED.value
        return Standing.STOPPED.value if self.state == "Cancelled" else self.state

    def doing(self) -> str:
        """What the agent does now, or the call it waits for the owner to answer."""
        if self.state == APPROVAL_NEEDED:
            return self.tool_target
        if self.state == STALLED:
            return self.silent_reason
        if self.state not in ACTIVE:
            return ""
        # The row says `Running` or `Stopping` already.
        said = "" if self.activity == "Stopping…" else self.activity.removeprefix("Running · ")
        return said or self.goal

    def end_tool(self) -> None:
        """The agent is over, so a call without an end of its own does not run any more."""
        if self.active_tool is not None:
            self.tool, self.active_tool, self.activity = (self.tool_target, ()), None, ""

    def said(self) -> str:
        """The first line of its last result, as the terminal reads it."""
        if not self.result:
            return ""
        from synth_code.conversation import markdown_text

        return first_line(markdown_text(self.result, LIMITS.transcript_width))

    def side_model(self, configured: str) -> str:
        if self.turn and self.state in ACTIVE and self.model:
            return self.model
        return configured or self.model


@dataclass
class AdvisorDelivery:
    seq: int
    text: str
    step: tuple[str, int] | None = None
    received: bool = False

    @property
    def label(self) -> str:
        return "Received by Core" if self.received else "Queued for Core"

    def observe_request(self, turn: str, step: int, inbox: Iterable[int]) -> None:
        if self.seq in inbox:
            self.step = (turn, step)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class AgentPanels:
    def __init__(self, seen, *, clock: Callable[[], datetime] = _utc_now):
        self.seen = seen
        self.clock = clock
        self.lifecycle = AgentState()
        self.progress = AgentProgress()
        self.waits, self.link = MemberWaits(), LostLink()
        # The turn whose card the person has before them.
        self.asking_turn: str | None = None
        self.drafting = False
        self.agents = {}
        self.turns = {}
        self.group = None
        self.selected = None
        self.focused = False
        self.detail = False
        self.offset = 0
        self.side_panels = SidePanels()
        self.advisor_grades: deque[str] = deque(maxlen=_RECENT_GRADES)
        self.advisor_delivery: AdvisorDelivery | None = None
        self.playbooks: dict[str, PlaybookView] = {}
        # Profile agent name -> row key, for the profile revision in force.
        self.profile_rows: dict[str, str] = {}
        # Rows a profile revision created (never `node.opened` agents or the advisor row).
        self.profile_keys: set[str] = set()
        self.advisor_waits_for_decision = False
        self.delegation_limit: int | None = None
        self.delegation_refused: bool = False
        self._refusal: DelegationRefusal | None = None
        # turn -> the subagents its latest `delegate_subagents` call asked for: (id, goal).
        self._requested: dict[str, tuple[tuple[str, str], ...]] = {}
        self.automations = AutomationsPane()
        self.drawer_state = ThreeGroupDrawerState()

    def restore_snapshot(
        self, profile: dict, activity: list[dict], *, nodes: tuple[dict, ...] = (), pauses: tuple[dict, ...] | None = None
    ) -> None:
        self._profile(profile)
        # A reconnect starts from a short history page. An older child may
        # have no lifecycle rows there. Preserve any richer live row we saw.
        for node in nodes:
            key = node.get("id")
            if not key or node.get("state") not in _NODE_STATES or key in self.profile_rows:
                continue
            child = self.agents.get(key)
            if child is None:
                child = Agent(key, "subagents", NODE_LABELS[node["state"]], node.get("assignment") or "",
                              public_role(node.get("parent")))
                self.agents[key] = child
            if child.group == "subagents" and node["state"] != "open" and not child.closed:
                child.state = NODE_LABELS[node["state"]]
                child.closed = True
                child.result = node.get("result") or child.result
        phases = {
            SideTurnPhase.RUNNING: "Running",
            SideTurnPhase.STOPPING: "Stopping",
            SideTurnPhase.AWAITING_APPROVAL: APPROVAL_NEEDED,
            **PHASE_STATES,
        }
        self.progress.restore(activity, pauses=pauses)
        restored = set()
        for row in activity:
            key = self.profile_rows.get(row["role"], row["role"])
            if key in restored:
                continue
            restored.add(key)
            agent = self.agents.get(key)
            if agent is None:
                continue
            if row.get("model"):
                agent.model = _model_line(row)
                agent.tier = tier_label(row.get("service_tier"), {"tier": "standard"})
            if wake := _wake_label(row.get("wake_reason")):
                agent.wake_reason = agent.woken_by = wake
            if scope := normalize_monitor_scope(row.get("monitor_scope") or row.get("monitors")):
                agent.monitor_scope = scope
            if next_at := format_next_scheduled(row.get("next_scheduled") or row.get("due_ms")):
                agent.next_scheduled = next_at
            if type(row.get("delegation_open")) is int and row["delegation_open"] >= 0:
                agent.delegation_open = row["delegation_open"]
            for lim_key in ("agent_assignment_limit", "delegation_limit"):
                if type(row.get(lim_key)) is int and row[lim_key] >= 0:
                    agent.delegation_limit = row[lim_key]
                    break
            if agent.group == "subagents":
                agent.restore_timing(row.get("started_at"), (row.get("progress") or {}).get("finished_at"))
                agent.feedback = self.progress.handoff_label(key) or agent.feedback
            if agent.closed:
                continue
            phase = SideTurnPhase(row["phase"])
            if agent.group == "subagents" and phases.get(phase) not in ACTIVE:
                continue
            if row["inference_at"] is not None:
                self._observe_inference(agent, row["inference_at"], row["inference_summary"])
            if phase is SideTurnPhase.COMPLETE:
                agent.state = "Failed" if agent.skipped_unchanged and agent.sign_in_required else self._ready_state(key)
                continue
            agent.state = self._running_state(key) if phase is SideTurnPhase.RUNNING else phases[phase]
            if agent.state == STALLED and (stall := (row.get("progress") or {}).get("stall")) is not None:
                agent.fell_silent(Stall.decode({**stall, "role": row["role"]}), stall["at"])
            if phase in PHASE_STATES:
                agent.state = restored_state(phase, row.get("progress") or {})
            # An older runtime's snapshot says only `cancelled`; an event already seen says why.
            if phase in PHASE_STATES and agent.last_turn == row["turn"] and agent.ended:
                agent.state = agent.ended
            agent.last_turn = row["turn"]
            if phase in {SideTurnPhase.RUNNING, SideTurnPhase.STOPPING, SideTurnPhase.AWAITING_APPROVAL}:
                agent.turn = row["turn"]
                self.turns[agent.turn] = key

    def refresh_totals(self, client, submit) -> bool:
        return self.group == "side" and self.detail and self.progress.totals.refresh(client, submit)

    def restore_automation(self, snapshot, events, arrived=()):
        # A cold history page can begin after the original profile event.
        # Replay only the lifecycle projection with the committed profile.
        for event in events:
            self.lifecycle.observe(event)
            self._recall_end(event)
        self.lifecycle.restore(snapshot)
        if not isinstance(snapshot, dict):
            return
        self.progress.restore((), snapshot, arrived=arrived)
        if (limit := _config_delegation_limit(snapshot)) is not None:
            self.delegation_limit = limit
        for policy in snapshot.get("policies") or ():
            if not isinstance(policy, dict):
                continue
            role = self.profile_rows.get(policy.get("role"), policy.get("role"))
            agent = self.agents.get(role)
            if agent is None:
                continue
            if scope := normalize_monitor_scope(policy.get("monitor_scope") or policy.get("monitors")):
                agent.monitor_scope = scope
            if (p_limit := _config_delegation_limit(policy)) is not None:
                agent.delegation_limit = p_limit
        for wake in snapshot.get("wakes") or ():
            if not isinstance(wake, dict):
                continue
            role = self.profile_rows.get(wake.get("role"), wake.get("role"))
            agent = self.agents.get(role)
            if agent is None:
                continue
            if next_at := format_next_scheduled(wake.get("next_scheduled") or wake.get("due_ms")):
                agent.next_scheduled = next_at
            if not agent.wake_reason and (reason := _wake_label(wake.get("reason") or wake.get("key"))):
                agent.wake_reason = reason

    def _recall_end(self, event) -> None:
        """Name the end of a turn the snapshot could only call cancelled."""
        if event["kind"] != "turn.finished" or event["payload"]["outcome"]["kind"] == "completed":
            return
        for agent in self.agents.values():
            if agent.group == "side" and agent.last_turn == event.get("turn") and agent.state in PHASE_STATES.values():
                agent.state = agent.ended = ended_state(event["payload"])

    def _side_roster(self):
        return (
            (key, agent) for key, agent in self.agents.items()
            if agent.group == "side" and agent.enabled and not agent.closed
        )

    def roster_rows(self, width: int) -> tuple:
        return tuple(self.row(key).heading(width) for key, _ in self._side_roster())

    def side_health(self) -> tuple[int, int, int]:
        """Enabled agents, those needing attention, and those waiting for sign-in."""
        total = blocked = signed_out = 0
        for key, agent in self._side_roster():
            total += 1
            held = self.progress.incidents.current(key)
            if held is not None and held.needs_owner:
                blocked += 1
                signed_out += int(held.cause is Cause.SIGNED_OUT)
            elif agent.state in _FAILED:
                blocked += 1
        return total, blocked, signed_out

    def side_summary(self) -> str:
        count = sum(1 for _ in self._side_roster())
        summary = f"{count} side agent" if count == 1 else f"{count} side agents"
        if stopped := self.progress.incidents.summary(
            (key, agent.name, agent.state if agent.state in _FAILED else "") for key, agent in self._side_roster()
        ):
            return f"{summary} · {stopped}"
        unread = [agent.name for key, agent in self.agents.items() if agent.group == "side" and self.unread(key)]
        if len(unread) == 1:
            return f"{summary} · {unread[0]} · new finding"
        if unread:
            return f"{summary} · {len(unread)} with findings"
        return summary

    @staticmethod
    def _observe_inference(agent: Agent, at: str, summary: str | None) -> None:
        # Streamed receipts carry the raw acknowledgement. Match the
        # restored activity summary without discarding the last real reply.
        if summary and is_quiet_acknowledgement(summary):
            summary = "quiet check"
        agent.last_inference_at = at
        agent.last_inference_summary = summary[:256] if summary is not None else ""

    def observe(self, event):
        self.lifecycle.observe(event)
        self.progress.observe(event)
        kind, data = event["kind"], event["payload"]
        turn = event.get("turn")
        for key, agent in self.agents.items():
            if agent.group == "subagents" and (label := self.progress.handoff_label(key)):
                agent.feedback = label
        if self.side_panels.observe(kind, data):
            return
        if (wait := self.waits.observe(kind, turn, data)) is not None:
            self._show_wait(*wait, denied=kind == DENIED_FACT)
        if kind in {STALLED_FACT, RESUMED_FACT} and turn and (stalled := self.turns.get(turn)) in self.agents:
            if kind == STALLED_FACT:
                self.agents[stalled].fell_silent(Stall.decode(data), event.get("at"))
            self._show_running(stalled, turn)
        if kind == "step.answered" and turn:
            self._note_requested(turn, data)
        if kind == "core.profile.active":
            self._profile(data["config"])
        elif kind == "config.changed" and data["field"] == "profile":
            self._profile(data["to"]["config"])
        elif kind == "node.opened" and data["class"] in {"side", "subagent"}:
            node, group = data["node"], ("side" if data["class"] == "side" else "subagents")
            self.turns = {t: o for t, o in self.turns.items() if o != node}
            self.agents[node] = Agent(
                data.get("display_name") or node, group, "Ready", data.get("goal") or "",
                public_role(data.get("parent")), opened_by_turn=data.get("opened_by_turn"),
                tool_id=data.get("tool_id"), playbook=node if group == "side" else None,
                wake_reason=_wake_label(data.get("wake_reason")),
                monitor_scope=normalize_monitor_scope(data.get("monitor_scope") or data.get("monitors")),
                next_scheduled=format_next_scheduled(data.get("next_scheduled") or data.get("due_ms")),
                delegation_limit=_config_delegation_limit(data),
                delegation_open=data["delegation_open"]
                if type(data.get("delegation_open")) is int and data["delegation_open"] >= 0
                else None,
            )
            self._assignment_changed(self.agents[node], opened=True)
        elif kind == "delegation.refused" and "scope" in data:
            self._record_refusal(data)
            self._name_refused(turn, data)
        elif kind in {"node.refused", "delegation.refused"}:
            code = str(data.get("code") or data.get("reason") or "")
            if code == "agent_assignment_limit" or data.get("agent_assignment_limit") is not None:
                self.delegation_refused = True
            if (limit := _config_delegation_limit(data)) is not None:
                self.delegation_limit = limit
            elif type(data.get("limit")) is int and data["limit"] >= 0:
                self.delegation_limit = data["limit"]
            if kind == "delegation.refused" and not data.get("node"):
                self._name_refused(turn, data)
            if isinstance(data.get("node"), str) and data["node"]:
                self.agents[data["node"]] = Agent(
                    data.get("display_name") or data["node"], "subagents", "Refused", "",
                    public_role(data.get("parent")), result=str(data.get("cause") or data.get("reason") or "refused"),
                    closed=True, launch_disposition="refused",
                )
        elif kind in {"wake.fired", "wake.scheduled"}:
            role = self.profile_rows.get(data.get("role"), data.get("role"))
            if role == "advisor" and "side" in self.agents:
                role = "side"
            if agent := self.agents.get(role):
                if reason := _wake_label(data.get("wake_reason") or data.get("reason") or data.get("key")):
                    agent.wake_reason = reason
                if next_at := format_next_scheduled(data.get("next_scheduled") or data.get("due_ms")):
                    agent.next_scheduled = next_at
        elif kind == "agent_wakes.armed":
            for wake in data.get("wakes") or ():
                if not isinstance(wake, dict):
                    continue
                role = self.profile_rows.get(wake.get("role"), wake.get("role"))
                if role == "advisor" and "side" in self.agents:
                    role = "side"
                if agent := self.agents.get(role):
                    if next_at := format_next_scheduled(wake.get("next_scheduled") or wake.get("due_ms")):
                        agent.next_scheduled = next_at
        elif kind in {"node.status", "node.closed"}:
            agent = self.agents.get(data["node"])
            if agent is not None:
                status_raw = str(data.get("status") or "")
                agent.state = data.get("status_label") or NODE_LABELS.get(status_raw, "Done")
                if kind == "node.closed":
                    if not agent.closed:
                        self._assignment_changed(agent, opened=False)
                    agent.closed = True
                    agent.end_tool()
                    agent.result = settled_words(data) or agent.result
                    if agent.group == "subagents":
                        self.delegation_refused = False
                    if status_raw in {"errored", "failed"} or agent.state == "Failed":
                        agent.launch_disposition = "failed"
                    elif status_raw == "refused" or agent.state == "Refused":
                        agent.launch_disposition = "refused"
                    self.turns = {t: o for t, o in self.turns.items() if o != data["node"]}
                    agent.finish_timing(event.get("at"))
        elif kind == "turn.reserved":
            turn_id = turn or data.get("id")
            self._reserve(turn_id, data, event.get("at"))
            if self.advisor_delivery is not None and data["role"] == "core" and turn_id:
                inbox = (row["event"] for row in data.get("inbox", ()))
                self.advisor_delivery.observe_request(turn_id, 0, inbox)
        elif kind == "agent.message":
            self._message(data, event["seq"], event.get("at"))
        elif kind == "step.requested" and self.advisor_delivery is not None and turn:
            self.advisor_delivery.observe_request(turn, data["step"], data.get("inbox_events", ()))
        elif kind == "step.answered" and self.advisor_delivery is not None:
            if self.advisor_delivery.step == (turn, data["step"]):
                self.advisor_delivery.received = True
        elif kind == "source.fact" and data.get("source") == "native-hillclimb":
            self._observe_hillclimb_grade(data, event["seq"])
        elif kind == "run.finished":
            for agent in self.agents.values():
                if not agent.closed:
                    agent.closed = True
                    agent.state = "Run closed"
                    agent.finish_timing(event.get("at"))
        elif turn is not None and (agent := self.agents.get(self.turns.get(turn))):
            if not agent.closed and agent.turn == turn:
                if kind == "step.answered" and event.get("at") and agent.group == "side":
                    calls = data.get("function_calls", ())
                    receipt = data.get("receipt") or {}
                    messages = receipt.get("messages") or ()
                    summary = calls[0]["name"] if calls else messages[-1]["text"] if messages else None
                    self._observe_inference(agent, event["at"], summary)
                self._observe_turn(agent, self.turns[turn], kind, data, event.get("at"))
            if kind == "turn.finished":
                del self.turns[turn]

    def _show_wait(self, turn: str, waiting: bool, *, denied: bool) -> None:
        key = self.turns.get(turn)
        agent = self.agents.get(key)
        if (agent is not None and not agent.closed and agent.turn == turn
                and agent.state in {"Running", APPROVAL_NEEDED, STALLED}):
            agent.state = APPROVAL_NEEDED if waiting else self._running_state(key)
            if denied:
                agent.denied = agent.tool_target

    def _running_state(self, key: str) -> str:
        return STALLED if self.progress.incidents.stalled(key) else "Running"

    def _show_running(self, key: str, turn: str) -> None:
        agent = self.agents[key]
        if not agent.closed and agent.turn == turn and agent.state in {"Running", STALLED}:
            agent.state = self._running_state(key)

    def observe_live(self, frame):
        turn = frame.get("turn")
        agent = self.agents.get(self.turns.get(turn))
        if agent is None or agent.closed or agent.turn != turn:
            return
        if frame["kind"] == "turn.progress":
            agent.activity = frame["label"]
        elif frame["kind"] == "message.delta":
            agent.activity = "Writing a reply…"

    def _profile(self, config):
        """Apply a profile revision: the configured advisor row and one row per enabled
        side agent. An agent the revision turns off (or drops) leaves F2; its row keeps
        its history should a later revision turn it back on."""
        self.advisor_waits_for_decision = bool(config.get("advisor") and config.get("wake") == "decision")
        if (limit := _config_delegation_limit(config)) is not None:
            self.delegation_limit = limit
        self._advisor(config)
        self.lifecycle.configure(config)
        self.profile_rows = profile_side_agents(config)
        self.progress.configure(self.profile_rows, config.get("side"))
        for name, key in self.profile_rows.items():
            if key not in self.agents:
                self.agents[key] = Agent(name[:1].upper() + name[1:], "side", "Ready", playbook=name)
                self.profile_keys.add(key)
            self.agents[key].enabled = True
        for entry in config.get("agents") or ():
            if not isinstance(entry, dict):
                continue
            key = self.profile_rows.get(entry.get("name"))
            if not key or key not in self.agents:
                continue
            agent = self.agents[key]
            if scope := normalize_monitor_scope(entry.get("monitor_scope") or entry.get("monitors")):
                agent.monitor_scope = scope
            if wake := _wake_label(entry.get("wake_reason")):
                agent.wake_reason = wake
            if next_at := format_next_scheduled(entry.get("next_scheduled") or entry.get("due_ms")):
                agent.next_scheduled = next_at
            if (a_limit := _config_delegation_limit(entry)) is not None:
                agent.delegation_limit = a_limit
        listed = set(self.profile_rows.values())
        for key in self.profile_keys - listed:
            self.agents[key].enabled = False

    def _advisor(self, config):
        if not config.get("side") or any(
            entry.get("name") == "advisor" and entry.get("enabled") is False for entry in config.get("agents") or ()
        ):
            if advisor := self.agents.get("side"):
                advisor.enabled = False
            return
        agent = self.agents.setdefault(
            "side", Agent("Advisor", "side", "Ready", playbook=ADVISOR_PLAYBOOK)
        )
        agent.enabled = True
        if agent.state in {"Ready", "Waiting for a decision"}:
            agent.state = self._ready_state("side")

    def _ready_state(self, role: str) -> str:
        return "Waiting for a decision" if role == "side" and self.advisor_waits_for_decision else "Ready"

    def _reserve(self, turn, data, at):
        role = self.profile_rows.get(data["role"], data["role"])
        agent = self.agents.get(role)
        if turn is None or agent is None or agent.closed:
            return
        self.turns[turn] = role
        agent.turn_started_at = datetime.fromisoformat(at) if at else None
        if agent.started_at is None:
            agent.started_at = agent.turn_started_at
        agent.turn = turn
        agent.skipped_unchanged = False
        agent.stopped_by = agent.denied = agent.ended = agent.failure = ""
        agent.model = _model_line(data)
        agent.tier = tier_label(data.get("service_tier"), {"tier": "standard"})
        agent.activity, agent.active_tool, agent.tool = "", None, None
        trigger = data.get("trigger") or {}
        if wake := _wake_label(
            data.get("wake_reason")
            or (trigger.get("reason") if isinstance(trigger, dict) else None)
            or (trigger.get("cause") if isinstance(trigger, dict) else None)
        ):
            agent.wake_reason = wake
        agent.woken_by = agent.wake_reason
        if agent.group == "side":
            agent.state = "Running"

    def _message(self, data, seq, at):
        sender, recipient, text = data["from"], data["to"], data["summary"]
        if not text:
            return
        text = advice_text(data)
        if sender == ADVISOR_PLAYBOOK and recipient == "core" and data.get("mode") == "queue":
            self.advisor_delivery = AdvisorDelivery(seq, text)
        if agent := self.agents.get(self.profile_rows.get(sender, sender)):
            if not agent.closed:
                agent.result, agent.said_at = text, datetime.fromisoformat(at) if at else None
            if (agent.group == "subagents" and recipient == "core"
                    and agent.state not in {"Failed", "Blocked", "Budget exceeded", "Cancelled", "Superseded"}):
                agent.finding = seq
            if agent.group == "side":
                agent.finding = seq
        self._append_handoff(data)

    def _append_handoff(self, data):
        said = reported_words(data)
        coded = bool(data.get("summary")) and said != data["summary"]
        if coded:
            ended = standing_of(data.get("status_label") or "")
            data = {**data, "summary": said or (ended.value if ended is not None else "Ended")}
        for name, line in handoff_lines(data):
            if coded and name == data["from"]:
                continue
            if agent := self.agents.get(self.profile_rows.get(name, name)):
                # A completed child already has the result above its history.
                # Collapse only its identical queue receipt, never the parent's copy.
                if (
                    agent.group == "subagents" and agent.closed and agent.result
                    and data.get("settlement_cause") == "completed" and data.get("mode") == "queue"
                    and name == data["from"] and data["summary"] == f"Subagent {name} completed: {agent.result}"
                ):
                    agent.history.append(("muted", f"Sent to {public_role(data['to'])}"))
                else:
                    agent.history.append(("detail", line))

    def restore_handoffs(self, events):
        # Restore text after resolving the profile. Never mark a past message
        # unread, replay an action, or overwrite a newer result on reconnect.
        for agent in self.agents.values():
            agent.history.clear()
        for event in events:
            self._append_handoff(event["payload"])

    def _observe_hillclimb_grade(self, fact, seq):
        if fact.get("plugin") != "hillclimb" or fact.get("kind") != "hillclimb.grade.recorded":
            return
        grade = fact["payload"]
        if grade.get("measurement") != "scored":
            return
        cohort, candidate, seed = grade.get("cohort"), grade.get("candidate"), grade.get("seed")
        score, baseline = grade.get("candidate_value"), grade.get("baseline")
        if not (isinstance(cohort, str) and type(candidate) is int and type(seed) is int
                and type(score) in (int, float) and type(baseline) in (int, float)):
            return
        split = "Held-out" if cohort == "heldout" else cohort.capitalize()
        self.advisor_grades.append(f"#{seq} · {split} · Candidate {candidate} · Seed {seed} · {score} vs {baseline}")

    def _observe_turn(self, agent, role, kind, data, at):
        if kind == "side_digest.skipped_unchanged":
            agent.skipped_unchanged = True
        elif kind == "tool.started":
            agent.active_tool = data["tool_id"]
            named = self.progress.subject(data["tool_id"])
            agent.tool_target = " · ".join(filter(None, (tool_words(data.get("target") or data["kind"]), named)))
            agent.activity = f"Running · {agent.tool_target}"
            agent.tool = agent.activity, ()
        elif kind == "tool.finished" and data["tool_id"] == agent.active_tool:
            outcome = _TOOL_STATES.get(data["outcome"], data["outcome"])
            agent.tool = f"{outcome} · {agent.tool_target}", tuple(data["preview"][:3])
            if data["outcome"] == "completed":
                agent.denied = ""
            agent.active_tool = None
            agent.activity = ""
        elif kind == "message.completed" and data["phase"] == "final":
            if text := data.get("text"):
                if agent.group != "side" or not is_quiet_acknowledgement(text):
                    agent.result, agent.said_at = text, datetime.fromisoformat(at) if at else None
                agent.activity = ""
        elif kind == "turn.cancel_requested":
            agent.activity = "Stopping…"
            agent.state = "Stopping"
            agent.stopped_by = stopped_by(data)
        elif kind == "turn.finished":
            agent.end_tool()
            agent.activity = ""
            if agent.group == "side":
                outcome_kind = data["outcome"]["kind"]
                # A no-op wake cannot establish that the provider accepted a retry.
                if agent.skipped_unchanged and agent.sign_in_required and outcome_kind == "completed":
                    agent.state = "Failed"
                    return
                fault = data.get("fault")
                agent.sign_in_required = (
                    outcome_kind == "failed" and isinstance(fault, dict) and fault.get("code") == "signed_out"
                )
                agent.last_turn, agent.ended = agent.turn, "" if outcome_kind == "completed" else ended_state(data)
                why = (fault.get("label") or "") if agent.ended and isinstance(fault, dict) else ""
                agent.failure = why if " " in why else code_label(why) if why else ""
                agent.state = agent.ended or self._ready_state(role)

    def active_subagents(self) -> tuple[str, ...]:
        """Return only open/active subagent IDs; closed/refused/failed nodes never count."""
        return tuple(k for k, a in self.agents.items() if a.group == "subagents" and not a.closed)

    def delegation_status(self) -> tuple[str, str] | None:
        """Report the last applicable Core refusal, without creating a child."""
        return self._refusal.labels() if self._refusal else None

    def _note_requested(self, turn: str, data: dict) -> None:
        """Remember which subagents a turn's `delegate_subagents` call asked for: a refusal names none."""
        for call in data.get("function_calls") or ():
            if not isinstance(call, dict) or call.get("name") != "delegate_subagents":
                continue
            try:
                arguments = json.loads(call.get("arguments") or "{}")
            except (TypeError, ValueError):
                continue
            assignments = arguments.get("assignments") if isinstance(arguments, dict) else None
            requested = tuple(
                (item["id"], item.get("goal") if isinstance(item.get("goal"), str) else "")
                for item in assignments or ()
                if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
            )
            if requested:
                self._requested[turn] = requested
                if len(self._requested) > LIMITS.tool_call_records_max:
                    self._requested.pop(next(iter(self._requested)))

    def _name_refused(self, turn: str | None, data: dict) -> None:
        """qya23 05B: the refused reviewer was never named; each requested subagent gets a Refused row."""
        requested = self._requested.pop(turn, ()) if turn else ()
        if (refusal := DelegationRefusal.from_event(data)) is not None:
            reason, _ = refusal.labels()
        else:
            words = known_refusal(str(data.get("code") or "")) or ""
            reason = words[:1].upper() + words[1:]
        for node, goal in requested:
            if node not in self.agents:
                self.agents[node] = Agent(
                    node, "subagents", "Refused", goal, public_role(data.get("parent")), result=reason,
                    closed=True, launch_disposition="refused",
                )

    def _record_refusal(self, data: dict) -> None:
        refusal = DelegationRefusal.from_event(data)
        # A consumed run quota cannot be restored by a different rejection.
        if self._refusal and self._refusal.scope == "per_run" and self._refusal.exhausted:
            return
        if refusal:
            self._refusal = refusal

    def _assignment_changed(self, agent: Agent, *, opened: bool) -> None:
        if agent.group != "subagents" or agent.parent != "Core" or not agent.tool_id:
            return
        if not self._refusal:
            return
        if self._refusal.scope == "concurrent" or (opened and not self._refusal.exhausted):
            self._refusal = None

    def side_provenance(self, key: str) -> dict:
        """Project concise provenance and delegation-capacity fields for a side agent."""
        agent = self.agents.get(key)
        detail = self.lifecycle.detail(key)
        wake_reason = agent.wake_reason if agent else ""
        if not wake_reason and detail.get("signals"):
            wake_reason = _wake_label(detail["signals"][0])
        monitor_scope = agent.monitor_scope if agent else ""
        if not monitor_scope:
            for row in detail.get("policy") or ():
                if isinstance(row, str) and row.startswith("Monitor access · "):
                    monitor_scope = row.removeprefix("Monitor access · ")
                    break
        next_scheduled = agent.next_scheduled if agent else ""
        if not next_scheduled and detail.get("due_ms"):
            next_scheduled = format_next_scheduled(detail["due_ms"])
        open_count = (
            agent.delegation_open
            if agent is not None and agent.delegation_open is not None
            else len(self.active_subagents())
        )
        limit = (
            agent.delegation_limit
            if agent is not None and agent.delegation_limit is not None
            else self.delegation_limit
        )
        cap = delegation_capacity(open_count, limit, refused=self.delegation_refused)
        if status := self.delegation_status():
            # Active tasks and consumed run quota have different denominators.
            cap.update(state="refused", warning=True, at_limit=self._refusal.exhausted, label=status[0])
        tags: list[str] = []
        if wake_reason:
            tags.append(f"Wake: {wake_reason}")
        if monitor_scope:
            tags.append(f"Scope: {monitor_scope}")
        if next_scheduled:
            tags.append(f"Next: {next_scheduled}")
        if cap["label"]:
            tags.insert(0 if status else len(tags), cap["label"])
        return {
            "wake_reason": wake_reason,
            "monitor_scope": monitor_scope,
            "next_scheduled": next_scheduled,
            "delegation_open": cap["delegation_open"],
            "delegation_limit": cap["delegation_limit"],
            "agent_assignment_limit": cap["agent_assignment_limit"],
            "delegation_capacity": cap,
            "tags": tags,
        }

    def subagent_summary(self) -> str:
        return member_summary((a.standing for a in self.agents.values() if a.group == "subagents"), self.link.since)

    def subagents_attention(self) -> Attention:
        """What the footer's count asks for: a decision, a look, or nothing once all are over."""
        standings = {a.standing for a in self.agents.values() if a.group == "subagents"}
        if any(standing_of(standing) is Standing.NEEDS_YOU for standing in standings):
            return Attention.NEEDS_YOU
        return Attention.ACTIVE if standings & set(ACTIVE) else Attention.QUIET

    def link_lost(self, at: str | None) -> None:
        self.link.lose(self.agents, at)

    def link_restored(self) -> None:
        self.link.restore(self.agents)

    def automation_summary(self) -> str:
        return self.automations.summary()

    def open_automation(self, automation_id: str | None) -> None:
        if self.automations.choose(automation_id):
            self.enter()

    def set_automations(self, view: AutomationsView) -> None:
        self.automations.set_view(view)
        if self.group == "automations":
            self._follow_automations()

    def title(self, *, width: int | None = None) -> str:
        if self.group == "automations":
            return self.automations.title(width=width)
        held = self.recovery()
        # Text in the message box takes these keys, so the title leaves them out until it is empty.
        resume = "" if held is None or held.recovery is None or self.drafting else RECOVERY_KEY_WORDS[held.recovery]
        keys = "" if self.drafting else " · ".join(filter(None, (
            "Enter message" if self.detail and self.messageable() else "", "x stop" if self.stoppable() else "", resume,
        )))
        label = "Subagents" if self.group == "subagents" else "Side agents"
        if self.detail:
            return _panel_title(label, width, *([f"Esc back · {keys}"] if keys else []),
                                *([f"Esc back · {resume}", resume] if resume else []), "Esc back")
        if self.group == "subagents" and not self.selected:
            return _panel_title(label, width)
        hints = ("↑↓ · Enter open", "Enter open")
        if self.group == "side":
            hints = ("↑↓ select · Enter open", *hints)
            if not self.drafting and self.focused:
                hints = ("Enter open · p providers · d details · u disable",
                         "p providers · d details · u disable", "p providers · d details", "p providers", *hints)
        # The row offers this one, so a narrow column names its key before the arrows.
        return _panel_title(label, width, *([f"Enter open · {keys}"] if keys else []), *([resume] if resume else []), *hints)

    def members(self):
        if self.group == "automations":
            return list(self.automations.row_ids())
        return sorted(
            (key for key, a in self.agents.items() if a.group == self.group and a.enabled),
            # The one whose card is open comes first: the list and the card then speak of the same agent.
            key=lambda key: (self.asking_turn is None or self.agents[key].turn != self.asking_turn, self.row(key).rank),
        )

    def row(self, key: str) -> AgentRow:
        """The agent as every list shows it."""
        agent, now = self.agents[key], self.clock()
        standing, says = standing_of(agent.standing), agent.doing()
        since = " · ".join(filter(None, (agent.stopped_by if standing is Standing.STOPPED else "", agent.elapsed(now))))
        word, unread = standing.value if standing is not None else agent.state, self.unread(key)
        if agent.group == "subagents" and standing is Standing.REFUSED:
            return AgentRow(agent.name, standing, word, unread=unread)  # The list says the reason once, above.
        if agent.group == "subagents":
            says = says or (agent.denied if standing is Standing.DENIED else agent.said()) or agent.goal
            return AgentRow(agent.name, standing, word, since, says=says, unread=unread)
        held = self.progress.incidents.current(key)
        # A wake that changed nothing closes the incident of a missing sign-in, not its cause.
        if (held is not None and held.cause is Cause.SIGNED_OUT and agent.state not in ACTIVE) or (
                held is None and agent.sign_in_required and standing in (Standing.FAILED, Standing.REFUSED)):
            words = held.label if held is not None else SIGN_IN_NEEDED
            return AgentRow.signed_out(agent.name, words, unread=unread)
        if held is not None and agent.state not in ACTIVE:
            standing = _INCIDENTS[held.kind]
            return AgentRow(agent.name, standing, standing.value, says=held.label, unread=unread)
        watches = self.lifecycle.watches(key)
        if standing is Standing.READY:
            standing = Standing.NEWS if unread else Standing.WATCHING if watches else Standing.READY
            word = standing.value
            if said := agent.said():
                says = " · ".join(filter(None, (ago_label(agent.said_at, now) if agent.said_at else "", said)))
            elif agent.last_inference_at is not None:
                since = f"checked {ago_label(datetime.fromisoformat(agent.last_inference_at), now)}"
        elif held is not None and standing is not Standing.STALLED:
            says = held.label
        elif not says:
            says = agent.failure or agent.said()
        return AgentRow(agent.name, standing, word, since, watches, says, unread)

    def unread(self, key):
        return key in self.agents and self.agents[key].finding > self.seen.get(key, 0)

    def open(self, group, *, finding=False):
        self.group, self.detail, self.offset = group, False, 0
        self.focused = bool(group)
        drawer_map = {
            "subagents": DrawerGroup.SUBAGENTS,
            "side": DrawerGroup.SIDE_AGENTS,
            "automations": DrawerGroup.AUTOMATIONS,
        }
        self.drawer_state.expand(drawer_map.get(group))
        if group == "automations":
            self.automations.detail_open = False
            self.selected = self.automations.selected_id
            return
        self.selected = next(iter(self.members()), None)
        if finding and self.selected and self.unread(self.selected):
            self.enter()

    def move(self, step):
        if self.group == "automations":
            self.automations.move(step)
            self.selected = self.automations.selected_id
            return
        keys = self.members()
        if keys:
            index = keys.index(self.selected) if self.selected in keys else 0
            self.selected = keys[max(0, min(len(keys) - 1, index + step))]

    def running(self) -> bool:
        """Whether an agent of the open panel shows a moving elapsed time."""
        return self.group == "subagents" and any(
            agent.group == "subagents" and agent.state in ACTIVE for agent in self.agents.values()
        )

    def stoppable(self) -> tuple[str, str] | None:
        """The selected agent's name and running turn, or `None` when there is nothing to stop."""
        agent = self.agents.get(self.selected)
        if agent is None or agent.closed or not agent.turn or agent.state not in ACTIVE - {"Stopping"}:
            return None
        return agent.name, agent.turn

    def messageable(self) -> str | None:
        """The selected agent's row key: a side agent, or a subagent whose turn reads a message now."""
        agent = self.agents.get(self.selected)
        if agent is None or agent.closed:
            return None
        if agent.group == "subagents" and not (self.stoppable() and self.progress.messages.reads(agent.turn)):
            return None
        return self.selected

    def recovery(self) -> AgentIncident | None:
        """What holds up the selected side agent, where the `r` key puts it right."""
        agent = self.agents.get(self.selected)
        if self.group != "side" or agent is None or agent.closed:
            return None
        held = self.progress.incidents.current(self.selected)
        return held if held is not None and held.recovery in RECOVERY_KEY_WORDS else None

    def enter(self):
        if self.group == "automations":
            if self.automations.enter():
                self.detail, self.offset = True, 0
            return
        if self.selected:
            self.detail, self.offset = True, 0
            self.seen[self.selected] = self.agents[self.selected].finding

    def playbook_agent(self) -> str | None:
        """The playbook the open detail shows, or `None` when no side detail is open."""
        if not self.detail or self.group != "side" or self.selected not in self.agents:
            return None
        return self.agents[self.selected].playbook

    def load_playbook(self, history) -> None:
        """Install the `playbook` read for the open detail (resets the chosen revisions)."""
        if self.selected is not None:
            self.playbooks[self.selected] = PlaybookView(history)

    def toggle_playbook(self) -> bool:
        if self.detail and self.group == "side" and (view := self.playbooks.get(self.selected)) is not None:
            return view.toggle()
        return False

    def pick_revision(self, step: int, *, older: bool) -> None:
        if self.detail and (view := self.playbooks.get(self.selected)) is not None:
            view.pick(step, older=older)

    def _follow_automations(self) -> None:
        """Take the pane's selection; the scroll stays where it is while its detail stays open."""
        self.selected = self.automations.selected_id
        if self.detail is not self.automations.detail_open:
            self.detail, self.offset = self.automations.detail_open, 0

    def handle_automation_key(self, key: int | str, *, on_control: SendControl) -> AutomationControlOutcome:
        if self.group != "automations":
            return AutomationControlOutcome(handled=False)
        outcome = self.automations.handle_key(key, on_control=on_control)
        self._follow_automations()
        if outcome.close_drawer:
            self.open(None)
        return outcome

    def back(self):
        if self.group == "automations":
            if self.automations.back():
                self.detail, self.offset = False, 0
            else:
                self.open(None)
            return
        if self.detail:
            self.detail, self.offset = False, 0
        else:
            self.open(None)

    def drawer_rows(self, events, width: int, capacity: int, advisor_model: str = "", *, side_models=None) -> list:
        """Render the mutually exclusive 3-group drawer combining subagents, side agents, and automations."""
        # A refused assignment keeps its row but never became a subagent (q6149c23 05B): it is counted apart.
        launched = [a.launch_disposition != "refused" for a in self.agents.values() if a.group == "subagents" and a.enabled]
        side_count = sum(1 for _ in self._side_roster())
        sub_rows = self._group_rows(events, width, capacity, advisor_model, side_models=side_models) if self.group == "subagents" else ()
        side_rows = self._group_rows(events, width, capacity, advisor_model, side_models=side_models) if self.group == "side" else ()
        return render_three_group_drawer(
            self.drawer_state,
            width,
            subagent_count=sum(launched),
            subagents_refused=len(launched) - sum(launched),
            side_agent_count=side_count,
            automations=self.automations,
            subagent_rows=sub_rows,
            side_agent_rows=side_rows,
            focused=self.focused,
        )

    def rows(self, _events, width, capacity, advisor_model="", *, side_models=None):
        if self.group in ("subagents", "side", "automations"):
            return self.drawer_rows(_events, width, capacity, advisor_model, side_models=side_models)
        return self._group_rows(_events, width, capacity, advisor_model, side_models=side_models)

    def _group_rows(self, _events, width, capacity, advisor_model="", *, side_models=None):
        keys = self.members()
        models = side_models if side_models is not None else {"side": advisor_model}
        panels = self.side_panels.rows(width) if self.group == "side" else []
        notice = []
        if self.group == "subagents":
            refused = [self.agents[key].result for key in keys if self.agents[key].state == "Refused"]
            # Indented under the group heading like the child rows (qhb23: flush left).
            notice = [(style, "  " + _preview(text, width - 2)) for style, text in refusal_lines(refused, self.delegation_status(), width - 2)]
        if not keys:
            return notice + panels
        if self.selected not in keys:
            self.selected = keys[0]
        if self.detail:
            from synth_code.conversation import _wrapped, markdown_text

            agent = self.agents[self.selected]
            task = self.group == "subagents"
            row = self.row(self.selected)
            heading = [row.heading(width)]
            lines = []
            if cell_len(f"{agent.name} · {row.word} · {row.since}") + 2 > width:
                lines.append(("detail", agent.name))
            if row.says and row.standing is Standing.UNAVAILABLE and not self.progress.incident_label(self.selected):
                lines.append(("error", row.says))
            elif agent.failure and not self.progress.incident_label(self.selected):
                lines.append(("error", agent.failure))
            model = agent.model if task else agent.side_model(models.get(self.selected, ""))
            if model:
                tier = agent.tier.capitalize() if agent.tier != "standard" else ""
                lines.append(("muted", " · ".join(filter(None, ("Model", model, tier)))))
            if not task:
                watched = ", ".join(self.lifecycle.watches(self.selected))
                if watched and watched not in "".join(part.text for part in heading[0][1]):
                    lines.append(("muted", "Watching · " + watched))
                if agent.last_inference_at is not None:
                    checked = datetime.fromisoformat(agent.last_inference_at)
                    lines.append(("muted", f"Last check · {ago_label(checked, self.clock())}"))
                prov = self.side_provenance(self.selected)
                if agent.woken_by:
                    lines.append(("muted", f"Last wake · {agent.woken_by}"))
                if prov["next_scheduled"]:
                    lines.append(("muted", f"Next check · {prov['next_scheduled']}"))
                detail = self.lifecycle.detail(self.selected)
                if prov["monitor_scope"] and not any(line.startswith("Monitor access · ") for line in detail["policy"]):
                    lines.append(("muted", f"Monitors · {prov['monitor_scope'].removesuffix(' monitors')}"))
                for machine in detail["machines"]:
                    lines.append(("detail", machine["label"]))
                    lines.extend(("muted", edge) for edge in machine.get("edges", ()))
                recent = self.lifecycle.recent_labels(self.selected)
                if recent:
                    lines.append(("muted", " → ".join(reversed(recent))))
                if detail["partial"]:
                    lines.append(("muted", "More wakes than shown"))
                if detail["due_ms"] and not prov["next_scheduled"]:
                    due = datetime.fromtimestamp(detail["due_ms"] / 1000).strftime("%H:%M:%S")
                    lines.append(("muted", f"Next check · {due}"))
                if policy := _clean_policy_rows(detail["policy"]):
                    lines.extend([("muted", ""), ("detail", "Details"), *(("muted", text) for text in policy)])
                if agent.last_inference_summary and agent.last_inference_summary not in (
                    agent.result, "quiet check",
                ):
                    lines.append(("detail", markdown_text(agent.last_inference_summary, width)))
            if agent.goal:
                lines.append(("detail", agent.goal))
            lines.extend(("status", f"You · {sent.label} › {sent.text}") for sent in self.progress.messages.of(self.selected))
            if not task and agent.playbook == ADVISOR_PLAYBOOK and self.advisor_grades:
                lines.append(("brand", "Journal grades · Point estimates"))
                lines.extend(("detail", grade) for grade in reversed(self.advisor_grades))
            delivery = self.advisor_delivery if agent.playbook == ADVISOR_PLAYBOOK else None
            if delivery is not None:
                lines.append(("status", delivery.label))
                lines.append(("detail", markdown_text(delivery.text, width)))
            elif agent.result:
                result_style = (
                    "error"
                    if task and agent.state in {"Blocked", "Failed"}
                    else "status"
                )
                result = agent.result
                if result_style != "error":
                    body = markdown_text(result, width)
                    # Reserve a separate heading if the first rendered line already
                    # fills the pane. Prefixing it would wrap the same text twice.
                    label = "Reason" if task and agent.state == "Refused" else "Result"
                    prefix = f"{label} · "
                    if cell_len(prefix + body.partition("\n")[0]) > width:
                        prefix = f"{label}\n"
                    result = prefix + body
                lines.append((result_style, result))
            if task:
                lines.append(("muted", "Assigned by " + agent.parent))
                if agent.feedback and (agent.result or row.standing is not Standing.STOPPED):
                    lines.append(("status", agent.feedback))
            lines.extend(("muted", said) for said in self.progress.detail_rows(self.selected, side=not task) if said != row.word)
            if agent.state == "Running" and agent.activity:
                lines.append(("side", agent.activity))
            if agent.tool:
                tool_heading, preview = agent.tool
                if agent.state == APPROVAL_NEEDED:
                    tool_heading = agent.tool_target
                if agent.state != "Running" or tool_heading != agent.activity:
                    lines.append(("detail", tool_heading))
                lines.extend(("muted", "  │ " + line) for line in preview)
            # Its result is on the way to Core or there: the line above says which, once.
            sent = HANDOFF_LABELS[Handoff.SENT] if task and agent.feedback and agent.result else None
            lines.extend((style, markdown_text(text, width)) for style, text in agent.history if text != sent)
            rows = heading + [
                (style, row) for style, text in lines for row in _wrapped(text, width)
            ]
            if not task and (view := self.playbooks.get(self.selected)) is not None:
                rows += view.rows(width, _wrapped)
            return rows
        return notice + render(((key, self.row(key)) for key in keys), width, self.selected) + panels
