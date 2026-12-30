"""An automation as it stands in the conversation: what it does in one line, where it is now, and its steps as a graph.

Both clients show these words. The states and their words are those of the list (`automation_words.py`); nothing here
says more than the runtime reported.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from .automation_model import (
    Action,
    AutomationRow,
    AutomationState,
    CheckDefinition,
    Condition,
    ConditionKind,
    DagDefinition,
    Event,
    EventDefinition,
    EventKind,
    HistoryEvent,
    Job,
    MachineDefinition,
    NoAction,
    PanelDefinition,
    RunCommand,
    ScheduleDefinition,
    StepRow,
    StepState,
    UnreadableDefinition,
    Wake,
)
from .automation_times import LocalClock, due_text, moment_text, schedule_words
from .automation_words import (
    STATE_LABEL,
    STEP_LABEL,
    condition_words,
    event_words,
    outcome_words,
    panel_name,
    plain,
    reason_words,
    role_name,
    source_words,
)
from .tool_call_paths import command_subject

__all__ = ["CardView", "GraphNode", "Made", "NodeState", "card_view", "made_by_event"]

CHECK_ID: Final = "monitor:"  # The runtime's form of a check's id (src/automations/projection/watches.rs).


class NodeState(StrEnum):
    """How one node of the graph stands: a step's own state, or the place of a state machine."""

    WAITING = "waiting"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"
    CURRENT = "current"
    STATE = "state"


# A state machine reports the state it is in and no more, so its other states have no word.
_PLACE_LABEL: Final[Mapping[NodeState, str]] = {NodeState.CURRENT: "Now", NodeState.STATE: ""}
_WHOLE_TIMES: Final = ("Every ", "Weekdays", "Weekends")
# Conditions that are a verb of their own: `the job finishes`. The others are what a source has.
_VERBS: Final = frozenset({
    ConditionKind.CHANGED, ConditionKind.FINISHED, ConditionKind.FAILED, ConditionKind.SHAPE_CHANGED,
    ConditionKind.OUTCOME,
})


@dataclass(frozen=True, slots=True)
class GraphNode:
    """AFTER are the places of the nodes that lead here."""

    name: str
    state: NodeState
    after: tuple[int, ...]

    @property
    def word(self) -> str:
        return _PLACE_LABEL[self.state] if self.state in _PLACE_LABEL else STEP_LABEL[StepState(self.state.value)]

    def to_dict(self) -> dict[str, object]:
        return {"name": self.name, "state": self.state.value, "word": self.word, "after": list(self.after)}


@dataclass(frozen=True, slots=True)
class CardView:
    """`does` never changes with the state; `now` is the last result, the next time or the current step.

    `latest` is the same without the words that fill an empty place.
    """

    created_seq: int | None
    word: str
    does: str
    now: str
    latest: str
    made_by: str
    graph: tuple[GraphNode, ...]

    def to_dict(self) -> dict[str, object]:
        return {"created_seq": self.created_seq, "word": self.word, "does": self.does, "now": self.now,
                "made_by": self.made_by, "graph": [node.to_dict() for node in self.graph]}


@dataclass(frozen=True, slots=True)
class Made:
    """An automation or check that began at event SEQ."""

    seq: int | None
    id: str
    label: str
    turn: str | None = None


def made_by_event(event: Mapping[str, object]) -> Made | None:
    """What an event of the journal added: an automation that the owner approved or linked, or a check of an agent."""
    data = event["payload"]
    match event["kind"], data:
        case "automation.changed", {"event": HistoryEvent.DEPLOYED.value, "automation": str(name), "label": str(label)}:
            return Made(event["seq"], name, plain(label), event.get("turn"))
        case "monitor.created", {"monitor": {"id": str(name)}}:
            return Made(event["seq"], CHECK_ID + name, plain(name), event.get("turn"))
    return None


def card_view(row: AutomationRow, names: Mapping[str, str], clock: LocalClock) -> CardView:
    latest = " · ".join(_now(row, clock))
    return CardView(
        created_seq=row.created_seq, word=STATE_LABEL[row.state], does=_does(row, names, clock),
        now=latest or f"Made by {role_name(row.owner_role)}", latest=latest,
        made_by=role_name(row.owner_role), graph=_graph(row))


def _does(row: AutomationRow, names: Mapping[str, str], clock: LocalClock) -> str:
    if row.purpose is not None and (said := plain(row.purpose)):
        return said
    match row.definition:
        case PanelDefinition(panel_id=panel_id):
            return f"Follows {panel_name(panel_id, names)}"
        case CheckDefinition(source=source, condition=condition, then=Wake()) if condition.kind is ConditionKind.FINISHED:
            return f"Watches {source_words(source, names)} until it finishes"
        case CheckDefinition(source=source, condition=condition, then=then):
            return f"{_acts(then, 'Watches')} when {source_words(source, names)} {_condition(condition, source.kind)}"
        case ScheduleDefinition(cron=cron, time_zone=zone, then=then):
            return f"{_acts(then, 'Keeps time')} {_time(schedule_words(cron, zone, clock))}"
        case EventDefinition(on=on, then=then):
            return f"{_acts(then, 'Notes it')} {_event(on, names)}"
        case MachineDefinition(initial=initial, states=states):
            return f"{_count(len(states), 'state')}, starts in {plain(initial)}"
        case DagDefinition(steps=steps, then=then):
            runs = f"Runs {_count(len(steps), 'step')}"
            return runs if isinstance(then, NoAction) else f"{runs}, then {_lower(_acts(then, ''))}"
        case UnreadableDefinition():
            return "Definition not readable"


def _acts(action: Action, nothing: str) -> str:
    match action:
        case Wake(role=role):
            return f"Wakes {role_name(role)}"
        case RunCommand(job=job):
            return f"Runs {_command(job)}"
        case NoAction():
            return nothing


def _command(job: Job) -> str:
    text = job.command if job.command is not None else " ".join(job.argv or ())
    return plain(command_subject(text) or "a command")


def _lower(words: str) -> str:
    return words[:1].lower() + words[1:]


def _time(words: str) -> str:
    """The same time in the person's zone goes in brackets, inside a sentence."""
    first, apart, other = words.partition(" · ")
    words = f"{first} ({other})" if apart else words
    return _lower(words) if words.startswith(_WHOLE_TIMES) else f"at {words}"


def _event(on: Event, names: Mapping[str, str]) -> str:
    """`when a job ends`, `when Core's turn ends`."""
    match on.kind:
        case EventKind.JOB_SETTLED:
            return f"when a {_lower(event_words(on, names))}"
        case EventKind.TURN_SETTLED:
            return f"when the {event_words(on, names)}"
        case EventKind.SOURCE_FACT | EventKind.MONITOR_FIRED:
            return f"on {event_words(on, names)}"


def _condition(condition: Condition, source: object) -> str:
    words = condition_words(condition, source)
    return words if condition.kind in _VERBS else f"has {words}"


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _now(row: AutomationRow, clock: LocalClock) -> list[str]:
    if row.state_reason is not None:
        return [reason_words(row.state_reason)]
    match row.definition:
        case DagDefinition():
            return _progress(row.steps)
        case MachineDefinition() if row.machine is not None:
            return [plain(row.machine.current), f"{row.machine.transitions_used} of {row.machine.limit} moves"]
    due = [due_text(row.next_run_ms, clock.now_ms, clock.zone)] if (
        row.next_run_ms is not None and row.state is AutomationState.WAITING) else []
    if row.last_run is not None:
        run = row.last_run
        when = moment_text(run.at_ms if run.ended_ms is None else run.ended_ms, clock.now_ms, clock.zone)
        # A check only wakes its agent, so that it did is the whole result.
        fired = isinstance(row.definition, CheckDefinition) and isinstance(row.definition.then, Wake)
        return [*due, f"Condition met {when}" if fired else f"Last run {outcome_words(run.outcome, run.reason).lower()} {when}"]
    if row.last_checked_ms is not None:
        return [*due, f"Last check {moment_text(row.last_checked_ms, clock.now_ms, clock.zone)}"]
    return due or ([] if isinstance(row.definition, PanelDefinition | UnreadableDefinition) else ["No run yet"])


def _progress(steps: Sequence[StepRow]) -> list[str]:
    done = f"{sum(step.state is StepState.DONE for step in steps)} of {len(steps)} done"
    running = [plain(step.id) for step in steps if step.state is StepState.RUNNING]
    return [done, ", ".join(running)] if running else [done]


def _graph(row: AutomationRow) -> tuple[GraphNode, ...]:
    match row.definition:
        case DagDefinition():
            places = {step.id: place for place, step in enumerate(row.steps)}
            return tuple(
                GraphNode(plain(step.id), NodeState(step.state.value), tuple(places[need] for need in step.needs if need in places))
                for step in row.steps)
        case MachineDefinition(initial=initial, states=named, transitions=moves) if row.machine is not None:
            # The graph is drawn from where the machine starts.
            states = sorted(named, key=lambda state: state.name != initial)
            places = {state.name: place for place, state in enumerate(states)}
            return tuple(
                GraphNode(
                    plain(state.name), NodeState.CURRENT if state.name == row.machine.current else NodeState.STATE,
                    tuple(sorted({places[move.source] for move in moves
                                  if move.target == state.name and move.source != state.name and move.source in places})))
                for state in states)
        case _:
            return ()
