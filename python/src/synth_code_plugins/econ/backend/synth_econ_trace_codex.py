"""Decode what a Harbor controller records for one Codex call: ``agent/codex-pass-*``.

``request.json`` has the model, effort, answer schema and start time. ``completed.json`` or
``failure.json`` has the end. Usage, tool calls and tool output come from the event log. The log
does not contain hidden reasoning, and nothing here claims that it does.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from .synth_econ_trace_events import EventStream, TokenUsage

__all__ = [
    "CodexRecordCode",
    "CodexRecordError",
    "CodexRequest",
    "PassEnd",
    "PassEnding",
    "ToolFact",
    "UsageRow",
    "read_pass_end",
    "stream_usage",
    "tool_facts",
    "usage_rows",
]

_REQUEST_KEYS = frozenset({"effort", "model", "schema", "started"})
_COMPLETED_KEYS = frozenset({"ended"})
_FAILURE_KEYS = frozenset({"ended", "error", "type"})
_USAGE_ROW_KEYS = frozenset({"model", "effort", "turns"})
# Names of the Python exceptions a controller raises when it stops a call itself.
_STOPPED_BY_CONTROLLER = frozenset({"CancelledError", "KeyboardInterrupt", "TimeoutError"})
MAX_RECORD_BYTES = 16 * 1024 * 1024


class CodexRecordCode(StrEnum):
    UNREADABLE = "codex_record_unreadable"
    FIELDS_DIFFER = "codex_record_fields_differ"
    VALUE_INVALID = "codex_record_value_invalid"
    TWO_ENDINGS = "codex_record_two_endings"


class CodexRecordError(ValueError):
    def __init__(self, code: CodexRecordCode, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class PassEnding(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    NOT_RECORDED = "not_recorded"


def _object(raw: bytes, *, name: str, keys: frozenset[str]) -> dict[str, object]:
    if len(raw) > MAX_RECORD_BYTES:
        raise CodexRecordError(CodexRecordCode.UNREADABLE, f"{name} is {len(raw)} bytes")
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise CodexRecordError(CodexRecordCode.UNREADABLE, f"{name} is not JSON") from exc
    if type(value) is not dict or value.keys() != keys:
        raise CodexRecordError(CodexRecordCode.FIELDS_DIFFER, f"{name} must have {sorted(keys)}")
    return value


def _text(value: object, name: str) -> str:
    if type(value) is not str or not value:
        raise CodexRecordError(CodexRecordCode.VALUE_INVALID, f"{name} must be text")
    return value


def _instant(value: object, name: str) -> str:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise CodexRecordError(CodexRecordCode.VALUE_INVALID, f"{name} must be a Unix time")
    try:
        return datetime.fromtimestamp(value, UTC).isoformat(timespec="microseconds")
    except (OverflowError, ValueError, OSError) as exc:
        raise CodexRecordError(CodexRecordCode.VALUE_INVALID, f"{name} is out of range") from exc


@dataclass(frozen=True, slots=True)
class CodexRequest:
    model: str
    effort: str
    started_at: str

    @staticmethod
    def matches(payload: object) -> bool:
        """Whether this is the recorded Codex shape, not a request.json with named call fields."""
        return type(payload) is dict and "started" in payload and "call_id" not in payload

    @classmethod
    def from_bytes(cls, raw: bytes) -> CodexRequest:
        value = _object(raw, name="request.json", keys=_REQUEST_KEYS)
        return cls(
            model=_text(value["model"], "model"),
            effort=_text(value["effort"], "effort"),
            started_at=_instant(value["started"], "started"),
        )


@dataclass(frozen=True, slots=True)
class PassEnd:
    ending: PassEnding
    ended_at: str | None

    def duration_ms(self, started_at: str) -> float | None:
        if self.ended_at is None:
            return None
        span = datetime.fromisoformat(self.ended_at) - datetime.fromisoformat(started_at)
        return round(span.total_seconds() * 1000, 3)


def read_pass_end(completed: bytes | None, failure: bytes | None) -> PassEnd:
    """Read how the call ended. Without either file nobody recorded an end."""
    if completed is not None and failure is not None:
        raise CodexRecordError(CodexRecordCode.TWO_ENDINGS, "completed.json and failure.json")
    if completed is not None:
        value = _object(completed, name="completed.json", keys=_COMPLETED_KEYS)
        return PassEnd(PassEnding.COMPLETED, _instant(value["ended"], "ended"))
    if failure is not None:
        value = _object(failure, name="failure.json", keys=_FAILURE_KEYS)
        stopped = _text(value["type"], "type") in _STOPPED_BY_CONTROLLER
        ending = PassEnding.INTERRUPTED if stopped else PassEnding.FAILED
        return PassEnd(ending, _instant(value["ended"], "ended"))
    return PassEnd(PassEnding.NOT_RECORDED, None)


def stream_usage(stream: EventStream) -> TokenUsage | None:
    """Sum the usage of the turns this call completed, or ``None`` when one did not report it."""
    total: TokenUsage | None = None
    for event in stream.events:
        if event.get("type") != "turn.completed":
            continue
        usage = TokenUsage.from_payload(event.get("usage"))
        if usage is None:
            return None
        total = usage if total is None else total.plus(usage)
    return total


@dataclass(frozen=True, slots=True)
class ToolFact:
    """One tool call from the log. ``output`` is ``None`` when the log has no result for it."""

    id: str
    name: str
    arguments: object
    output: object
    settled: bool
    failed: bool | None
    exit_code: int | None

    def call(self) -> dict[str, object]:
        return {"tool_call_id": self.id, "function_name": self.name, "arguments": self.arguments}

    def result(self) -> dict[str, object] | None:
        if not self.settled:
            return None
        result: dict[str, object] = {
            "tool_call_id": self.id,
            "function_name": self.name,
            "content": self.output,
        }
        if self.failed is not None:
            result["is_error"] = self.failed
        if self.exit_code is not None:
            result["exit_code"] = self.exit_code
        return result


def _tool_fact(item: Mapping[str, object], *, settled: bool) -> ToolFact | None:
    item_id = item.get("id")
    if type(item_id) is not str or not item_id:
        return None
    exit_code = item.get("exit_code")
    exit_code = exit_code if type(exit_code) is int else None
    status = item.get("status")
    failed = status == "failed" if settled and type(status) is str else None
    match item.get("type"):
        case "mcp_tool_call":
            name = f"{item.get('server')}.{item.get('tool')}"
            error = item.get("error")
            output = error if error is not None else item.get("result")
            return ToolFact(item_id, name, item.get("arguments"), output, settled, failed, None)
        case "command_execution":
            arguments = {"command": item.get("command")}
            output = item.get("aggregated_output")
            return ToolFact(
                item_id, "command_execution", arguments, output, settled, failed, exit_code
            )
        case "file_change":
            arguments = {"changes": item.get("changes")}
            return ToolFact(item_id, "file_change", arguments, status, settled, failed, None)
        case "web_search":
            arguments = {"query": item.get("query")}
            return ToolFact(item_id, "web_search", arguments, None, settled, failed, None)
        case _:
            return None


def tool_facts(stream: EventStream) -> tuple[ToolFact, ...]:
    """The tool calls in the order they started, each with its last recorded state."""
    facts: dict[str, ToolFact] = {}
    for event in stream.events:
        item = event.get("item")
        kind = event.get("type")
        if type(item) is not dict or kind not in ("item.started", "item.completed"):
            continue
        fact = _tool_fact(item, settled=kind == "item.completed")
        if fact is not None:
            facts[fact.id] = fact
    return tuple(facts.values())


@dataclass(frozen=True, slots=True)
class UsageRow:
    """One line of ``codex-usage.jsonl``. For an old trial it may be all that is left of a call."""

    model: str
    effort: str
    usage: TokenUsage | None
    turns: int

    @classmethod
    def from_bytes(cls, raw: bytes) -> UsageRow:
        value = _object(raw, name="codex-usage.jsonl", keys=_USAGE_ROW_KEYS)
        turns = value["turns"]
        if type(turns) is not list:
            raise CodexRecordError(CodexRecordCode.VALUE_INVALID, "turns must be a list")
        reports = [TokenUsage.from_payload(turn) for turn in turns]
        total: TokenUsage | None = None
        if reports and None not in reports:
            total = reports[0]
            for report in reports[1:]:
                total = total.plus(report)
        return cls(_text(value["model"], "model"), _text(value["effort"], "effort"), total, len(turns))


def usage_rows(raw: bytes) -> tuple[UsageRow, ...]:
    return tuple(UsageRow.from_bytes(line) for line in raw.split(b"\n") if line.strip())

