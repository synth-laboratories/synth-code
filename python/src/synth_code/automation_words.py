"""The words both clients show for an automation: its state, what it watches and does, its controls."""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from .automation_model import (
    Action,
    AutomationAction,
    AutomationKind,
    AutomationRefusal,
    AutomationState,
    Better,
    CauseKind,
    CheckDefinition,
    Comparison,
    Condition,
    ConditionKind,
    Definition,
    Event,
    EventDefinition,
    EventKind,
    Every,
    HistoryEvent,
    HistoryRow,
    Job,
    JobOutcome,
    MachineDefinition,
    MissedPolicy,
    NoAction,
    Outcome,
    RunCommand,
    RunOutcome,
    Source,
    SourceKind,
    StateReason,
    StateReasonCode,
    StepState,
    Wake,
)
from .automation_times import span_text
from .automation_wire import AutomationError
from .cells import sanitize_text
from .client import Rejected
from .labels import code_label
from .runtime_refusal import RuntimeUnreachable, RuntimeUnreachableCode

__all__ = [
    "HISTORY_LABEL",
    "KIND_LABEL",
    "MISSED_LABEL",
    "OUTCOME_LABEL",
    "STATE_LABEL",
    "STEP_LABEL",
    "ControlRefusal",
    "ControlStanding",
    "action_words",
    "condition_words",
    "control_done_text",
    "control_error_code",
    "control_error_text",
    "control_label",
    "control_refusal",
    "control_refusal_text",
    "control_standing",
    "event_words",
    "free_text",
    "history_words",
    "job_command",
    "job_words",
    "missed_words",
    "outcome_words",
    "panel_name",
    "plain",
    "reason_words",
    "refusal_label",
    "role_name",
    "source_words",
    "watch_words",
]


class ControlStanding(StrEnum):
    """What is known about a control that did not return its result."""

    REFUSED = "refused"
    UNDECIDED = "undecided"
    APPLIED = "applied"


STATE_LABEL: Final[Mapping[AutomationState, str]] = MappingProxyType({
    AutomationState.RUNNING: "Running",
    AutomationState.WAITING: "Waiting",
    AutomationState.STALE: "Stale",
    AutomationState.PAUSED: "Paused",
    AutomationState.DONE: "Done",
    AutomationState.FAILED: "Failed",
    AutomationState.CANCELLED: "Cancelled",
})
STEP_LABEL: Final[Mapping[StepState, str]] = MappingProxyType({
    StepState.WAITING: "Waiting",
    StepState.RUNNING: "Running",
    StepState.DONE: "Done",
    StepState.FAILED: "Failed",
    StepState.BLOCKED: "Blocked",
    StepState.CANCELLED: "Cancelled",
    StepState.UNKNOWN: "Outcome unknown",
})
KIND_LABEL: Final[Mapping[AutomationKind, str]] = MappingProxyType({
    AutomationKind.PANEL: "Live panel",
    AutomationKind.CHECK: "Watcher",
    AutomationKind.SCHEDULE: "Schedule",
    AutomationKind.EVENT: "Event",
    AutomationKind.STATE_MACHINE: "Moves between states",
    # "Steps" heads the list of its steps on the same page.
    AutomationKind.DAG: "Step plan",
    AutomationKind.UNREADABLE: "Not readable",
})
OUTCOME_LABEL: Final[Mapping[RunOutcome, str]] = MappingProxyType({
    RunOutcome.QUEUED: "Queued",
    RunOutcome.STARTED: "Started",
    RunOutcome.COMPLETED: "Completed",
    RunOutcome.FAILED: "Failed",
    RunOutcome.SKIPPED: "Skipped",
    RunOutcome.BLOCKED: "Blocked",
    RunOutcome.UNKNOWN: "Outcome unknown",
})
MISSED_LABEL: Final[Mapping[MissedPolicy, str]] = MappingProxyType({
    MissedPolicy.RUN_ONCE: "Run once",
    MissedPolicy.SKIP: "Skip",
})
HISTORY_LABEL: Final[Mapping[HistoryEvent, str]] = MappingProxyType({
    HistoryEvent.DEPLOYED: "Added",
    HistoryEvent.REVISED: "Revised",
    HistoryEvent.PAUSED: "Paused",
    HistoryEvent.RESUMED: "Resumed",
    HistoryEvent.REMOVED: "Removed",
    HistoryEvent.CANCELLED: "Cancelled",
    HistoryEvent.FINISHED: "Finished",
    HistoryEvent.FAILED: "Failed",
})
# The reason the runtime gives a skipped run: its time went by.
_MISSED: Final = "missed"
_CAUSE_LABEL: Final[Mapping[CauseKind, str]] = MappingProxyType({
    CauseKind.OWNER: "You",
    CauseKind.APPROVAL: "Approved",
    CauseKind.DUE: "Due",
    CauseKind.EVENT: "Event",
    CauseKind.RUN_NOW: "Run now",
    CauseKind.STEP: "All steps",
})
# What the runtime calls the journal facts an automation can wait for.
_FACT_LABEL: Final[Mapping[str, str]] = MappingProxyType({
    "turn.finished": "Turn ended",
    "job.launch.settled": "Job ended",
    "job.failed": "Job failed",
    "automation.job.settled": "Command ended",
    "monitor.fired": "Condition met",
    "source.fact": "Source updated",
})
# One fact carries both the end of a command and a source's news; what the automation waited for tells them apart.
_STREAM_FACT: Final = "glyph.event"
_STREAM_LABEL: Final[Mapping[EventKind, str]] = MappingProxyType({
    EventKind.JOB_SETTLED: "Job ended",
    EventKind.SOURCE_FACT: "Source updated",
})
_JOB_EVENT: Final[Mapping[JobOutcome, str]] = MappingProxyType({
    JobOutcome.ANY: "Job ends",
    JobOutcome.COMPLETED: "Job completes",
    JobOutcome.FAILED: "Job fails",
    JobOutcome.CANCELLED: "Job is cancelled",
})
_COMPARISON: Final[Mapping[Comparison, str]] = MappingProxyType({
    Comparison.GT: "above {}",
    Comparison.GE: "{} or more",
    Comparison.LT: "below {}",
    Comparison.LE: "{} or less",
})
_COUNTED: Final[Mapping[Comparison, str]] = MappingProxyType({
    Comparison.GT: "more than {}",
    Comparison.GE: "{} or more",
    Comparison.LT: "fewer than {}",
    Comparison.LE: "{} or fewer",
})
# What the runtime counts in a watched file (src/monitors/file_observer.rs).
_FILE_COUNT: Final[Mapping[str, str]] = MappingProxyType({
    "files": "files",
    "bytes": "bytes",
    "lines": "lines",
    "non_empty_lines": "lines with text",
    "unique_lines": "different lines",
    "records": "records",
})
_OUTCOME_CONDITION: Final[Mapping[Outcome, str]] = MappingProxyType({
    Outcome.COMPLETED: "completed",
    Outcome.CANCELLED: "cancelled",
    Outcome.FAILED: "failed",
    Outcome.IN_DOUBT: "outcome unknown",
})
_WORSE: Final[Mapping[Better, str]] = MappingProxyType({Better.HIGHER: "down", Better.LOWER: "up"})

_VERB: Final[Mapping[AutomationAction, str]] = MappingProxyType({
    AutomationAction.PAUSE: "Pause",
    AutomationAction.RESUME: "Resume",
    AutomationAction.RUN_NOW: "Run",
    AutomationAction.CANCEL: "Cancel",
    AutomationAction.REMOVE: "Remove",
})
# What was done, not the key's verb: `Open reviews · Pause` read like a hint (qft39).
_DONE: Final[Mapping[AutomationAction, str]] = MappingProxyType({
    AutomationAction.PAUSE: "Paused",
    AutomationAction.RESUME: "Resumed",
    AutomationAction.RUN_NOW: "Run started",
    AutomationAction.CANCEL: "Cancelled",
    AutomationAction.REMOVE: "Removed",
})
_STANDING_WORD: Final[Mapping[ControlStanding, str]] = MappingProxyType({
    ControlStanding.REFUSED: "refused",
    ControlStanding.UNDECIDED: "pending",
    ControlStanding.APPLIED: "applied",
})
# The runtime may have applied these; its saved receipt decides them on the next press.
_UNDECIDED: Final[Mapping[str, str]] = MappingProxyType({
    "control_reply_lost": "no reply",
    "automation_reply_invalid": "reply not readable",
    "automation_control_pending": "earlier change pending",
})
_APPLIED: Final[Mapping[str, str]] = MappingProxyType({
    "automation_list_unread": "list not updated",
})
_NOT_TAKEN: Final[Mapping[AutomationRefusal, str]] = MappingProxyType({
    AutomationRefusal.NOT_FOUND: "automation removed",
    AutomationRefusal.REVISION_CHANGED: "automation changed",
    AutomationRefusal.CONTROL_INVALID: "not available",
    AutomationRefusal.ALREADY_PAUSED: "already paused",
    AutomationRefusal.ALREADY_ACTIVE: "already active",
    AutomationRefusal.ALREADY_FINISHED: "already finished",
    AutomationRefusal.OPERATION_CONFLICT: "conflicting change",
    AutomationRefusal.ID_IN_USE: "name in use",
    AutomationRefusal.PANEL_ALREADY_LINKED: "panel already linked",
    AutomationRefusal.RUN_NOW_UNAVAILABLE: "not for this kind",
    AutomationRefusal.CANCEL_UNAVAILABLE: "not for this kind",
    AutomationRefusal.UNREADABLE: "not readable",
    AutomationRefusal.SCHEDULE_UNAVAILABLE: "time zone not readable",
})
_REFUSED: Final[Mapping[str, str]] = MappingProxyType({
    **_NOT_TAKEN,
    "automation_owner_required": "another session owns it",
    RuntimeUnreachableCode.NOT_RUNNING: "session not running",
    RuntimeUnreachableCode.CONNECT_REFUSED: "session ended",
    RuntimeUnreachableCode.ACCESS_DENIED: "session not accessible",
})
_STATE_REASON: Final[Mapping[StateReasonCode, str]] = MappingProxyType({
    StateReasonCode.STEP_FAILED: "Step failed",
    StateReasonCode.TRANSITION_LIMIT_REACHED: "Transition limit reached",
    StateReasonCode.CHECK_REMOVED: "Check removed",
    StateReasonCode.PANEL_CLOSED: "Panel closed",
    StateReasonCode.SCHEDULE_OVERDUE: "Overdue",
    StateReasonCode.SOURCE_SILENT: "Source silent",
    StateReasonCode.TIME_ZONE_UNAVAILABLE: "No such time zone · Schedule ended",
    StateReasonCode.TIME_ZONE_UNREADABLE: "Time zone not readable · Trying again",
    StateReasonCode.SCHEDULE_INVALID: "Schedule not valid",
    StateReasonCode.UNREADABLE: "Not readable · Remove and create again",
    StateReasonCode.SET_ASIDE: "Stopped by an error · Trying again",
    StateReasonCode.COMMAND_OUTCOME_UNKNOWN: "Outcome unknown, may have run",
})
# These carry an id, a clock value or a decoder's message behind the label; the drawer names the panel and the time itself.
_REASON_BY_ID: Final = frozenset({
    StateReasonCode.CHECK_REMOVED, StateReasonCode.PANEL_CLOSED, StateReasonCode.SCHEDULE_OVERDUE,
    StateReasonCode.SOURCE_SILENT, StateReasonCode.UNREADABLE,
})
# A name and the code of what is wrong with it.
_REASON_NAME_AND_CODE: Final = frozenset({StateReasonCode.TIME_ZONE_UNREADABLE, StateReasonCode.SCHEDULE_INVALID})
_REASON_NOT_REPORTED: Final = "reason not reported"

_LONG_ID: Final = re.compile(r"(?<![A-Za-z0-9_])(?<![A-Za-z0-9][-_/:])(?:[A-Za-z0-9]++[-_/:])*[0-9a-f]{16,}\b")
_CODE: Final = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*(?:: [a-z0-9_]+)?")
# They change the order in which a name is read.
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_DIRECTION: Final = re.compile("[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_PANEL_ID_NOISE: Final = re.compile(r"^live-|-[0-9a-f]{16,}$")


def plain(text: str) -> str:
    """Runtime text on one line, without the ids and digests in it."""
    return " ".join(_LONG_ID.sub("…", _DIRECTION.sub("", _CONTROL.sub(" ", sanitize_text(text)))).split())


def _sentence(words: str) -> str:
    return words[:1].upper() + words[1:]


def _named(code: str) -> str:
    """A source, view or fact name as words: `queue-measurements` → `Queue measurements`."""
    return _sentence(plain(code).replace("-", " ").replace("_", " ").replace(".", " ").strip())


def panel_name(panel_id: str, names: Mapping[str, str]) -> str:
    """A panel's display name; an unmounted panel's id read as words, never the id (qha39)."""
    named = names.get(panel_id)
    return named or _named(_PANEL_ID_NOISE.sub("", panel_id)) or "Panel"


def role_name(role: str) -> str:
    return "You" if role == "owner" else code_label(role)


def job_command(job: Job) -> str:
    """The exact command a job runs: `$` marks shell text, an argument list is quoted."""
    from .command_card import command_words

    if job.command is not None:
        return command_words(job.command, shell=True)
    return command_words(shlex.join(job.argv or ()), shell=False)


def job_words(job: Job) -> str:
    """`$ python eval.py · Writes out · Network off`."""
    from .command_card import write_words

    return f"{job_command(job)} · {write_words(job.writes)} · {job.network.words}"


def action_words(action: Action) -> str:
    match action:
        case NoAction():
            return "Nothing"
        case Wake(role=role, note=note):
            return f"Wake {role_name(role)}" + (f" · {plain(note)}" if note else "")
        case RunCommand(job=job):
            return f"Run {job_words(job)}"


def event_words(event: Event, names: Mapping[str, str]) -> str:
    match event.kind:
        case EventKind.JOB_SETTLED:
            return _JOB_EVENT[event.outcome or JobOutcome.ANY]
        case EventKind.TURN_SETTLED:
            return f"{role_name(event.role or '')} turn ends"
        case EventKind.SOURCE_FACT:
            return f"{panel_name(event.source or '', names)} · {plain(code_label(event.fact_kind or ''))}"
        case EventKind.MONITOR_FIRED:
            return f"Condition met · {_named(event.monitor_id or '')}"


def source_words(source: Source, names: Mapping[str, str]) -> str:
    match source.kind:
        case SourceKind.PANEL:
            return panel_name(source.name, names)
        case SourceKind.GLYPH:
            return _named(source.name) or "Stream"
        case SourceKind.JOB:
            return "Job"
        case SourceKind.HILLCLIMB:
            return "Hillclimb run"
        case SourceKind.JOURNAL:
            return f"Session · {_named(source.name)}"
        case SourceKind.FILE:
            return f"Files {plain(source.name)}"
        case SourceKind.PROBE:
            return f"$ {plain(source.name)}"


def _limit_words(condition: Condition, named: str, source: SourceKind) -> str:
    """`5 or more different lines` for what the runtime counts in a file; else `depth above 3`, by its own name."""
    comparison, value = condition.comparison or Comparison.GT, f"{condition.value or 0:g}"
    if source is SourceKind.FILE and (counted := _FILE_COUNT.get(condition.field or "")) is not None:
        return f"{_COUNTED[comparison].format(value)} {counted}"
    return f"{named} {_COMPARISON[comparison].format(value)}"


def condition_words(condition: Condition, source: SourceKind) -> str:
    """`depth above 3`, `finishes`: what must hold, without the source."""
    field = condition.field or ""
    # The runtime counts a file itself, under names of its own; any other field has the name its source gave it.
    field = code_label(field).lower() if source is SourceKind.FILE and field else plain(field)
    match condition.kind:
        case ConditionKind.CHANGED:
            return "changes"
        case ConditionKind.STALE:
            return f"no update for {span_text(condition.after_ms or 0)}"
        case ConditionKind.THRESHOLD:
            return _limit_words(condition, field, source)
        case ConditionKind.NEW_BEST:
            return f"new best {field}"
        case ConditionKind.REGRESSED:
            return f"{field} {_WORSE[condition.better or Better.HIGHER]} by {condition.value or 0:g}"
        case ConditionKind.RATE:
            return f"{field} rate outside {condition.low or 0:g} to {condition.high or 0:g}"
        case ConditionKind.COUNT:
            return f"{condition.at_least} or more {code_label(condition.counted or '').lower()}"
        case ConditionKind.SHAPE_CHANGED:
            return "shape changes"
        case ConditionKind.FINISHED:
            return "finishes"
        case ConditionKind.FAILED:
            return "fails"
        case ConditionKind.OUTCOME:
            return _OUTCOME_CONDITION[condition.disposition or Outcome.IN_DOUBT]


def _every_words(every: Every) -> str:
    return "on each commit" if every.interval_ms is None else f"every {span_text(every.interval_ms)}"


def watch_words(check: CheckDefinition, names: Mapping[str, str]) -> str:
    """`Intake · no update for 5 min · every 30 s`."""
    return " · ".join((
        source_words(check.source, names), condition_words(check.condition, check.source.kind),
        _every_words(check.every)))


def free_text(text: str) -> str:
    """Runtime text in its own words; a code, or a code and its detail, reads as words."""
    words = plain(text)
    return code_label(words.replace(": ", ":")) if _CODE.fullmatch(words) else words


def reason_words(reason: StateReason) -> str:
    """`Step failed · render`: what happened, then which one."""
    label = _STATE_REASON[reason.code]
    if reason.code in _REASON_NAME_AND_CODE:
        name, _, code = reason.cause.rpartition(": ")
        return f"{label} · {plain(name)} · {code_label(code)}"
    if reason.code is StateReasonCode.SET_ASIDE:
        return f"{label} · {free_text(reason.cause)}"
    named = reason.cause.strip() and reason.code not in _REASON_BY_ID
    return f"{label} · {plain(reason.cause)}" if named else label


def _stream_words(row: HistoryRow, definition: Definition) -> str:
    match definition:
        case EventDefinition(on=on):
            waited = {on.kind}
        case MachineDefinition(transitions=transitions):
            waited = {edge.on.kind for edge in transitions if (edge.source, edge.target) == (row.source, row.target)}
        case _:
            waited = set()
    named = {_STREAM_LABEL[kind] for kind in waited if kind in _STREAM_LABEL}
    # A definition revised since then no longer says which of the two it was.
    return named.pop() if len(named) == 1 else _CAUSE_LABEL[CauseKind.EVENT]


def _cause_words(row: HistoryRow, definition: Definition, kind: AutomationKind) -> str:
    cause = row.cause
    if cause.kind is CauseKind.EVENT and cause.event is not None:
        if cause.event == _STREAM_FACT:
            return _stream_words(row, definition)
        return _FACT_LABEL.get(cause.event) or _named(cause.event)
    if cause.kind is CauseKind.STEP and cause.step:
        # A state machine that ended names its last state here, with its moves as the attempt.
        retried = kind is AutomationKind.DAG and cause.attempt is not None and cause.attempt > 1
        return plain(cause.step) + (f" · Try {cause.attempt}" if retried else "")
    return _CAUSE_LABEL[cause.kind]


def missed_words(missed: int, reason: str | None) -> list[str]:
    """`2 missed` and why the run did not go as planned. A count of missed runs is its own reason."""
    counted = [f"{missed} missed"] if missed else []
    return counted if reason is None or missed and reason == _MISSED else [*counted, free_text(reason)]


def outcome_words(outcome: RunOutcome, reason: str | None) -> str:
    """How a run ended. An unknown outcome is said by its reason: `Interrupted`, not that and `Outcome unknown`."""
    return free_text(reason) if outcome is RunOutcome.UNKNOWN and reason is not None else OUTCOME_LABEL[outcome]


def history_words(row: HistoryRow, definition: Definition, kind: AutomationKind) -> tuple[str, tuple[str, ...]]:
    """What happened and what it came from: `watching → triaging` and `Turn ended`, `Due` and `2 missed`."""
    parts = [_cause_words(row, definition, kind)]
    if row.source is not None and row.target is not None:
        parts.insert(0, f"{plain(row.source)} → {plain(row.target)}")
    elif row.event is not HistoryEvent.TRANSITIONED:
        parts.insert(0, HISTORY_LABEL[row.event])
    reason = None if row.outcome is RunOutcome.UNKNOWN else row.reason
    return parts[0], (*parts[1:], *missed_words(row.missed, reason))


def control_label(action: AutomationAction) -> str:
    return _VERB[action]


def control_done_text(action: AutomationAction, label: str) -> str:
    return f"{plain(label)} · {_DONE[action]}"


def control_standing(code: str) -> ControlStanding:
    if code in _UNDECIDED:
        return ControlStanding.UNDECIDED
    if code in _APPLIED:
        return ControlStanding.APPLIED
    return ControlStanding.REFUSED


def refusal_label(refusal: AutomationRefusal) -> str:
    """Why a control is not available now: `Already paused`."""
    return _sentence(_NOT_TAKEN[refusal])


def control_refusal_text(action: AutomationAction, code: str) -> str:
    """`Resume refused · automation changed` or `Resume pending · no reply`; never the raw code."""
    standing = control_standing(code)
    reasons = {
        ControlStanding.REFUSED: _REFUSED,
        ControlStanding.UNDECIDED: _UNDECIDED,
        ControlStanding.APPLIED: _APPLIED,
    }[standing]
    return f"{_VERB[action]} {_STANDING_WORD[standing]} · {reasons.get(code, _REASON_NOT_REPORTED)}"


def control_error_code(error: Exception) -> str:
    """The typed code of a control that failed. A lost reply is undecided, not a refusal."""
    if isinstance(error, Rejected):
        code = error.refusal.get("code") if isinstance(error.refusal, Mapping) else None
        return str(code or error)
    if isinstance(error, AutomationError):
        return error.code
    if isinstance(error, RuntimeUnreachable):
        return error.code.value
    if isinstance(error, (OSError, EOFError)):
        return "control_reply_lost"
    raise TypeError("Not a control failure") from error


def control_error_text(action: AutomationAction, error: Exception) -> str:
    return control_refusal_text(action, control_error_code(error))


@dataclass(frozen=True, slots=True)
class ControlRefusal:
    """A control without a result: the typed `code` for logs, `text` for the footer row."""

    code: str
    text: str


def control_refusal(action: AutomationAction, error: Exception) -> ControlRefusal:
    code = control_error_code(error)
    return ControlRefusal(code=code, text=control_refusal_text(action, code))
