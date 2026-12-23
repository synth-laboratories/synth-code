"""What an automation approval card shows: every command and when it runs, before the owner decides."""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from .approval_marks import visible
from .automation_model import (
    Action,
    AutomationKind,
    CheckDefinition,
    DagDefinition,
    Definition,
    EventDefinition,
    Job,
    MachineDefinition,
    NoAction,
    PanelDefinition,
    RunCommand,
    ScheduleDefinition,
    SourceKind,
    Transition,
    UnreadableDefinition,
    Wake,
)
from .automation_times import LocalClock, schedule_words
from .automation_view import NO_NAMES
from .automation_wire import AutomationError, decode_definition
from .automation_words import (
    KIND_LABEL,
    MISSED_LABEL,
    event_words,
    job_command,
    panel_name,
    role_name,
    watch_words,
)
from .command_card import limit_words

__all__ = ["AutomationProposal", "automation_proposal"]

_FIELDS: Final = frozenset({"op", "actor", "automation_id", "revision", "label", "definition"})


class CardOp(StrEnum):
    """The change an agent asks for. The owner's own controls need no card."""

    DEPLOY = "deploy"
    REVISE = "revise"
    PAUSE = "pause"
    RESUME = "resume"
    REMOVE = "remove"


_OP_LABEL: Final = {
    CardOp.DEPLOY: "Add",
    CardOp.REVISE: "Change",
    CardOp.PAUSE: "Pause",
    CardOp.RESUME: "Resume",
    CardOp.REMOVE: "Remove",
}


@dataclass(frozen=True, slots=True)
class AutomationProposal:
    op: CardOp
    actor: str
    label: str
    kind: AutomationKind
    definition: Definition
    clock: LocalClock

    @property
    def title(self) -> str:
        """`Add automation`."""
        return f"{_OP_LABEL[self.op]} automation"

    @property
    def summary(self) -> str:
        """`Nightly eval · Every day at 9:00 AM`."""
        trigger = _trigger(self.definition, self.clock)
        return visible(" · ".join((self.label, *(_first_words(self.definition, value) for _, value in trigger[:1]))))

    def acts(self) -> list[str]:
        """What it will do, first on the card: every command with what it may touch, then whom it wakes."""
        match self.definition:
            case CheckDefinition(then=then) as check:
                # The watched command runs too, so the card names it exactly.
                probe = [f"Checks with · $ {check.source.name}"] if check.source.kind is SourceKind.PROBE else []
                rows = [*_first(then), *probe]
            case EventDefinition(then=then) | ScheduleDefinition(then=then):
                rows = _first(then)
            case DagDefinition(steps=steps, then=then):
                rows = []
                for step in steps:
                    after = f" · after {', '.join(step.needs)}" if step.needs else ""
                    rows += [f"Step {step.id}{after}{_tries(step.attempts_max)}", *_job(step.job)]
                rows += _then(then)
            case MachineDefinition() as machine:
                rows = [row for edge in machine.transitions if (then := _then(edge.then)) for row in (_edge(edge), *then)]
            case PanelDefinition() | UnreadableDefinition():
                rows = []
        return [visible(row) for row in rows]

    def lines(self) -> list[str]:
        """`acts`, then When or Watches, Missed, the moves that only change the state, the kind and who asks."""
        rows = [f"{label} · {value}" for label, value in _trigger(self.definition, self.clock)]
        match self.definition:
            case ScheduleDefinition(missed=missed):
                rows.append(f"Missed · {MISSED_LABEL[missed]}")
            case MachineDefinition() as machine:
                rows = [*(_edge(edge) for edge in machine.transitions if not _then(edge.then)), *rows]
        return [*self.acts(), *map(visible, (*rows, f"{KIND_LABEL[self.kind]} · asked by {role_name(self.actor)}"))]


def _first_words(definition: Definition, value: str) -> str:
    """The trigger's value where no label stands before it: a bare `2` or `building` says nothing there."""
    match definition:
        case DagDefinition(steps=steps):
            return "1 step" if len(steps) == 1 else f"{value} steps"
        case MachineDefinition():
            return f"starts in {value}"
        case _:
            return value


def _tries(count: int) -> str:
    """Only a step that may run again says how often."""
    return "" if count == 1 else f" · up to {count} tries"


def _trigger(definition: Definition, clock: LocalClock) -> list[tuple[str, str]]:
    match definition:
        case PanelDefinition(panel_id=panel_id):
            return [("Panel", panel_name(panel_id, NO_NAMES))]
        case CheckDefinition() as check:
            return [("Watches", watch_words(check, NO_NAMES))]
        case ScheduleDefinition() as schedule:
            return [("When", schedule_words(schedule.cron, schedule.time_zone, clock))]
        case EventDefinition() as event:
            return [("When", event_words(event.on, NO_NAMES))]
        case MachineDefinition() as machine:
            names = " · ".join(state.name + (" (end)" if state.terminal else "") for state in machine.states)
            return [("Starts in", machine.initial), ("States", names), ("Moves", f"at most {machine.limit}")]
        case DagDefinition(steps=steps):
            return [("Steps", str(len(steps)))]
        case UnreadableDefinition():
            return []


def _edge(edge: Transition) -> str:
    return f"{edge.source} → {edge.target} · {event_words(edge.on, NO_NAMES)}"


def _then(action: Action) -> list[str]:
    """What follows a step or a move, under it."""
    match action:
        case NoAction():
            return []
        case Wake(role=role, note=note):
            return [f"Then · Wake {role_name(role)}" + (f" · {note}" if note else "")]
        case RunCommand(job=job):
            return _job(job)


def _first(action: Action) -> list[str]:
    """The one thing an automation does, as the first rows of its card: a command reads as on a command card."""
    return [row.removeprefix("Then · ").strip() for row in _then(action)]


def _job(job: Job) -> list[str]:
    """The two rows of a command card, under the step or the move that starts it."""
    return [f"  {job_command(job)}",
            f"  {limit_words(job.cwd, job.timeout_seconds, job.writes, network=job.network)}"]


def automation_proposal(content: str, clock: LocalClock | None = None) -> AutomationProposal | None:
    """Decode a card's body; `None` when it is not the shape the runtime writes. No CLOCK is this computer's now."""
    try:
        body = json.loads(content)
    except json.JSONDecodeError:
        return None
    if not isinstance(body, dict) or body.keys() != _FIELDS or body["op"] not in CardOp.__members__.values():
        return None
    actor, label, revision = body["actor"], body["label"], body["revision"]
    if (
        not all(isinstance(value, str) and value for value in (actor, label, body["automation_id"]))
        or type(revision) is not int
    ):
        return None
    try:
        kind, definition = decode_definition(body["definition"])
    except AutomationError:
        return None
    return AutomationProposal(CardOp(body["op"]), actor, label, kind, definition, clock or LocalClock.here())
