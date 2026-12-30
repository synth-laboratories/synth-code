"""An automation as the runtime reports it: closed enums and frozen rows, no wire handling."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .command_network import CommandNetwork

__all__ = [
    "Action",
    "AutomationAction",
    "AutomationKind",
    "AutomationReceipt",
    "AutomationRefusal",
    "AutomationRow",
    "AutomationState",
    "Better",
    "Cause",
    "CauseKind",
    "CheckDefinition",
    "Comparison",
    "Condition",
    "ConditionKind",
    "ControlState",
    "DagDefinition",
    "Definition",
    "Event",
    "EventDefinition",
    "EventKind",
    "Every",
    "HistoryEvent",
    "HistoryRow",
    "Job",
    "JobOutcome",
    "LastRun",
    "MachineDefinition",
    "MachineState",
    "MissedPolicy",
    "NoAction",
    "Outcome",
    "PanelDefinition",
    "RunCommand",
    "RunOutcome",
    "ScheduleDefinition",
    "Snapshot",
    "Source",
    "SourceKind",
    "StateReason",
    "StateReasonCode",
    "StateSpec",
    "StepRow",
    "StepSpec",
    "StepState",
    "Transition",
    "UnreadableDefinition",
    "Wake",
]


class AutomationKind(StrEnum):
    PANEL = "panel"
    CHECK = "check"
    SCHEDULE = "schedule"
    EVENT = "event"
    STATE_MACHINE = "state_machine"
    DAG = "dag"
    UNREADABLE = "unreadable"
    """Stored in a form this runtime cannot read. Only its name is known."""


class AutomationState(StrEnum):
    RUNNING = "running"
    WAITING = "waiting"
    STALE = "stale"
    PAUSED = "paused"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AutomationAction(StrEnum):
    """An owner's control, as `automation.control` takes it."""

    PAUSE = "pause"
    RESUME = "resume"
    RUN_NOW = "run_now"
    CANCEL = "cancel"
    REMOVE = "remove"


class AutomationRefusal(StrEnum):
    """Why the runtime did not take a control. Each one means nothing was applied."""

    NOT_FOUND = "automation_not_found"
    REVISION_CHANGED = "automation_revision_changed"
    CONTROL_INVALID = "automation_control_invalid"
    ALREADY_PAUSED = "automation_already_paused"
    ALREADY_ACTIVE = "automation_already_active"
    ALREADY_FINISHED = "automation_already_finished"
    OPERATION_CONFLICT = "automation_operation_conflict"
    ID_IN_USE = "automation_id_in_use"
    PANEL_ALREADY_LINKED = "automation_panel_already_linked"
    RUN_NOW_UNAVAILABLE = "automation_run_now_unavailable"
    CANCEL_UNAVAILABLE = "automation_cancel_unavailable"
    UNREADABLE = "automation_unreadable"
    SCHEDULE_UNAVAILABLE = "automation_schedule_unavailable"


class StateReasonCode(StrEnum):
    """Why an automation is stale, failed or ended."""

    STEP_FAILED = "step_failed"
    TRANSITION_LIMIT_REACHED = "transition_limit_reached"
    CHECK_REMOVED = "check_removed"
    PANEL_CLOSED = "panel_closed"
    SCHEDULE_OVERDUE = "schedule_overdue"
    SOURCE_SILENT = "source_silent"
    TIME_ZONE_UNAVAILABLE = "time_zone_unavailable"
    TIME_ZONE_UNREADABLE = "time_zone_unreadable"
    SCHEDULE_INVALID = "schedule_invalid"
    UNREADABLE = "unreadable"
    SET_ASIDE = "set_aside"
    COMMAND_OUTCOME_UNKNOWN = "command_outcome_unknown"


class RunOutcome(StrEnum):
    QUEUED = "queued"
    STARTED = "started"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


class StepState(StrEnum):
    WAITING = "waiting"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class HistoryEvent(StrEnum):
    DEPLOYED = "deployed"
    REVISED = "revised"
    PAUSED = "paused"
    RESUMED = "resumed"
    REMOVED = "removed"
    CANCELLED = "cancelled"
    TRANSITIONED = "transitioned"
    FINISHED = "finished"
    FAILED = "failed"


class CauseKind(StrEnum):
    OWNER = "owner"
    APPROVAL = "approval"
    DUE = "due"
    EVENT = "event"
    RUN_NOW = "run_now"
    STEP = "step"


class MissedPolicy(StrEnum):
    RUN_ONCE = "run_once"
    SKIP = "skip"


class EventKind(StrEnum):
    JOB_SETTLED = "job_settled"
    TURN_SETTLED = "turn_settled"
    SOURCE_FACT = "source_fact"
    MONITOR_FIRED = "monitor_fired"


class JobOutcome(StrEnum):
    ANY = "any"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class SourceKind(StrEnum):
    PANEL = "panel"
    GLYPH = "glyph"
    JOB = "job"
    HILLCLIMB = "hillclimb"
    JOURNAL = "journal"
    FILE = "file"
    PROBE = "probe"


class ConditionKind(StrEnum):
    CHANGED = "changed"
    STALE = "stale"
    THRESHOLD = "threshold"
    NEW_BEST = "new_best"
    REGRESSED = "regressed"
    RATE = "rate"
    COUNT = "count"
    SHAPE_CHANGED = "shape_changed"
    FINISHED = "finished"
    FAILED = "failed"
    OUTCOME = "outcome"


class Comparison(StrEnum):
    GT = "gt"
    GE = "ge"
    LT = "lt"
    LE = "le"


class Better(StrEnum):
    HIGHER = "higher"
    LOWER = "lower"


class Outcome(StrEnum):
    """The producer outcome a check's `outcome` condition names."""

    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    IN_DOUBT = "in_doubt"


@dataclass(frozen=True, slots=True)
class Job:
    argv: tuple[str, ...] | None
    command: str | None
    cwd: str
    timeout_seconds: int
    writes: tuple[str, ...]
    network: CommandNetwork


@dataclass(frozen=True, slots=True)
class NoAction:
    pass


@dataclass(frozen=True, slots=True)
class Wake:
    role: str
    note: str


@dataclass(frozen=True, slots=True)
class RunCommand:
    job: Job


Action = NoAction | Wake | RunCommand


@dataclass(frozen=True, slots=True)
class Event:
    kind: EventKind
    outcome: JobOutcome | None = None
    role: str | None = None
    source: str | None = None
    fact_kind: str | None = None
    monitor_id: str | None = None


@dataclass(frozen=True, slots=True)
class Source:
    kind: SourceKind
    name: str


@dataclass(frozen=True, slots=True)
class Condition:
    kind: ConditionKind
    after_ms: int | None = None
    field: str | None = None
    comparison: Comparison | None = None
    better: Better | None = None
    value: float | None = None
    low: float | None = None
    high: float | None = None
    at_least: int | None = None
    counted: str | None = None
    disposition: Outcome | None = None


@dataclass(frozen=True, slots=True)
class Every:
    """How often a check reads; `None` reads on each commit."""

    interval_ms: int | None


@dataclass(frozen=True, slots=True)
class PanelDefinition:
    source: str
    view: str
    panel_id: str
    monitor_id: str | None


@dataclass(frozen=True, slots=True)
class CheckDefinition:
    source: Source
    condition: Condition
    every: Every
    cooldown_ms: int
    then: Action


@dataclass(frozen=True, slots=True)
class ScheduleDefinition:
    cron: str
    time_zone: str
    missed: MissedPolicy
    then: Action


@dataclass(frozen=True, slots=True)
class EventDefinition:
    on: Event
    then: Action


@dataclass(frozen=True, slots=True)
class StateSpec:
    name: str
    terminal: bool


@dataclass(frozen=True, slots=True)
class Transition:
    source: str
    on: Event
    target: str
    then: Action


@dataclass(frozen=True, slots=True)
class MachineDefinition:
    initial: str
    states: tuple[StateSpec, ...]
    transitions: tuple[Transition, ...]
    limit: int


@dataclass(frozen=True, slots=True)
class StepSpec:
    id: str
    needs: tuple[str, ...]
    job: Job
    attempts_max: int


@dataclass(frozen=True, slots=True)
class DagDefinition:
    steps: tuple[StepSpec, ...]
    then: Action


@dataclass(frozen=True, slots=True)
class UnreadableDefinition:
    """The runtime could not read what this automation does."""


Definition = (
    PanelDefinition | CheckDefinition | ScheduleDefinition | EventDefinition | MachineDefinition | DagDefinition
    | UnreadableDefinition
)


@dataclass(frozen=True, slots=True)
class StateReason:
    code: StateReasonCode
    cause: str


@dataclass(frozen=True, slots=True)
class LastRun:
    seq: int
    at_ms: int
    outcome: RunOutcome
    missed: int
    reason: str | None
    # When its command ended; None while that is not known.
    ended_ms: int | None = None


@dataclass(frozen=True, slots=True)
class MachineState:
    current: str
    transitions_used: int
    limit: int


@dataclass(frozen=True, slots=True)
class StepRow:
    id: str
    needs: tuple[str, ...]
    state: StepState
    attempt: int
    attempts_max: int
    command: str
    reason: str | None


@dataclass(frozen=True, slots=True)
class Cause:
    """What made a change happen. A step cause names the step, or the state a machine ended in."""

    kind: CauseKind
    at_ms: int | None = None
    seq: int | None = None
    event: str | None = None
    step: str | None = None
    attempt: int | None = None


@dataclass(frozen=True, slots=True)
class HistoryRow:
    seq: int
    at_ms: int
    event: HistoryEvent
    source: str | None
    target: str | None
    cause: Cause
    outcome: RunOutcome | None
    missed: int
    reason: str | None
    ended_ms: int | None = None


@dataclass(frozen=True, slots=True)
class ControlState:
    action: AutomationAction
    refusal: AutomationRefusal | None

    @property
    def allowed(self) -> bool:
        return self.refusal is None


@dataclass(frozen=True, slots=True)
class AutomationRow:
    id: str
    label: str
    owner_role: str
    revision: int
    kind: AutomationKind
    state: AutomationState
    state_reason: StateReason | None
    definition: Definition
    next_run_ms: int | None
    last_run: LastRun | None
    last_checked_ms: int | None
    machine: MachineState | None
    steps: tuple[StepRow, ...]
    history: tuple[HistoryRow, ...]
    controls: tuple[ControlState, ...]
    # The journal event at which it stands in the conversation; None from a runtime that does not say.
    created_seq: int | None = None
    # What the agent said it is for; None where it said nothing.
    purpose: str | None = None


@dataclass(frozen=True, slots=True)
class Snapshot:
    run: str
    observed_at_ms: int
    automations: tuple[AutomationRow, ...]

    def find(self, automation_id: str) -> AutomationRow | None:
        return next((row for row in self.automations if row.id == automation_id), None)


@dataclass(frozen=True, slots=True)
class AutomationReceipt:
    """What `automation.control` and `automation.link` saved."""

    run: str
    automation_id: str
    revision: int
    action: str
    operation: str
    state: str
    seq: int
