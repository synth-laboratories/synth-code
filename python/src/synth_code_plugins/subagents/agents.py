"""Keyboard navigation and journal-backed agent lists for the terminal."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from rich.cells import cell_len
from rich.segment import Segment
from rich.style import Style
from synth_code.conversation import _wrapped
from synth_code.side_panel import ADVISOR_AGENT, profile_side_agents
from synth_code.slash import public_role
from synth_code.view import fit_cells
from synth_code.wire import SideTurnPhase

from .panels import SidePanels
from .playbook_view import PlaybookView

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


@dataclass
class Agent:
    name: str
    group: str
    state: str
    goal: str = ""
    parent: str = ""
    result: str = ""
    finding: int = 0
    history: deque = field(default_factory=lambda: deque(maxlen=64))
    closed: bool = False
    activity: str = ""
    model: str = ""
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

    def finish_timing(self, at: str | None) -> None:
        if self.started_at is not None and at and self.elapsed_ms is None:
            elapsed = datetime.fromisoformat(at) - self.started_at
            if elapsed.days >= 0:
                self.elapsed_ms = elapsed // _MILLISECOND

    def task_heading(self, width: int, *, label: bool = False, cursor: str = ""):
        mark, style = _TASK_STYLES.get(self.state, ("◇", "muted"))
        title = f"Subagent {self.name}" if label else self.name
        tail = f" · {self.state}"
        if self.elapsed_ms is not None and (
            self.closed or self.state in ("Failed", "Timed out", "Budget exceeded", "Cancelled")
        ):
            if self.elapsed_ms < 1000:
                tail += f" · {self.elapsed_ms} ms"
            else:
                minutes, seconds = divmod(self.elapsed_ms // 1000, 60)
                tail += f" · {minutes}m {seconds}s" if minutes else f" · {seconds}s"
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
        if self.last_inference_at is None:
            return "No inference recorded"
        instant = datetime.fromisoformat(self.last_inference_at).astimezone()
        return f"Last inference {instant:%b %d %H:%M:%S}"

    def side_heading(
        self, width: int, model: str, *, cursor: str = "", show_time: bool = False
    ) -> list[tuple[str, str]]:
        mark, style = _TASK_STYLES[self.state]
        state = "Decision pending" if self.state == "Waiting for a decision" else self.state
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
            text = self.result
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

    def restore_snapshot(self, profile: dict, activity: list[dict]) -> None:
        self._profile(profile)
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
            if agent is None or agent.group != "side" or agent.closed:
                continue
            if row["inference_at"] is not None:
                self._observe_inference(agent, row["inference_at"], row["inference_summary"])
            if model := row.get("model"):
                agent.model = " · ".join(filter(None, (model, row.get("effort"))))
            phase = SideTurnPhase(row["phase"])
            if phase is SideTurnPhase.COMPLETE:
                agent.state = self._ready_state(key)
                continue
            agent.state = phases[phase]
            if phase in {SideTurnPhase.RUNNING, SideTurnPhase.STOPPING, SideTurnPhase.AWAITING_APPROVAL}:
                agent.turn = row["turn"]
                self.turns[agent.turn] = key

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
        unread = [agent.name for key, agent in self.agents.items() if self.unread(key)]
        if len(unread) == 1:
            return f"{summary} · {unread[0]} · new finding"
        if unread:
            return f"{summary} · {len(unread)} with findings"
        return summary

    @staticmethod
    def _observe_inference(agent: Agent, at: str, summary: str | None) -> None:
        agent.last_inference_at = at
        agent.last_inference_summary = summary[:256] if summary is not None else ""

    def observe(self, event):
        kind, data = event["kind"], event["payload"]
        turn = event.get("turn")
        if self.side_panels.observe(kind, data):
            return
        if kind == "core.profile.active":
            self._profile(data["config"])
        elif kind == "config.changed" and data["field"] == "profile":
            self._profile(data["to"]["config"])
        elif kind == "node.opened" and data["class"] in {"side", "subagent"}:
            node = data["node"]
            group = "side" if data["class"] == "side" else "subagents"
            self.agents[node] = Agent(
                data.get("display_name") or node,
                group,
                "Ready",
                data.get("goal") or "",
                public_role(data.get("parent")),
                opened_by_turn=data.get("opened_by_turn"),
                tool_id=data.get("tool_id"),
                playbook=node if group == "side" else None,
            )
        elif kind in {"node.status", "node.closed"}:
            agent = self.agents.get(data["node"])
            if agent is not None:
                agent.state = data.get("status_label") or _STATUS[data["status"]]
                if kind == "node.closed":
                    agent.closed = True
                    agent.result = data.get("summary") or agent.result
                    agent.finish_timing(event.get("at"))
        elif kind == "turn.reserved":
            turn_id = turn or data.get("id")
            self._reserve(turn_id, data, event.get("at"))
            if self.advisor_delivery is not None and data["role"] == "core" and turn_id:
                inbox = (row["event"] for row in data.get("inbox", ()))
                self.advisor_delivery.observe_request(turn_id, 0, inbox)
        elif kind == "agent.message":
            self._message(data, event["seq"])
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
        self._advisor(config)
        self.profile_rows = profile_side_agents(config)
        for name, key in self.profile_rows.items():
            if key not in self.agents:
                self.agents[key] = Agent(name[:1].upper() + name[1:], "side", "Ready", playbook=name)
                self.profile_keys.add(key)
            self.agents[key].enabled = True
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
        agent.model = " · ".join(filter(None, (data.get("model"), data.get("effort"))))
        agent.activity, agent.active_tool, agent.tool = "", None, None
        if agent.group == "side":
            agent.state = "Running"

    def _message(self, data, seq):
        sender, recipient, text = data["from"], data["to"], data["summary"]
        if not text:
            return
        if sender == ADVISOR_PLAYBOOK and recipient == "core" and data.get("mode") == "queue":
            self.advisor_delivery = AdvisorDelivery(seq, text)
        if agent := self.agents.get(self.profile_rows.get(sender, sender)):
            if not agent.closed:
                agent.result = text
            agent.history.append(("detail", f"To {public_role(recipient)} · {text}"))
            if agent.group == "side":
                agent.finding = seq
        if agent := self.agents.get(self.profile_rows.get(recipient, recipient)):
            agent.history.append(("detail", f"From {public_role(sender)} · {text}"))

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
        if kind == "tool.started":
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
                agent.state = (
                    self._ready_state(role)
                    if outcome_kind == "completed"
                    else _SIDE_OUTCOME_STATES.get(outcome_kind, "Status unavailable")
                )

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

    def title(self, *, width: int | None = None) -> str:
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
        return sorted(
            (key for key, a in self.agents.items() if a.group == self.group and a.enabled),
            key=lambda key: (not self.unread(key), self.agents[key].closed),
        )

    def unread(self, key):
        return self.agents[key].finding > self.seen.get(key, 0)

    def open(self, group, *, finding=False):
        self.group, self.detail, self.offset = group, False, 0
        self.focused = bool(group)
        self.selected = next(iter(self.members()), None)
        if finding and self.selected and self.unread(self.selected):
            self.enter()

    def move(self, step):
        keys = self.members()
        if keys:
            index = keys.index(self.selected) if self.selected in keys else 0
            self.selected = keys[max(0, min(len(keys) - 1, index + step))]

    def enter(self):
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

    def pick_revision(self, step: int, *, older: bool) -> None:
        if self.detail and (view := self.playbooks.get(self.selected)) is not None:
            view.pick(step, older=older)

    def back(self):
        if self.detail:
            self.detail, self.offset = False, 0
        else:
            self.open(None)

    def rows(self, _events, width, capacity, advisor_model="", *, side_models=None):
        keys = self.members()
        models = side_models if side_models is not None else {"side": advisor_model}
        panels = self.side_panels.rows(width) if self.group == "side" else []
        if not keys:
            return [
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
            lines = [] if task else [
                ("brand", " · ".join(filter(None, (
                    agent.name, agent.state, agent.side_model(models.get(self.selected, "")),
                ))))
            ]
            if not task:
                lines.append(("muted", agent.inference_label()))
                if agent.last_inference_summary and agent.last_inference_summary != agent.result:
                    lines.append(("detail", agent.last_inference_summary))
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
                lines.append(("detail", delivery.text))
            elif agent.result:
                result_style = (
                    "error"
                    if task and agent.state in {"Blocked", "Failed"}
                    else "status"
                )
                result = (
                    agent.result
                    if result_style == "error"
                    else "Result · " + agent.result
                )
                lines.append((result_style, result))
            if task:
                lines.append(("muted", "Assigned by " + agent.parent))
            if agent.state == "Running" and agent.activity:
                lines.append(("side", agent.activity))
            if agent.tool:
                tool_heading, preview = agent.tool
                if agent.state != "Running" or tool_heading != agent.activity:
                    lines.append(("detail", tool_heading))
                lines.extend(("muted", "  │ " + line) for line in preview)
            lines.extend(agent.history)
            rows = heading + [
                (style, row) for style, text in lines for row in _wrapped(text, width)
            ]
            if not task and (view := self.playbooks.get(self.selected)) is not None:
                rows += view.rows(width, _wrapped)
            return rows
        rows = []
        active_row = 0
        for key in keys:
            agent = self.agents[key]
            selected = key == self.selected
            if selected:
                active_row = len(rows)
            marker = "› " if selected else "  "
            if self.group == "subagents":
                rows.extend(agent.task_preview(width, cursor=marker))
                continue
            rows.extend(agent.side_heading(width, agent.side_model(models.get(key, "")), cursor=marker))
            rows.append(("muted", "    " + _preview(agent.inference_label(), width - 4)))
            if agent.playbook == ADVISOR_PLAYBOOK and (delivery := self.advisor_delivery):
                rows.append(("status", "  └ " + _preview(delivery.label, width - 4)))
            preview = agent.activity or agent.result or agent.goal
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
