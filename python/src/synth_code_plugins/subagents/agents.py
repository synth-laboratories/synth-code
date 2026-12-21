"""Keyboard navigation and journal-backed agent lists for the terminal."""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from rich.cells import cell_len
from rich.segment import Segment
from rich.style import Style
from synth_code.agent_state import AgentState
from synth_code.conversation import _wrapped, markdown_text
from synth_code.renderer_events import DelegationRefusal
from synth_code.side_panel import ADVISOR_AGENT, handoff_lines, profile_side_agents
from synth_code.side_quiet import is_quiet_acknowledgement
from synth_code.slash import public_role
from synth_code.subscriptions import tier_label
from synth_code.terminal_automations import (
    AutomationControlOutcome,
    AutomationsPane,
    DrawerGroup,
    ThreeGroupDrawerState,
    render_three_group_drawer,
)
from synth_code.labels import refusal_words
from synth_code.limits import LIMITS
from synth_code.view import fit_cells
from synth_code.wire import SideTurnPhase

from .panels import SidePanels
from .playbook_view import PlaybookView
from .source import delegation_capacity, format_next_scheduled, normalize_monitor_scope

_MILLISECOND = timedelta(milliseconds=1)
_RECENT_GRADES = 3
# The profile agent the configured advisor row (the profile's `side`) reads its playbook as.
ADVISOR_PLAYBOOK = ADVISOR_AGENT

_STATUS = {
    "pending_init": "Queued",
    "running": "Running",
    "interrupted": "Cancelled",
    "completed": "Done",
    "errored": "Failed",
    "failed": "Failed",
    "refused": "Refused",
    "timed_out": "Timed out",
    "budget_exceeded": "Budget exceeded",
    "cancelled": "Cancelled",
    "shutdown": "Cancelled",
}


_TASK_STYLES = {
    "Ready": ("◇", "detail"),
    "Waiting for a decision": ("◇", "detail"),
    "Approval needed": ("◇", "status"),
    "Stopping": ("◇", "status"),
    "Status unavailable": ("◇", "muted"),
    "Queued": ("◇", "muted"),
    "Running": ("◆", "task-running"),
    "Blocked": ("×", "task-failed"),
    "Done": ("✓", "task-done"),
    "Failed": ("×", "task-failed"),
    "Refused": ("×", "task-failed"),
    "Superseded": ("−", "muted"),
    "Timed out": ("−", "muted"),
    "Budget exceeded": ("×", "task-failed"),
    "Restarted": ("−", "muted"),
    "Cancelled": ("−", "muted"),
    "Run closed": ("−", "muted"),
}
_TOOL_STATES = {
    "running": "Running",
    "completed": "Ran",
    "failed": "Failed",
    "declined": "Declined",
    "cancelled": "Cancelled",
}
_SIDE_OUTCOME_STATES = {
    "cancelled": "Cancelled",
    "failed": "Failed",
    "refused": "Failed",
}


_WAKE_KEYS = {
    "cadence": "Scheduled check",
    "signal:job.failed": "Job failure",
    "signal:approval.pending>10min": "Approval overdue",
    "signal:source.monitorable": "New source",
    "signal:glyph.source.registered": "New data stream",
    "signal:source.registered": "Source registered",
    "signal:glyph.paired_exception": "Paired exception",
    "signal:panel.stale": "Stale panel",
    "signal:turn.settled:core": "Core finished",
    "signal:agent.message": "Manager request",
    "signal:delegation.settled": "Subagent result",
    "signal:job.settled": "Job finished",
}


def _wake_label(value: object) -> str:
    if isinstance(value, dict):
        value = value.get("reason") or value.get("label") or value.get("key") or value.get("kind")
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.split())[:96]
    if not cleaned:
        return ""
    if cleaned in _WAKE_KEYS:
        return _WAKE_KEYS[cleaned]
    if cleaned == "input":
        return "Direct message"
    if cleaned.startswith("signal:user.asked:"):
        return "Direct message"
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


def _result_preview(text: str, width: int) -> str:
    """One row of a rendered result: its lines joined by " · " (table rules dropped), cut at a word with "…"."""
    lines = [" ".join(line.split()) for line in text.splitlines()]
    joined = " · ".join(line for line in lines if line and line.strip("─━-=│|+ "))
    if cell_len(joined) <= width or width <= 1:
        return fit_cells(joined, max(0, width))
    words = joined.split(" ")
    for end in range(len(words) - 1, 0, -1):
        cut = " ".join(words[:end]).removesuffix(" ·").rstrip()
        if cell_len(cut) + 1 <= width:
            return cut + "…"
    return fit_cells(joined, width - 1) + "…"


def _result_table(text: str) -> tuple[str, list[list[str]]]:
    """A rendered result split into its prose before the first table and that table's cells.

    `markdown_text` draws a table as aligned columns under a `───` rule (heading row first)."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if index and line.strip() and not line.strip("─━ ") and lines[index - 1].strip():
            start, end = index - 1, index + 1
            while end < len(lines) and lines[end].strip():
                end += 1
            rows = [lines[start], *lines[index + 1 : end]]
            cells = [re.split(r"\s{2,}", row.strip()) for row in rows]
            lead = "\n".join(line for line in lines[:start] if line.strip())
            return lead, cells
    return text, []


def _table_preview(cells: list[list[str]], width: int) -> list[str]:
    """Table rows under a result preview: aligned columns when they fit, else one
    `label · value` line per row (qhb23: the table read as run-on text). At most
    `LIMITS.subagent_preview_table_rows` rows; a cut table ends with `…`."""
    if not cells or width <= 0:
        return []
    limit = LIMITS.subagent_preview_table_rows
    shown, more = cells[:limit], len(cells) > limit
    columns = max(len(row) for row in shown)
    widths = [max(cell_len(row[col]) if col < len(row) else 0 for row in shown) for col in range(columns)]
    aligned = ["  ".join(cell.ljust(widths[col] + len(cell) - cell_len(cell)) for col, cell in enumerate(row)).rstrip()
               for row in shown]
    lines = aligned if all(cell_len(line) <= width for line in aligned) else [
        _preview(" · ".join(row), width) for row in shown[1:] or shown
    ]
    return [*lines, "…"] if more else lines


def _fit_tags(tags: list[str], width: int) -> str:
    """Join whole tags that fit; a tag that does not may end at a word with "…" (detail shows it whole)."""
    line = ""
    for tag in tags:
        lead = f"{line} · " if line else ""
        if cell_len(lead + tag) <= width:
            line = lead + tag
            continue
        words = tag.split(" ")
        # A cut keeps the tag's label and at least one word of its value; otherwise drop the tag.
        for end in range(len(words) - 1, 1, -1):
            cut = lead + " ".join(words[:end]) + "…"
            if cell_len(cut) <= width:
                return cut
        break
    return line


def _side_state(agent: "Agent", cap: dict, tags: list[str]) -> tuple[str, list[str]]:
    """One true state for a side agent row: a full delegation capacity replaces "Ready"."""
    label = cap.get("label") or ""
    if agent.state == "Ready" and cap.get("at_limit") and label:
        return label, [tag for tag in tags if tag != label]
    return agent.side_status(), tags


def _panel_title(label: str, width: int | None, *hints: str) -> str:
    for hint in hints:
        title = f"{label} · {hint}"
        if width is None or fit_cells(title, width) == title:
            return title
    return label if width is None else fit_cells(label, width)


def _clean_policy_rows(policy: Iterable[str]) -> list[str]:
    """Deduplicate adjacent Monitor access / Owned monitors policy rows in F2 detail."""
    cleaned: list[str] = []
    scope: str | None = None
    for row in policy:
        if row.startswith("Monitor access · "):
            raw = row.removeprefix("Monitor access · ")
            scope = "Own" if raw == "Own monitors" else "All" if raw == "All monitors" else raw
            continue
        if row.startswith("Owned monitors · "):
            counts = row.removeprefix("Owned monitors · ")
            cleaned.append(f"Monitors · {scope} · {counts}" if scope else f"Monitors · {counts}")
            scope = None
            continue
        if scope is not None:
            cleaned.append(f"Monitors · {scope}")
            scope = None
        cleaned.append(row)
    if scope is not None:
        cleaned.append(f"Monitors · {scope}")
    return cleaned


def _model_line(data: dict) -> str:
    model = data.get("model")
    if not model:
        return ""
    # A null effort uses the model default. Older events may lack the field.
    effort = "Default" if "effort" in data and data["effort"] is None else data.get("effort")
    return " · ".join(filter(None, (model, effort)))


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
    monitor_scope: str = ""
    next_scheduled: str = ""
    delegation_limit: int | None = None
    delegation_open: int | None = None

    def finish_timing(self, at: str | None) -> None:
        if self.started_at is not None and at and self.elapsed_ms is None:
            elapsed = datetime.fromisoformat(at) - self.started_at
            if elapsed.days >= 0:
                self.elapsed_ms = elapsed // _MILLISECOND

    def task_tail(self) -> str:
        tail = f" · {self.state}"
        if self.elapsed_ms is not None and (
            self.closed or self.state in ("Failed", "Timed out", "Budget exceeded", "Cancelled")
        ):
            if self.elapsed_ms < 1000:
                tail += f" · {self.elapsed_ms} ms"
            else:
                minutes, seconds = divmod(self.elapsed_ms // 1000, 60)
                tail += f" · {minutes}m {seconds}s" if minutes else f" · {seconds}s"
        return tail

    def task_heading(self, width: int, *, label: bool = False, cursor: str = ""):
        mark, style = _TASK_STYLES.get(self.state, ("◇", "muted"))
        title = f"Subagent {self.name}" if label else self.name
        tail = self.task_tail()
        title = _preview(title, width - len(cursor) - 2 - len(tail))
        tint = Style(meta={"task_state": style})
        name_style = Style(bold=True) if cursor == "› " else None
        return "detail", (
            Segment(cursor),
            Segment(f"{mark} ", tint),
            Segment(title, name_style),
            Segment(tail, tint),
        )

    def inference_label(self) -> str:
        if self.sign_in_required and self.state == "Failed":
            return "Sign in required"
        if self.last_inference_at is None:
            return "No inference recorded"
        instant = datetime.fromisoformat(self.last_inference_at).astimezone()
        return f"Last inference {instant:%b %d %H:%M:%S}"

    def side_status(self) -> str:
        # Decision mode is a trigger. It does not imply an unanswered request.
        return "On decision" if self.state == "Waiting for a decision" else self.state

    def side_heading(
        self,
        width: int,
        model: str,
        *,
        cursor: str = "",
        show_time: bool = False,
        state: str = "",
    ) -> list[tuple[str, str]]:
        mark, style = _TASK_STYLES[self.state]
        state = state or self.side_status()
        prefix, suffix = f"{cursor}{mark} ", f" · {state}"
        name = _preview(self.name, max(0, width - cell_len(prefix + suffix)))
        heading = prefix + name + suffix
        model_suffix = f" · {model}" if model else ""
        inline = cell_len(heading + model_suffix) <= width
        if inline:
            heading += model_suffix
        detail = [] if inline or not model else [model]
        if show_time and self.last_inference_at is not None:
            instant = datetime.fromisoformat(self.last_inference_at).astimezone()
            time = f"{instant:%H:%M:%S}"
            if inline and cell_len(heading + f" · {time}") <= width:
                heading += f" · {time}"
            else:
                detail.append(time)
        rows = [(style, fit_cells(heading, width))]
        if detail and width > len(cursor) + 2:
            indent = " " * (len(cursor) + 2)
            available = width - len(indent)
            if cell_len(" · ".join(detail)) <= available:
                detail = [" · ".join(detail)]
            rows.extend(("muted", indent + _preview(value, available)) for value in detail)
        return rows

    def side_model(self, configured: str) -> str:
        if self.turn and self.state in {"Running", "Stopping", "Approval needed"} and self.model:
            return self.model
        return configured or self.model

    def task_preview(self, width: int, *, label: bool = False, cursor: str = ""):
        rows = [self.task_heading(width, label=label, cursor=cursor)]
        indent = " " * len(cursor)
        available = width - len(indent) - 4
        if available <= 0:
            return rows
        if self.model and not label:
            rows.append(("muted", indent + "    " + _preview(self.model, available)))
        if self.state == "Running" and self.activity:
            text = self.activity
        elif self.closed or self.state in {"Blocked", "Failed", "Superseded"}:
            if result := markdown_text(self.result, available):
                lead, table = _result_table(result)
                # One rendering (qya23 05B): a result that opens with its table shows the table only.
                lines = _table_preview(table, available)
                if lead or not lines:
                    rows.append(("muted", indent + "  └ " + _result_preview(lead or result, available)))
                    rows.extend(("muted", indent + "    " + line) for line in lines)
                else:
                    rows.append(("muted", indent + "  └ " + lines[0]))
                    rows.extend(("muted", indent + "    " + line) for line in lines[1:])
            return rows
        else:
            text = self.goal
        if text:
            rows.append(("muted", indent + "  └ " + _preview(text, available)))
        return rows


@dataclass
class AdvisorDelivery:
    seq: int
    text: str
    step: tuple[str, int] | None = None
    received: bool = False

    @property
    def label(self) -> str:
        status = "Received by Core" if self.received else "Queued for Core"
        return f"{status} · #{self.seq}"

    def observe_request(self, turn: str, step: int, inbox: Iterable[int]) -> None:
        if self.seq in inbox:
            self.step = (turn, step)


class AgentPanels:
    def __init__(self, seen):
        self.seen = seen
        self.lifecycle = AgentState()
        self.agents = {}
        self.turns = {}
        self.core_turn = None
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
        self, profile: dict, activity: list[dict], *, nodes: tuple[dict, ...] = ()
    ) -> None:
        self._profile(profile)
        # A reconnect starts from a short history page. An older child may
        # have no lifecycle rows there. Preserve any richer live row we saw.
        phases = {"complete": "Done", "cancelled": "Cancelled", "failed": "Failed", "open": "Ready"}
        for node in nodes:
            key = node.get("id")
            if not key or node.get("state") not in phases or key in self.profile_rows:
                continue
            child = self.agents.get(key)
            if child is None:
                child = Agent(key, "subagents", phases[node["state"]], node.get("assignment") or "",
                              public_role(node.get("parent")))
                self.agents[key] = child
            if child.group == "subagents" and node["state"] != "open" and not child.closed:
                child.state = phases[node["state"]]
                child.closed = True
                child.result = node.get("result") or child.result
        phases = {
            SideTurnPhase.RUNNING: "Running",
            SideTurnPhase.STOPPING: "Stopping",
            SideTurnPhase.AWAITING_APPROVAL: "Approval needed",
            SideTurnPhase.CANCELLED: "Cancelled",
            SideTurnPhase.REFUSED: "Failed",
            SideTurnPhase.UNKNOWN: "Status unavailable",
        }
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
                agent.wake_reason = wake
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
            if agent.group != "side" or agent.closed:
                continue
            if row["inference_at"] is not None:
                self._observe_inference(agent, row["inference_at"], row["inference_summary"])
            phase = SideTurnPhase(row["phase"])
            if phase is SideTurnPhase.COMPLETE:
                agent.state = "Failed" if agent.skipped_unchanged and agent.sign_in_required else self._ready_state(key)
                continue
            agent.state = phases[phase]
            if phase in {SideTurnPhase.RUNNING, SideTurnPhase.STOPPING, SideTurnPhase.AWAITING_APPROVAL}:
                agent.turn = row["turn"]
                self.turns[agent.turn] = key

    def restore_automation(self, snapshot, events):
        # A cold history page can begin after the original profile event.
        # Replay only the lifecycle projection with the committed profile.
        for event in events:
            self.lifecycle.observe(event)
        self.lifecycle.restore(snapshot)
        if not isinstance(snapshot, dict):
            return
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

    def _side_roster(self):
        return (
            (key, agent) for key, agent in self.agents.items()
            if agent.group == "side" and agent.enabled and not agent.closed
        )

    def roster_rows(self, width: int, side_models: dict[str, str] | None = None) -> tuple:
        side_models = side_models or {}
        return tuple(
            row
            for key, agent in self._side_roster()
            for row in agent.side_heading(width, agent.side_model(side_models.get(key, "")), show_time=True)
        )

    def side_summary(self) -> str:
        count = sum(1 for _ in self._side_roster())
        summary = f"{count} side agent" if count == 1 else f"{count} side agents"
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
        kind, data = event["kind"], event["payload"]
        turn = event.get("turn")
        if turn and turn == self.core_turn and kind == "step.requested":
            self._delivered(data.get("inbox_events", ()))
        if self.side_panels.observe(kind, data):
            return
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
                agent.state = data.get("status_label") or _STATUS.get(status_raw, "Done")
                if kind == "node.closed":
                    if not agent.closed:
                        self._assignment_changed(agent, opened=False)
                    agent.closed = True
                    agent.result = data.get("summary") or agent.result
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
            if data["role"] == "core":
                self.core_turn = turn_id
                self._delivered(row["event"] for row in data.get("inbox", ()))
            self._reserve(turn_id, data, event.get("at"))
            if self.advisor_delivery is not None and data["role"] == "core" and turn_id:
                inbox = (row["event"] for row in data.get("inbox", ()))
                self.advisor_delivery.observe_request(turn_id, 0, inbox)
        elif kind == "agent.message":
            self._message(data, event["seq"])
        elif kind == "message.completed" and data.get("role") == "core" and data.get("phase") == "final":
            for decision, node in re.findall(r"\[(used|deferred):([a-zA-Z0-9_.-]+)\]", data.get("text") or ""):
                agent = self.agents.get(node)
                if agent and agent.feedback:
                    agent.feedback = "Core reports using feedback" if decision == "used" else "Core deferred feedback"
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
                self._observe_turn(agent, self.turns[turn], kind, data)
            if kind == "turn.finished":
                del self.turns[turn]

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
        if not config.get("side"):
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
        if agent.started_at is None and at:
            agent.started_at = datetime.fromisoformat(at)
        agent.turn = turn
        agent.skipped_unchanged = False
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
        if agent.group == "side":
            agent.state = "Running"

    def _delivered(self, inbox):
        events = set(inbox)
        if events:
            for agent in self.agents.values():
                if agent.feedback and agent.finding in events:
                    agent.feedback = "Delivered to Core"

    def _message(self, data, seq):
        sender, recipient, text = data["from"], data["to"], data["summary"]
        if not text:
            return
        if sender == ADVISOR_PLAYBOOK and recipient == "core" and data.get("mode") == "queue":
            self.advisor_delivery = AdvisorDelivery(seq, text)
        if agent := self.agents.get(self.profile_rows.get(sender, sender)):
            if not agent.closed:
                agent.result = text
            if (agent.group == "subagents" and recipient == "core"
                    and agent.state not in {"Failed", "Blocked", "Budget exceeded", "Cancelled", "Superseded"}):
                agent.feedback = "Sent to Core"
                agent.finding = seq
            if agent.group == "side":
                agent.finding = seq
        self._append_handoff(data)

    def _append_handoff(self, data):
        for name, line in handoff_lines(data):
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

    def _observe_turn(self, agent, role, kind, data):
        if kind == "side_digest.skipped_unchanged":
            agent.skipped_unchanged = True
        elif kind == "tool.started":
            agent.active_tool = data["tool_id"]
            agent.tool_target = data.get("target") or data["kind"]
            agent.activity = f"Running {agent.tool_target}"
            agent.tool = agent.activity, ()
        elif kind == "tool.finished" and data["tool_id"] == agent.active_tool:
            outcome = _TOOL_STATES.get(data["outcome"], data["outcome"])
            agent.tool = f"{outcome} {agent.tool_target}", tuple(data["preview"][:3])
            agent.active_tool = None
            agent.activity = ""
        elif kind == "message.completed" and data["phase"] == "final":
            if text := data.get("text"):
                if agent.group != "side" or not is_quiet_acknowledgement(text):
                    agent.result = text
                agent.activity = ""
        elif kind == "turn.cancel_requested":
            agent.activity = "Stopping…"
            if agent.group == "side":
                agent.state = "Stopping"
        elif kind == "turn.finished":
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
                agent.state = (
                    self._ready_state(role)
                    if outcome_kind == "completed"
                    else _SIDE_OUTCOME_STATES.get(outcome_kind, "Status unavailable")
                )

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
        reason = "Refused · " + refusal_words(str(data.get("code") or ""))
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
        states = [a.state for a in self.agents.values() if a.group == "subagents"]
        if not states:
            return ""
        counts = [
            f"{states.count(state)} {state.lower()}"
            for state in (
                "Running",
                "Queued",
                "Blocked",
                "Failed",
                "Superseded",
                "Done",
                "Ready",
                "Timed out",
                "Budget exceeded",
                "Restarted",
                "Cancelled",
                "Run closed",
            )
            if state in states
        ]
        return "Subagents · " + " · ".join(counts)

    def automation_summary(self) -> str:
        return self.automations.summary()

    def set_automations(self, projection) -> None:
        self.automations.set_projection(projection)
        if self.group == "automations":
            self.selected = self.automations.selected_id
            self.detail = self.automations.detail_open
            self.offset = self.automations.offset

    def title(self, *, width: int | None = None) -> str:
        if self.group == "automations":
            return self.automations.title(width=width)
        if self.group == "subagents":
            if self.detail:
                return _panel_title("Subagents", width, "Esc back")
            if self.selected:
                return _panel_title("Subagents", width, "↑↓ · Enter open", "Enter open")
            return _panel_title("Subagents", width)
        if self.detail:
            return _panel_title("Side agents", width, "Esc back")
        return _panel_title(
            "Side agents", width, "↑↓ select · Enter open", "↑↓ · Enter open", "Enter open"
        )

    def members(self):
        if self.group == "automations":
            return list(self.automations.row_ids())
        return sorted(
            (key for key, a in self.agents.items() if a.group == self.group and a.enabled),
            key=lambda key: (not self.unread(key), self.agents[key].closed),
        )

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
            self.automations.offset = 0
            self.selected = self.automations.selected_id
            return
        self.selected = next(iter(self.members()), None)
        if finding and self.selected and self.unread(self.selected):
            self.enter()

    def move(self, step):
        if self.group == "automations":
            self.automations.move(step)
            self.selected = self.automations.selected_id
            self.offset = self.automations.offset
            return
        keys = self.members()
        if keys:
            index = keys.index(self.selected) if self.selected in keys else 0
            self.selected = keys[max(0, min(len(keys) - 1, index + step))]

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

    def handle_automation_key(self, key: int | str, *, on_control=None) -> AutomationControlOutcome:
        if self.group != "automations":
            return AutomationControlOutcome(handled=False)
        outcome = self.automations.handle_key(key, on_control=on_control)
        self.selected = self.automations.selected_id
        self.detail = self.automations.detail_open
        self.offset = self.automations.offset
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
        sub_count = sum(1 for a in self.agents.values() if a.group == "subagents" and a.enabled)
        side_count = sum(1 for _ in self._side_roster())
        sub_rows = self._group_rows(events, width, capacity, advisor_model, side_models=side_models) if self.group == "subagents" else ()
        side_rows = self._group_rows(events, width, capacity, advisor_model, side_models=side_models) if self.group == "side" else ()
        return render_three_group_drawer(
            self.drawer_state,
            width,
            subagent_count=sub_count,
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
        if self.group == "subagents" and (status := self.delegation_status()):
            # Indented under the group heading like the child rows (qhb23: flush left).
            notice = [("error", "  " + _preview(status[0], width - 2)), ("muted", "  " + _preview(status[1], width - 2))]
        if not keys:
            return notice + [
                (
                    "muted",
                    "No subagent launches recorded"
                    if self.group == "subagents"
                    else "No side agents in this run",
                )
            ] + panels
        if self.selected not in keys:
            self.selected = keys[0]
        if self.detail:
            agent = self.agents[self.selected]
            task = self.group == "subagents"
            heading = [agent.task_heading(width)] if task else []
            # Side agents show their own state; the subagent limit belongs to F3 and the conversation.
            side_state = "" if task else agent.side_status()
            lines = [] if task else [
                ("brand", " · ".join(filter(None, (
                    agent.name, side_state, agent.side_model(models.get(self.selected, "")),
                ))))
            ]
            if task and cell_len(agent.name + agent.task_tail()) + 2 > width:
                lines.append(("detail", f"Subagent ID · {agent.name}"))
            if agent.tier:
                lines.append(("muted", f"Synth Code · {agent.tier.capitalize()}"))
            if not task:
                lines.append(("muted", agent.inference_label()))
                prov = self.side_provenance(self.selected)
                if prov["wake_reason"]:
                    lines.append(("muted", f"Wake: {prov['wake_reason']}"))
                if prov["monitor_scope"]:
                    lines.append(("muted", f"Scope: {prov['monitor_scope']}"))
                if prov["next_scheduled"]:
                    lines.append(("muted", f"Next: {prov['next_scheduled']}"))
                detail = self.lifecycle.detail(self.selected)
                for machine in detail["machines"]:
                    lines.append(("detail", machine["label"]))
                    lines.extend(("muted", edge) for edge in machine.get("edges", ()))
                recent = self.lifecycle.recent_labels(self.selected)
                if recent:
                    lines.append(("muted", " → ".join(reversed(recent))))
                if detail["signals"] or detail["partial"]:
                    title = "Wakes · Partial" if detail["partial"] else "Wakes"
                    lines.append(("muted", " · ".join([title, *detail["signals"]])))
                if detail["due_ms"] and not prov["next_scheduled"]:
                    due = datetime.fromtimestamp(detail["due_ms"] / 1000).strftime("%H:%M:%S")
                    lines.append(("muted", f"Next check · {due}"))
                lines.extend(("muted", text) for text in _clean_policy_rows(detail["policy"]))
                if agent.last_inference_summary and agent.last_inference_summary not in (
                    agent.result, "quiet check",
                ):
                    lines.append(("detail", markdown_text(agent.last_inference_summary, width)))
            if task and agent.model:
                lines.append(("muted", agent.model))
            if agent.goal:
                lines.append(("detail", agent.goal))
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
                    prefix = "Result · "
                    if cell_len(prefix + body.partition("\n")[0]) > width:
                        prefix = "Result\n"
                    result = prefix + body
                lines.append((result_style, result))
            if task:
                lines.append(("muted", "Assigned by " + agent.parent))
                if agent.feedback:
                    lines.append(("status", agent.feedback))
            if agent.state == "Running" and agent.activity:
                lines.append(("side", agent.activity))
            if agent.tool:
                tool_heading, preview = agent.tool
                if agent.state != "Running" or tool_heading != agent.activity:
                    lines.append(("detail", tool_heading))
                lines.extend(("muted", "  │ " + line) for line in preview)
            lines.extend((style, markdown_text(text, width)) for style, text in agent.history)
            rows = heading + [
                (style, row) for style, text in lines for row in _wrapped(text, width)
            ]
            if not task and (view := self.playbooks.get(self.selected)) is not None:
                rows += view.rows(width, _wrapped)
            return rows
        rows = notice
        active_row = 0
        for key in keys:
            agent = self.agents[key]
            selected = key == self.selected
            if selected:
                active_row = len(rows)
            marker = "› " if selected else "  "
            if self.group == "subagents":
                rows.extend(agent.task_preview(width, cursor=marker))
                if agent.feedback:
                    # `_preview` collapses spaces, so the indent goes outside it (qhb23: flush left).
                    rows.append(("muted", "    " + _preview(agent.feedback, width - 4)))
                continue
            prov = self.side_provenance(key)
            cap = prov["delegation_capacity"]
            state = agent.side_status()
            tags = [tag for tag in prov["tags"] if tag != cap["label"]]
            rows.extend(
                agent.side_heading(
                    width, agent.side_model(models.get(key, "")), cursor=marker, state=state
                )
            )
            rows.append(("muted", "    " + _preview(agent.inference_label(), width - 4)))
            if tags and width > 4 and (fitted := _fit_tags(tags, width - 4)):
                rows.append(("muted", "    " + fitted))
            if agent.playbook == ADVISOR_PLAYBOOK and (delivery := self.advisor_delivery):
                rows.append(("status", "  └ " + _preview(delivery.label, width - 4)))
            preview = agent.activity or markdown_text(agent.result, width - 4) or agent.goal
            if preview:
                rows.append(
                    (
                        "status" if self.unread(key) else "muted",
                        "  └ " + _preview(preview, width - 4),
                    )
                )
            rows.append(("muted", ""))
        self.offset = min(self.offset, active_row)
        self.offset = max(self.offset, active_row - capacity + 1)
        return rows + panels
