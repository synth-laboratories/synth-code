"""Automations as both clients show them: finished words, no digest, revision, cursor or trigger key.

The terminal renders these rows; the Mac app decodes `to_dict` and shows the same text. An
automation's `id` stays only as the address a control is sent to.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import tzinfo
from types import MappingProxyType
from typing import Final

from .automation_inline import CardView, card_view
from .automation_model import (
    Action,
    AutomationAction,
    AutomationRow,
    AutomationState,
    CheckDefinition,
    DagDefinition,
    Definition,
    EventDefinition,
    HistoryEvent,
    HistoryRow,
    LastRun,
    MachineDefinition,
    MachineState,
    NoAction,
    PanelDefinition,
    RunCommand,
    RunOutcome,
    ScheduleDefinition,
    Snapshot,
    StateReasonCode,
    StepRow,
    StepState,
    UnreadableDefinition,
    Wake,
)
from .automation_standing import StandingView, standing_view
from .automation_times import LocalClock, due_text, moment_text, schedule_words
from .automation_words import (
    KIND_LABEL,
    MISSED_LABEL,
    STATE_LABEL,
    STEP_LABEL,
    action_words,
    control_label,
    event_words,
    free_text,
    history_words,
    missed_words,
    outcome_words,
    panel_name,
    plain,
    reason_words,
    refusal_label,
    role_name,
    watch_words,
)

__all__ = [
    "AutomationsView",
    "ControlView",
    "DetailView",
    "Fact",
    "HistoryView",
    "MachineView",
    "RowView",
    "StateView",
    "StepView",
    "view_automations",
]

VIEW_SCHEMA: Final = "synth.automations.v1"
_ARROW: Final = " → "


@dataclass(frozen=True, slots=True)
class RowView:
    id: str
    label: str
    title: str
    kind: str
    state: AutomationState
    badge: str

    @property
    def state_word(self) -> str:
        """The state itself: a waiting schedule's BADGE is when it is due."""
        return STATE_LABEL[self.state]

    @property
    def alert(self) -> bool:
        return self.state in (AutomationState.FAILED, AutomationState.STALE)

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id, "label": self.label, "title": self.title, "kind": self.kind,
            "state": self.state.value, "badge": self.badge, "alert": self.alert,
        }


@dataclass(frozen=True, slots=True)
class Fact:
    """One labelled line of the detail: `Next run · 9:00 AM`."""

    label: str
    value: str

    def to_dict(self) -> dict[str, object]:
        return {"label": self.label, "value": self.value}


@dataclass(frozen=True, slots=True)
class StepView:
    name: str
    state: StepState
    badge: str
    command: str
    detail: str

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name, "state": self.state.value, "badge": self.badge, "command": self.command,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class StateView:
    name: str
    current: bool
    terminal: bool

    def to_dict(self) -> dict[str, object]:
        return {"name": self.name, "current": self.current, "terminal": self.terminal}


@dataclass(frozen=True, slots=True)
class MachineView:
    used: str
    limit_reached: bool
    states: tuple[StateView, ...]
    transitions: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "used": self.used, "limit_reached": self.limit_reached,
            "states": [state.to_dict() for state in self.states], "transitions": list(self.transitions),
        }


@dataclass(frozen=True, slots=True)
class HistoryView:
    what: str
    why: tuple[str, ...]
    ending: str
    when: str

    @property
    def text(self) -> str:
        return " · ".join((self.what, *self.why))

    def to_dict(self) -> dict[str, object]:
        return {"text": self.text, "outcome": self.ending, "when": self.when}


@dataclass(frozen=True, slots=True)
class ControlView:
    action: AutomationAction
    label: str
    allowed: bool
    refusal: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "action": self.action.value, "label": self.label, "allowed": self.allowed, "refusal": self.refusal,
        }


@dataclass(frozen=True, slots=True)
class DetailView:
    row: RowView
    facts: tuple[Fact, ...]
    steps: tuple[StepView, ...]
    machine: MachineView | None
    history: tuple[HistoryView, ...]
    controls: tuple[ControlView, ...]
    card: CardView
    # None once it has ended.
    standing: StandingView | None

    def control(self, action: AutomationAction) -> ControlView | None:
        return next((control for control in self.controls if control.action is action), None)

    def to_dict(self) -> dict[str, object]:
        return {
            "row": self.row.to_dict(),
            "facts": [fact.to_dict() for fact in self.facts],
            "steps": [step.to_dict() for step in self.steps],
            "machine": None if self.machine is None else self.machine.to_dict(),
            "history": [entry.to_dict() for entry in self.history],
            "controls": [control.to_dict() for control in self.controls],
            "card": self.card.to_dict(),
            "standing": None if self.standing is None else self.standing.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class AutomationsView:
    observed_at_ms: int
    details: tuple[DetailView, ...]

    @property
    def rows(self) -> tuple[RowView, ...]:
        return tuple(detail.row for detail in self.details)

    def detail(self, automation_id: str) -> DetailView | None:
        return next((detail for detail in self.details if detail.row.id == automation_id), None)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": VIEW_SCHEMA,
            "observed_at_ms": self.observed_at_ms,
            "automations": [detail.to_dict() for detail in self.details],
        }


NO_NAMES: Final[Mapping[str, str]] = MappingProxyType({})
# A command ends after the change that started it, and the runtime sends only the time of that change.
_COMMAND_ENDS: Final = frozenset({RunOutcome.COMPLETED, RunOutcome.FAILED, RunOutcome.UNKNOWN})
# The reasons that name a step, and how that step then stands.
_STEP_REASONS: Final[Mapping[StateReasonCode, frozenset[StepState]]] = MappingProxyType({
    StateReasonCode.STEP_FAILED: frozenset({StepState.FAILED, StepState.UNKNOWN}),
    StateReasonCode.COMMAND_OUTCOME_UNKNOWN: frozenset({StepState.UNKNOWN}),
})


def _only_start_known(outcome: RunOutcome | None, definition: object) -> bool:
    """Whether the time of a run is its start and not the end that OUTCOME names."""
    return outcome in _COMMAND_ENDS and not isinstance(getattr(definition, "then", None), NoAction)


def _runs_a_command(entry: HistoryRow, definition: Definition) -> bool:
    """Whether this change started a command, whose end is another moment than the change."""
    match definition:
        case DagDefinition():
            return True
        case MachineDefinition(transitions=moves):
            return any((move.source, move.target) == (entry.source, entry.target) and isinstance(move.then, RunCommand) for move in moves)
        case CheckDefinition(then=then) | ScheduleDefinition(then=then) | EventDefinition(then=then):
            return isinstance(then, RunCommand)
        case _:
            return False


def view_automations(snapshot: Snapshot, zone: tzinfo | None, panel_names: Mapping[str, str] = NO_NAMES) -> AutomationsView:
    """The whole drawer, as of the moment the runtime read its journal."""
    reader = _Reader(snapshot.observed_at_ms, zone, panel_names)
    return AutomationsView(snapshot.observed_at_ms, tuple(reader.detail(row) for row in snapshot.automations))


@dataclass(frozen=True, slots=True)
class _Reader:
    now_ms: int
    zone: tzinfo | None
    names: Mapping[str, str]

    def detail(self, row: AutomationRow) -> DetailView:
        card = card_view(row, self.names, LocalClock(self.now_ms, self.zone))
        return DetailView(
            row=RowView(
                id=row.id, label=plain(row.label), title=self._title(row), kind=KIND_LABEL[row.kind],
                state=row.state, badge=self._badge(row)),
            facts=tuple(Fact(label, value) for label, value in self._facts(row)),
            steps=tuple(map(_step, row.steps)),
            machine=self._machine(row.definition, row.machine),
            history=tuple(self._history(entry, row) for entry in row.history),
            controls=tuple(
                ControlView(
                    control.action, control_label(control.action), control.allowed,
                    None if control.refusal is None else refusal_label(control.refusal))
                for control in row.controls),
            card=card,
            standing=standing_view(row, card),
        )

    def _title(self, row: AutomationRow) -> str:
        label, target = plain(row.label), self._target(row)
        # `Intake → Intake` names one thing twice (qft39).
        return label if target is None or target.casefold() == label.casefold() else f"{label}{_ARROW}{target}"

    def _target(self, row: AutomationRow) -> str | None:
        match row.definition:
            case PanelDefinition(panel_id=panel_id):
                return panel_name(panel_id, self.names)
            case MachineDefinition() | UnreadableDefinition():
                return None
            case CheckDefinition(then=then) | ScheduleDefinition(then=then) | EventDefinition(then=then) | DagDefinition(
                then=then
            ):
                return _action_target(then)

    def _badge(self, row: AutomationRow) -> str:
        if (
            isinstance(row.definition, ScheduleDefinition)
            and row.state is AutomationState.WAITING
            and row.next_run_ms is not None
        ):
            return due_text(row.next_run_ms, self.now_ms, self.zone)
        return STATE_LABEL[row.state]

    def _facts(self, row: AutomationRow) -> list[tuple[str, str]]:
        # The heading of the page says the state; the facts do not say it again.
        facts = []
        if row.state_reason is not None and not _told_by_a_step(row):
            facts.append(("Reason", reason_words(row.state_reason)))
        if row.purpose is not None:
            facts.append(("Purpose", plain(row.purpose)))
        facts.append(("Made by", role_name(row.owner_role)))
        facts.extend(self._definition_facts(row.definition))
        if row.last_checked_ms is not None:
            facts.append(("Last check", self._moment(row.last_checked_ms)))
        # A plan's runs are its steps and a state machine's its moves, both listed below with their times.
        if row.last_run is not None and not isinstance(row.definition, DagDefinition | MachineDefinition):
            facts.append(("Last run", self._last_run(row.last_run, row.definition)))
        if row.next_run_ms is not None:
            facts.append(("Next run", self._moment(row.next_run_ms)))
        return facts

    def _definition_facts(self, definition: object) -> list[tuple[str, str]]:
        match definition:
            case PanelDefinition(panel_id=panel_id):
                return [("Panel", panel_name(panel_id, self.names))]
            case CheckDefinition() as check:
                return [("Watches", watch_words(check, self.names)), ("Then", action_words(check.then))]
            case ScheduleDefinition() as schedule:
                return [
                    ("When", schedule_words(schedule.cron, schedule.time_zone, LocalClock(self.now_ms, self.zone))),
                    ("Then", action_words(schedule.then)),
                    ("Missed", MISSED_LABEL[schedule.missed]),
                ]
            case EventDefinition() as event:
                return [("When", event_words(event.on, self.names)), ("Then", action_words(event.then))]
            case DagDefinition(then=then) if not isinstance(then, NoAction):
                return [("Then", action_words(then))]
            case _:
                return []

    def _last_run(self, run: LastRun, definition: object) -> str:
        ending = outcome_words(run.outcome, run.reason)
        if run.ended_ms is not None:
            said = (f"{ending} {self._moment(run.ended_ms)}",)
        elif _only_start_known(run.outcome, definition):
            said = (f"Started {self._moment(run.at_ms)}", ending)
        else:
            said = (self._moment(run.at_ms), ending)
        return " · ".join((*said, *missed_words(run.missed, None if run.outcome is RunOutcome.UNKNOWN else run.reason)))

    def _machine(self, definition: object, state: MachineState | None) -> MachineView | None:
        if not isinstance(definition, MachineDefinition) or state is None:
            return None
        return MachineView(
            used=f"{state.transitions_used} of {state.limit}",
            limit_reached=state.transitions_used >= state.limit,
            states=tuple(
                StateView(plain(spec.name), spec.name == state.current, spec.terminal) for spec in definition.states),
            transitions=tuple(
                f"{plain(edge.source)}{_ARROW}{plain(edge.target)} · {event_words(edge.on, self.names)}"
                + ("" if isinstance(edge.then, NoAction) else f" · {action_words(edge.then)}")
                for edge in definition.transitions),
        )

    def _history(self, entry: HistoryRow, row: AutomationRow) -> HistoryView:
        ran = entry.event is HistoryEvent.TRANSITIONED and _runs_a_command(entry, row.definition)
        # A move that ran nothing has no end of its own: `watching → triaging` is all that happened.
        said = entry.outcome is None or entry.outcome is RunOutcome.COMPLETED and entry.ended_ms is None and not ran
        when = self._moment(entry.at_ms if entry.ended_ms is None else entry.ended_ms)
        started = (
            not said and entry.ended_ms is None and entry.event is HistoryEvent.TRANSITIONED
            and _only_start_known(entry.outcome, row.definition))
        return HistoryView(
            *history_words(entry, row.definition, row.kind), "" if said else outcome_words(entry.outcome, entry.reason),
            f"started {when}" if started else when)

    def _moment(self, at_ms: int) -> str:
        return moment_text(at_ms, self.now_ms, self.zone)


def _action_target(action: Action) -> str | None:
    match action:
        case Wake(role=role):
            return role_name(role)
        case RunCommand():
            return "command"
        case NoAction():
            return None


def _told_by_a_step(row: AutomationRow) -> bool:
    """Whether the plan failed by a step on the same page, whose own row says how it stands and why."""
    reason = row.state_reason
    return reason is not None and reason.code in _STEP_REASONS and any(
        step.id == reason.cause and step.state in _STEP_REASONS[reason.code] for step in row.steps)


def _step(step: StepRow) -> StepView:
    parts = [f"after {', '.join(map(plain, step.needs))}"] if step.needs else []
    # A step that may run once says nothing by its count.
    if step.attempt and step.attempts_max > 1:
        parts.append(f"try {step.attempt} of {step.attempts_max}")
    if step.reason is not None:
        parts.append(free_text(step.reason))
    return StepView(plain(step.id), step.state, STEP_LABEL[step.state], f"$ {plain(step.command)}", " · ".join(parts))
