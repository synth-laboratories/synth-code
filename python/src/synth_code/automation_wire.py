"""The one typed decoder for the runtime's `automation.*` replies.

Every enum is closed and every object has an exact set of fields: a reply this build does not
know is refused by name, never shown as something else.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, TypeVar

from .automation_model import (
    Action,
    AutomationAction,
    AutomationKind,
    AutomationReceipt,
    AutomationRefusal,
    AutomationRow,
    AutomationState,
    Better,
    Cause,
    CauseKind,
    CheckDefinition,
    Comparison,
    Condition,
    ConditionKind,
    ControlState,
    DagDefinition,
    Definition,
    Event,
    EventDefinition,
    EventKind,
    Every,
    HistoryEvent,
    HistoryRow,
    Job,
    JobOutcome,
    LastRun,
    MachineDefinition,
    MachineState,
    MissedPolicy,
    NoAction,
    Outcome,
    PanelDefinition,
    RunCommand,
    RunOutcome,
    ScheduleDefinition,
    Snapshot,
    Source,
    SourceKind,
    StateReason,
    StateReasonCode,
    StateSpec,
    StepRow,
    StepSpec,
    StepState,
    Transition,
    UnreadableDefinition,
    Wake,
)
from .command_network import CommandNetwork

__all__ = ["AutomationError", "AutomationWireError", "decode_definition", "decode_receipt", "decode_snapshot"]

SNAPSHOT_VERSION: Final = 1


class AutomationError(ValueError):
    """An automation request this client could not finish, by its typed code."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class AutomationWireError(AutomationError):
    """A reply this build cannot read: where, and what was found there."""

    def __init__(self, path: str, detail: str) -> None:
        super().__init__("automation_reply_invalid", f"{path}: {detail}")
        self.path = path


_E = TypeVar("_E", bound=StrEnum)
_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class _Object:
    """One wire object with its path, for exact fields and errors that name the place."""

    path: str
    data: Mapping[str, object]

    @classmethod
    def read(cls, raw: object, path: str, fields: Collection[str], optional: Collection[str] = ()) -> _Object:
        if not isinstance(raw, dict):
            raise AutomationWireError(path, "expected an object")
        if missing := sorted(set(fields) - raw.keys()):
            raise AutomationWireError(path, f"missing {', '.join(missing)}")
        if unknown := sorted(raw.keys() - set(fields) - set(optional)):
            raise AutomationWireError(path, f"unknown {', '.join(map(str, unknown))}")
        return cls(path, raw)

    def at(self, name: str) -> str:
        return f"{self.path}.{name}"

    def text(self, name: str, *, empty: bool = False) -> str:
        value = self.data[name]
        if not isinstance(value, str) or not (value or empty):
            raise AutomationWireError(self.at(name), "expected text")
        return value

    def text_or_none(self, name: str) -> str | None:
        return None if self.data.get(name) is None else self.text(name)

    def number(self, name: str) -> int:
        value = self.data[name]
        if type(value) is not int or value < 0:
            raise AutomationWireError(self.at(name), "expected a whole number")
        return value

    def number_or_none(self, name: str) -> int | None:
        return None if self.data.get(name) is None else self.number(name)

    def real(self, name: str) -> float:
        value = self.data[name]
        if type(value) not in (int, float):
            raise AutomationWireError(self.at(name), "expected a number")
        return float(value)  # type: ignore[arg-type]

    def flag(self, name: str) -> bool:
        value = self.data[name]
        if type(value) is not bool:
            raise AutomationWireError(self.at(name), "expected true or false")
        return value

    def one_of(self, name: str, enum: type[_E]) -> _E:
        value = self.data[name]
        try:
            return enum(value)  # type: ignore[arg-type]
        except ValueError:
            raise AutomationWireError(self.at(name), f"unknown value {value!r}") from None

    def texts(self, name: str) -> tuple[str, ...]:
        return self.each(name, _text_item)

    def each(self, name: str, read: Callable[[object, str], _T]) -> tuple[_T, ...]:
        value = self.data[name]
        if not isinstance(value, list):
            raise AutomationWireError(self.at(name), "expected a list")
        return tuple(read(item, f"{self.at(name)}[{index}]") for index, item in enumerate(value))

    def given(self, name: str, read: Callable[[str], _T]) -> _T | None:
        """NAME read as required, or None for a kind that has no such field."""
        return read(name) if name in self.data else None

    def child(self, name: str, read: Callable[[object, str], _T]) -> _T:
        return read(self.data[name], self.at(name))

    def child_or_none(self, name: str, read: Callable[[object, str], _T]) -> _T | None:
        return None if self.data[name] is None else self.child(name, read)


def _text_item(raw: object, path: str) -> str:
    if not isinstance(raw, str) or not raw:
        raise AutomationWireError(path, "expected text")
    return raw


def _tag(raw: object, path: str) -> object:
    if not isinstance(raw, dict) or "type" not in raw:
        raise AutomationWireError(path, "expected an object with a type")
    return raw["type"]


def _job(raw: object, path: str) -> Job:
    row = _Object.read(raw, path, {"argv", "command", "cwd", "timeout_seconds", "writes", "network"})
    argv = None if row.data["argv"] is None else row.texts("argv")
    command = row.text_or_none("command")
    if (argv is None) == (command is None):
        raise AutomationWireError(path, "expected one of argv and command")
    network = row.text("network")
    if network not in tuple(CommandNetwork):
        raise AutomationWireError(row.at("network"), f"unknown value {network!r}")
    return Job(argv, command, row.text("cwd"), row.number("timeout_seconds"), row.texts("writes"), CommandNetwork(network))


def _action(raw: object, path: str) -> Action:
    match _tag(raw, path):
        case "none":
            _Object.read(raw, path, {"type"})
            return NoAction()
        case "wake":
            row = _Object.read(raw, path, {"type", "role", "note"})
            return Wake(row.text("role"), row.text("note", empty=True))
        case "run_command":
            return RunCommand(_Object.read(raw, path, {"type", "job"}).child("job", _job))
        case other:
            raise AutomationWireError(f"{path}.type", f"unknown value {other!r}")


_EVENT_FIELDS: Final[Mapping[EventKind, tuple[str, ...]]] = {
    EventKind.JOB_SETTLED: ("outcome",),
    EventKind.TURN_SETTLED: ("role",),
    EventKind.SOURCE_FACT: ("source", "kind"),
    EventKind.MONITOR_FIRED: ("monitor_id",),
}


def _event(raw: object, path: str) -> Event:
    kind = _Object(path, {"type": _tag(raw, path)}).one_of("type", EventKind)
    row = _Object.read(raw, path, {"type", *_EVENT_FIELDS[kind]})
    return Event(
        kind,
        outcome=row.one_of("outcome", JobOutcome) if kind is EventKind.JOB_SETTLED else None,
        role=row.given("role", row.text),
        source=row.given("source", row.text),
        fact_kind=row.given("kind", row.text),
        monitor_id=row.given("monitor_id", row.text),
    )


_SOURCE_FIELD: Final[Mapping[SourceKind, str]] = {
    SourceKind.PANEL: "id",
    SourceKind.GLYPH: "stream",
    SourceKind.JOB: "id",
    SourceKind.HILLCLIMB: "run",
    SourceKind.JOURNAL: "kind",
    SourceKind.FILE: "glob",
    SourceKind.PROBE: "command",
}


def _source(raw: object, path: str) -> Source:
    kind = _Object(path, {"type": _tag(raw, path)}).one_of("type", SourceKind)
    field = _SOURCE_FIELD[kind]
    return Source(kind, _Object.read(raw, path, {"type", field}).text(field))


_CONDITION_FIELDS: Final[Mapping[ConditionKind, tuple[str, ...]]] = {
    ConditionKind.CHANGED: (),
    ConditionKind.STALE: ("after_ms",),
    ConditionKind.THRESHOLD: ("field", "op", "value"),
    ConditionKind.NEW_BEST: ("field", "better"),
    ConditionKind.REGRESSED: ("field", "better", "by"),
    ConditionKind.RATE: ("field", "low", "high"),
    ConditionKind.COUNT: ("kind", "at_least"),
    ConditionKind.SHAPE_CHANGED: (),
    ConditionKind.FINISHED: (),
    ConditionKind.FAILED: (),
    ConditionKind.OUTCOME: ("disposition",),
}


def _condition(raw: object, path: str) -> Condition:
    kind = _Object(path, {"type": _tag(raw, path)}).one_of("type", ConditionKind)
    fields = _CONDITION_FIELDS[kind]
    row = _Object.read(raw, path, {"type", *fields})
    amount = next((name for name in ("value", "by") if name in fields), None)
    return Condition(
        kind,
        after_ms=row.given("after_ms", row.number),
        field=row.given("field", row.text),
        comparison=row.one_of("op", Comparison) if "op" in fields else None,
        better=row.one_of("better", Better) if "better" in fields else None,
        value=row.real(amount) if amount is not None else None,
        low=row.given("low", row.real),
        high=row.given("high", row.real),
        at_least=row.given("at_least", row.number),
        counted=row.given("kind", row.text),
        disposition=row.one_of("disposition", Outcome) if "disposition" in fields else None,
    )


def _every(raw: object, path: str) -> Every:
    match _tag(raw, path):
        case "on_commit":
            _Object.read(raw, path, {"type"})
            return Every(None)
        case "interval":
            return Every(_Object.read(raw, path, {"type", "ms"}).number("ms"))
        case other:
            raise AutomationWireError(f"{path}.type", f"unknown value {other!r}")


def _panel_check(raw: object, path: str) -> str:
    return _Object.read(raw, path, {"monitor_id"}).text("monitor_id")


def _state_spec(raw: object, path: str) -> StateSpec:
    row = _Object.read(raw, path, {"name", "terminal"})
    return StateSpec(row.text("name"), row.flag("terminal"))


def _transition(raw: object, path: str) -> Transition:
    row = _Object.read(raw, path, {"from", "on", "to", "then"})
    return Transition(row.text("from"), row.child("on", _event), row.text("to"), row.child("then", _action))


def _step_spec(raw: object, path: str) -> StepSpec:
    row = _Object.read(raw, path, {"id", "needs", "job", "attempts_max"})
    return StepSpec(row.text("id"), row.texts("needs"), row.child("job", _job), row.number("attempts_max"))


def decode_definition(raw: object, path: str = "definition") -> tuple[AutomationKind, Definition]:
    """What an automation watches and does, with its kind."""
    kind = _Object(path, {"type": _tag(raw, path)}).one_of("type", AutomationKind)
    match kind:
        case AutomationKind.PANEL:
            row = _Object.read(raw, path, {"type", "source", "view", "panel_id", "check"})
            return kind, PanelDefinition(
                row.text("source"), row.text("view"), row.text("panel_id"), row.child_or_none("check", _panel_check))
        case AutomationKind.CHECK:
            row = _Object.read(raw, path, {"type", "source", "condition", "every", "cooldown_ms", "then"})
            return kind, CheckDefinition(
                row.child("source", _source), row.child("condition", _condition), row.child("every", _every),
                row.number("cooldown_ms"), row.child("then", _action))
        case AutomationKind.SCHEDULE:
            row = _Object.read(raw, path, {"type", "cron", "time_zone", "missed", "then"})
            return kind, ScheduleDefinition(
                row.text("cron"), row.text("time_zone"), row.one_of("missed", MissedPolicy),
                row.child("then", _action))
        case AutomationKind.EVENT:
            row = _Object.read(raw, path, {"type", "on", "then"})
            return kind, EventDefinition(row.child("on", _event), row.child("then", _action))
        case AutomationKind.STATE_MACHINE:
            row = _Object.read(raw, path, {"type", "initial", "states", "transitions", "limit"})
            return kind, MachineDefinition(
                row.text("initial"), row.each("states", _state_spec), row.each("transitions", _transition),
                row.number("limit"))
        case AutomationKind.DAG:
            row = _Object.read(raw, path, {"type", "steps", "then"})
            return kind, DagDefinition(row.each("steps", _step_spec), row.child("then", _action))
        case AutomationKind.UNREADABLE:
            _Object.read(raw, path, {"type"})
            return kind, UnreadableDefinition()


def _state_reason(raw: object, path: str) -> StateReason:
    row = _Object.read(raw, path, {"code", "cause"})
    return StateReason(row.one_of("code", StateReasonCode), row.text("cause", empty=True))


def _last_run(raw: object, path: str) -> LastRun:
    # A runtime started before the client was updated does not send `ended_ms`.
    row = _Object.read(raw, path, {"seq", "at_ms", "outcome", "missed", "reason"}, {"ended_ms"})
    return LastRun(row.number("seq"), row.number("at_ms"), row.one_of("outcome", RunOutcome),
                   row.number("missed"), row.text_or_none("reason"), row.number_or_none("ended_ms"))


def _machine_state(raw: object, path: str) -> MachineState:
    row = _Object.read(raw, path, {"current", "transitions_used", "limit"})
    return MachineState(row.text("current"), row.number("transitions_used"), row.number("limit"))


def _step_row(raw: object, path: str) -> StepRow:
    row = _Object.read(raw, path, {"id", "needs", "state", "attempt", "attempts_max", "command", "reason"})
    return StepRow(
        row.text("id"), row.texts("needs"), row.one_of("state", StepState), row.number("attempt"),
        row.number("attempts_max"), row.text("command"), row.text_or_none("reason"))


def _cause(raw: object, path: str) -> Cause:
    kind = _Object(path, {"type": _tag(raw, path)}).one_of("type", CauseKind)
    match kind:
        case CauseKind.OWNER | CauseKind.APPROVAL:
            _Object.read(raw, path, {"type"})
            return Cause(kind)
        case CauseKind.STEP:
            row = _Object.read(raw, path, {"type", "step", "attempt"}, {"at_ms", "seq"})
            return Cause(kind, row.number_or_none("at_ms"), row.number_or_none("seq"),
                         step=row.text("step", empty=True), attempt=row.number("attempt"))
        case CauseKind.DUE | CauseKind.EVENT | CauseKind.RUN_NOW:
            row = _Object.read(raw, path, {"type"}, {"at_ms", "seq", "kind"})
            return Cause(kind, row.number_or_none("at_ms"), row.number_or_none("seq"), row.text_or_none("kind"))


def _history_row(raw: object, path: str) -> HistoryRow:
    row = _Object.read(
        raw, path, {"seq", "at_ms", "event", "from", "to", "cause", "outcome", "missed", "reason"}, {"ended_ms"})
    return HistoryRow(
        row.number("seq"), row.number("at_ms"), row.one_of("event", HistoryEvent), row.text_or_none("from"),
        row.text_or_none("to"), row.child("cause", _cause),
        None if row.data["outcome"] is None else row.one_of("outcome", RunOutcome), row.number("missed"),
        row.text_or_none("reason"), row.number_or_none("ended_ms"))


def _control(raw: object, path: str) -> ControlState:
    row = _Object.read(raw, path, {"action", "allowed", "refusal"})
    refusal = None if row.data["refusal"] is None else row.one_of("refusal", AutomationRefusal)
    if row.flag("allowed") is (refusal is not None):
        raise AutomationWireError(path, "a refused control names its refusal, an allowed one has none")
    return ControlState(row.one_of("action", AutomationAction), refusal)


_ROW_FIELDS: Final = frozenset({
    "id", "label", "owner_role", "revision", "kind", "state", "state_reason", "definition", "next_run_ms",
    "last_run", "last_checked_ms", "machine", "steps", "history", "controls",
})


def _row(raw: object, path: str) -> AutomationRow:
    # A runtime started before the client was updated sends neither `created_seq` nor `purpose`.
    row = _Object.read(raw, path, _ROW_FIELDS, {"created_seq", "purpose"})
    kind, definition = row.child("definition", decode_definition)
    if row.one_of("kind", AutomationKind) is not kind:
        raise AutomationWireError(row.at("kind"), f"differs from its definition, {kind.value}")
    return AutomationRow(
        id=row.text("id"), label=row.text("label"), owner_role=row.text("owner_role"),
        revision=row.number("revision"), kind=kind, state=row.one_of("state", AutomationState),
        state_reason=row.child_or_none("state_reason", _state_reason), definition=definition,
        next_run_ms=row.number_or_none("next_run_ms"), last_run=row.child_or_none("last_run", _last_run),
        last_checked_ms=row.number_or_none("last_checked_ms"),
        machine=row.child_or_none("machine", _machine_state), steps=row.each("steps", _step_row),
        history=row.each("history", _history_row), controls=row.each("controls", _control),
        created_seq=row.number_or_none("created_seq"),
        purpose=row.text_or_none("purpose"),
    )


def decode_snapshot(raw: object, run: str) -> Snapshot:
    """The reply to `automation.list`, for this run only."""
    reply = _Object.read(raw, "automation.list", {"version", "run", "observed_at_ms", "automations"})
    if reply.data["version"] != SNAPSHOT_VERSION:
        raise AutomationWireError(reply.at("version"), f"unknown value {reply.data['version']!r}")
    if reply.text("run") != run:
        raise AutomationWireError(reply.at("run"), "names another run")
    rows = reply.each("automations", _row)
    if len({row.id for row in rows}) != len(rows):
        raise AutomationWireError(reply.at("automations"), "repeats an automation")
    return Snapshot(run, reply.number("observed_at_ms"), rows)


def decode_receipt(raw: object, *, run: str, automation_id: str, action: str, operation: str) -> AutomationReceipt:
    """A saved control or link, only when it is the one that was asked for."""
    path = f"automation.{action}"
    row = _Object.read(raw, path, {"run", "automation_id", "revision", "action", "operation", "state", "seq"})
    for name, asked in (("run", run), ("automation_id", automation_id), ("action", action), ("operation", operation)):
        if row.text(name) != asked:
            raise AutomationWireError(row.at(name), "differs from the request")
    return AutomationReceipt(
        run, automation_id, row.number("revision"), action, operation, row.text("state"), row.number("seq"))
