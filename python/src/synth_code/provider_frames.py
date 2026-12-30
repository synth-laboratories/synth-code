"""Project provider notifications onto the typed adapter v2 stream."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from importlib.resources import files
from typing import TypedDict

from .cells import sanitize_text
from .limits import LIMITS
from .provider_fault import Code, Fault, ProviderFault

__all__ = ["AdapterBudgets", "MessagePhase", "ProviderFrames", "frame", "wire_bytes"]

VERSION = 2
# Leave room for the typed envelope when admitting serialized message text.
RECEIPT_HEADROOM_BYTES = LIMITS.provider_receipt_headroom_bytes
TOOL_PREVIEW_LINES = LIMITS.provider_tool_preview_lines
TOOL_PREVIEW_LINE_BYTES = LIMITS.provider_tool_preview_line_bytes
_ID_BYTES = LIMITS.provider_id_bytes_max
_TOOL_SECRET = re.compile(
    r"(?i)(?:\b(?:authorization|[\w-]*(?:token|api[_-]?key|password|secret))"
    r"[\x22']?\s*(?:=|:)\s*(?:bearer\s+|basic\s+)?[\x22']?[^\s\x22',;]+"
    r"|\b(?:sk-|gh[pousr]_|github_pat_)[\w-]{12,})"
)
_TOOL_SECRET_SOURCE = re.compile(
    r"(?i)(?:\bprintenv\b|\bsecurity\s+find-\S+|\bgh\s+auth\s+token\b"
    r"|(?:^|[/\s\x22'])\.env(?:\b|_)|id_(?:ed25519|rsa)\b)"
)
_HIDDEN_OUTPUT = "Output hidden for a credential source.\n"


def tool_receipt_preview(target: str, output: str) -> str:
    if not target.startswith("synth_agents/"):
        return output
    try:
        receipt = json.loads(output)
    except ValueError:
        return output
    if not isinstance(receipt, dict) or "status" not in receipt:
        return output
    if receipt["status"] != "accepted":
        reason = receipt.get("reason", receipt["status"])
        return str(reason).replace("_", " ").capitalize()
    if target == "synth_agents/delegate_subagents":
        assignments = receipt.get("assignments", [])
        return f"{len(assignments)} subagent{'s' if len(assignments) != 1 else ''} queued."
    if target == "synth_agents/set_workflow_status" and receipt.get("monitor") is not None:
        return "Monitor pinned."
    return str(receipt.get("effect") or "Accepted.")


class MessagePhase(StrEnum):
    COMMENTARY = "commentary"
    FINAL = "final"


class MessageResult(TypedDict):
    message_id: str
    index: int
    phase: MessagePhase
    text: str
    stream_final: bool


@dataclass(frozen=True, slots=True)
class AdapterBudgets:
    activity_bytes: int
    adapter_line_bytes: int
    adapter_receipt_bytes: int
    adapter_stdout_bytes: int
    adapter_timeout_seconds: int
    core_turn_timeout_seconds: int
    provider_line_bytes: int
    text_bytes: int
    output_bytes: int
    live_delta_bytes: int

    @classmethod
    def resolve(cls, request: dict) -> AdapterBudgets:
        canonical = json.loads(
            files("synth_code").joinpath("schema/budgets.json").read_text()
        )
        negotiated = request.get("budgets", canonical)
        if type(negotiated["version"]) is not int or negotiated["version"] != VERSION:
            raise protocol("Unsupported adapter budget schema version")
        fields = {}
        for key in cls.__annotations__:
            limit = negotiated[key]
            if type(limit) is not int or not 0 < limit <= canonical[key]:
                raise protocol("Invalid adapter budget")
            fields[key] = limit
        if not (
            RECEIPT_HEADROOM_BYTES
            < fields["adapter_receipt_bytes"]
            <= fields["adapter_line_bytes"]
            < fields["adapter_stdout_bytes"] - fields["adapter_receipt_bytes"]
        ):
            raise protocol("Invalid adapter framing budgets")
        return cls(**fields)


def frame(kind: str, **fields: object) -> dict:
    return {"version": VERSION, "kind": kind, **fields}


def wire_bytes(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


def protocol(cause: str) -> ProviderFault:
    return ProviderFault(Fault(Code.PROVIDER_PROTOCOL, cause))


def budget_stop(channel: str) -> ProviderFault:
    return ProviderFault(
        Fault(Code.OUTPUT_BUDGET_EXCEEDED, f"Adapter {channel} budget exhausted")
    )


def _identity(raw: object) -> str:
    if (
        not isinstance(raw, str)
        or not raw.isprintable()
        or len(raw.encode()) > _ID_BYTES
    ):
        raise protocol("Invalid provider item identity")
    return raw


def _phase(raw: object) -> MessagePhase:
    # The provider's optional phase can be unknown on older models. Answer
    # fragments retain their placement as answers, even when interrupted.
    if raw == "commentary":
        return MessagePhase.COMMENTARY
    if raw in (None, "final", "final_answer", "partial_answer"):
        return MessagePhase.FINAL
    raise protocol("Invalid provider message phase")


def _utf8_chunks(text: str, limit: int) -> Iterator[tuple[str, int]]:
    encoded = text.encode()
    start = 0
    while start < len(encoded):
        end = min(start + limit, len(encoded))
        while end < len(encoded) and encoded[end] & 0xC0 == 0x80:
            end -= 1
        if end == start:
            raise protocol("Adapter delta budget cannot fit a UTF-8 character")
        yield encoded[start:end].decode(), end - start
        start = end


def _utf8_prefix(text: str, limit: int) -> str:
    return text.encode()[:limit].decode("utf-8", "ignore")


def _json_bounded_prefix(text: str, limit: int) -> str:
    if len(wire_bytes(text)) - 2 <= limit:
        return text
    start, end = 0, len(text)
    while end - start > 1:
        mid = (start + end) // 2
        if len(wire_bytes(text[:mid])) - 2 <= limit:
            start = mid
        else:
            end = mid
    return text[:start]


def _redact(text: str) -> str:
    return _TOOL_SECRET.sub("[redacted]", sanitize_text(text, expand_tabs=False))


def _preview_text(text: str, limit: int) -> str:
    cleaned = " ".join(_redact(text).split())
    encoded = cleaned.encode()
    if len(encoded) > limit:
        return encoded[: limit - 3].decode("utf-8", "ignore") + "…"
    return cleaned


@dataclass(slots=True)
class Message:
    message_id: str
    index: int
    phase: MessagePhase
    parts: list[str] = field(default_factory=list)
    offset: int = 0
    stream_final: bool = False

    def result(self) -> MessageResult:
        return {
            "message_id": self.message_id,
            "index": self.index,
            "phase": self.phase,
            "text": "".join(self.parts),
            "stream_final": self.stream_final,
        }


@dataclass(slots=True)
class Tool:
    tool_id: str
    tool_kind: str
    target: str
    actions: list[dict]
    inferred: bool
    hidden: bool = False
    parent_tool_id: str | None = None
    offset: int = 0
    pending: str = ""
    output: list[str] = field(default_factory=list)
    source: list[str] = field(default_factory=list)

    @classmethod
    def from_item(cls, item: dict, *, inferred: bool) -> Tool | None:
        actions = []
        hidden = False
        match item.get("type"):
            case "commandExecution":
                command = item.get("command") or "Shell command"
                hidden = _TOOL_SECRET_SOURCE.search(command) is not None
                target = command
                for action in item.get("commandActions") or ():
                    # Known descriptors are display metadata. Do not surface arguments or results.
                    actions.append(
                        {
                            key: _preview_text(value, 512)
                            for key, value in action.items()
                            if key in {"type", "command", "name", "path", "query"}
                            and isinstance(value, str)
                        }
                    )
                kind = {"read": "read", "search": "search", "listFiles": "list"}.get(
                    actions[0].get("type") if len(actions) == 1 else None, "command"
                )
            case "mcpToolCall":
                target = "/".join(filter(None, (item.get("server"), item.get("tool"))))
                kind = "agent" if item.get("server") == "synth_agents" else "mcp"
            case "dynamicToolCall":
                target = "/".join(
                    filter(None, (item.get("namespace"), item.get("tool")))
                )
                kind = "mcp"
            case "collabAgentToolCall":
                target, kind = item["tool"], "agent"
            case "webSearch":
                target, kind = item["query"], "web"
            case "fileChange":
                target, kind = "Apply patch", "patch"
            case _:
                return None
        parent = item.get("parentToolId")
        return cls(
            _identity(item["id"]),
            kind,
            _preview_text(target, 512) or kind,
            actions,
            inferred,
            hidden,
            _identity(parent) if parent is not None else None,
        )

    def scope(self) -> dict:
        fields = {
            "tool_id": self.tool_id,
            "tool_kind": self.tool_kind,
            "target": self.target,
            "actions": self.actions,
        }
        if self.parent_tool_id is not None:
            fields["parent_tool_id"] = self.parent_tool_id
        return fields


def _tool_result_text(item: dict) -> str:
    if item["type"] == "commandExecution":
        return item.get("aggregatedOutput") or ""
    if item["type"] == "mcpToolCall":
        result = item.get("result") or {}
        error = (item.get("error") or {}).get("message")
        if error:
            return error
        content = "\n".join(
            entry["text"]
            for entry in result.get("content") or []
            if isinstance(entry, dict) and isinstance(entry.get("text"), str)
        )
        if not content and result.get("structuredContent") is not None:
            return wire_bytes(result["structuredContent"]).decode()
        return content
    return ""


class ProviderFrames:
    """Owns per-turn offset, identity, and completion state."""

    def __init__(self, emit: Callable[[dict], None], budgets: AdapterBudgets):
        self.emit = emit
        self.budgets = budgets
        self.messages: dict[str, Message] = {}
        self.message_bytes = 0
        self.receipt_bytes = 0
        self.output_bytes = 0
        self.source_output_bytes = 0
        self.stdout_bytes = 0
        self.progress_bytes = 0
        self.tools: dict[str, Tool] = {}
        self.reasoning_offsets: dict[str, int] = {}

    def send(self, kind: str, **fields: object) -> None:
        value = frame(kind, **fields)
        size = len(wire_bytes(value)) + 1
        available = (
            self.budgets.adapter_stdout_bytes - self.budgets.adapter_receipt_bytes
        )
        if kind == "turn.progress":
            # Progress is advisory. Preserve capacity for typed output and settlement.
            if self.progress_bytes + size > self.budgets.activity_bytes:
                return
            if self.stdout_bytes + size > available:
                return
            self.progress_bytes += size
        elif (
            size > self.budgets.adapter_line_bytes
            or self.stdout_bytes + size > available
        ):
            raise budget_stop(kind)
        self.emit(value)
        self.stdout_bytes += size

    def message(self, identity: object, phase: object = None) -> Message:
        identity = _identity(identity)
        existing = self.messages.get(identity)
        if existing is not None:
            if phase is not None and _phase(phase) != existing.phase:
                raise protocol("Provider changed a message phase")
            return existing
        message = Message(identity, len(self.messages), _phase(phase))
        self.receipt_bytes += len(wire_bytes(message.result())) + 1
        if (
            self.receipt_bytes
            > self.budgets.adapter_receipt_bytes - RECEIPT_HEADROOM_BYTES
        ):
            raise budget_stop("receipt")
        self.messages[identity] = message
        return message

    def message_delta(
        self, identity: object, text: str, *, phase: object = None
    ) -> None:
        message = self.message(identity, phase)
        if message.stream_final:
            raise protocol("Provider emitted a delta after item completion")
        for chunk, size in _utf8_chunks(text, self.budgets.live_delta_bytes):
            text_remaining = self.budgets.text_bytes - self.message_bytes
            receipt_remaining = (
                self.budgets.adapter_receipt_bytes
                - RECEIPT_HEADROOM_BYTES
                - self.receipt_bytes
            )
            bounded = (
                _utf8_prefix(chunk, text_remaining) if size > text_remaining else chunk
            )
            bounded = _json_bounded_prefix(bounded, receipt_remaining)
            if bounded:
                accepted = len(bounded.encode())
                self.send(
                    "message.delta",
                    message_id=message.message_id,
                    phase=message.phase,
                    offset=message.offset,
                    text=bounded,
                )
                message.parts.append(bounded)
                message.offset += accepted
                self.message_bytes += accepted
                self.receipt_bytes += len(wire_bytes(bounded)) - 2
            if bounded != chunk:
                raise budget_stop("text" if size > text_remaining else "receipt")

    def complete_message(
        self, identity: object, text: str, *, phase: object = None
    ) -> None:
        # Text streams as an answer: that the step also calls a tool is known only at its end.
        identity, settled = _identity(identity), None if phase is None else _phase(phase)
        streamed = identity in self.messages
        message = self.message(identity, MessagePhase.FINAL if streamed and settled is MessagePhase.COMMENTARY else phase)
        if message.stream_final:
            raise protocol("Provider repeated an item completion")
        prefix = "".join(message.parts)
        if not text.startswith(prefix):
            raise protocol("Completed message differs from its streamed prefix")
        self.message_delta(message.message_id, text[len(prefix) :])
        if settled is not None and settled is not message.phase:
            self.receipt_bytes += len(settled) - len(message.phase)
            message.phase = settled
        self.send("message.completed", **(message.result() | {"stream_final": True}))
        message.stream_final = True

    def results(self) -> list[MessageResult]:
        # A reserved but empty item on interruption was never visible to the client.
        visible = [
            message.index
            for message in self.messages.values()
            if message.stream_final or message.parts
        ]
        if not visible:
            return []
        return [
            message.result()
            for message in self.messages.values()
            if message.index <= visible[-1]
        ]

    def start_item(self, item: dict) -> None:
        if item.get("type") == "agentMessage":
            self.message(item["id"], item.get("phase"))
            if item.get("text"):
                self.message_delta(item["id"], item["text"])
        elif tool := Tool.from_item(item, inferred=False):
            if tool.tool_id in self.tools:
                raise protocol("Provider repeated a tool start")
            self.send("tool.started", **tool.scope())
            self.tools[tool.tool_id] = tool

    def complete_item(self, item: dict) -> None:
        match item.get("type"):
            case "agentMessage":
                self.complete_message(item["id"], item["text"], phase=item.get("phase"))
            case "reasoning":
                identity = _identity(item["id"])
                summary = "\n".join(item.get("summary") or [])
                if summary:
                    if identity not in self.reasoning_offsets:
                        self.reasoning_delta(identity, summary)
                    self.send("reasoning.summary", item=identity, text=summary)
            case _:
                self.finish_tool(item)

    def reasoning_delta(self, item: object, text: str) -> None:
        identity = _identity(item)
        offset = self.reasoning_offsets.get(identity, 0)
        for chunk, size in _utf8_chunks(text, self.budgets.live_delta_bytes):
            self.send("reasoning.delta", item=identity, offset=offset, text=chunk)
            offset += size
        self.reasoning_offsets[identity] = offset

    def tool_delta(self, identity: object, text: str) -> None:
        tool = self.tools.get(_identity(identity))
        if tool is None:
            raise protocol("Tool output has no started item")
        if tool.hidden:
            return
        self.source_output_bytes += len(text.encode())
        if self.source_output_bytes > self.budgets.output_bytes:
            raise budget_stop("tool output source")
        tool.source.append(text)
        # Hold the incomplete line so credentials split across upstream deltas
        # still pass through redaction as a whole.
        tool.pending += text
        end = tool.pending.rfind("\n") + 1
        self._output(tool, _redact(tool.pending[:end]))
        tool.pending = tool.pending[end:]
        if len(tool.pending.encode()) > self.budgets.output_bytes - self.output_bytes:
            raise budget_stop("tool output")

    def _output(self, tool: Tool, text: str) -> None:
        for chunk, size in _utf8_chunks(text, self.budgets.live_delta_bytes):
            remaining = self.budgets.output_bytes - self.output_bytes
            bounded = _utf8_prefix(chunk, remaining) if size > remaining else chunk
            if bounded:
                accepted = len(bounded.encode())
                self.send(
                    "tool.output",
                    tool_id=tool.tool_id,
                    offset=tool.offset,
                    chunk=bounded,
                )
                tool.output.append(bounded)
                tool.offset += accepted
                self.output_bytes += accepted
            if bounded != chunk:
                raise budget_stop("tool output")

    def finish_tool(self, item: dict) -> None:
        identity = item.get("id")
        tool = self.tools.pop(identity, None)
        if tool is None:
            tool = Tool.from_item(item, inferred=True)
            if tool is None:
                return
            self.send("tool.started", **tool.scope())

        output = _tool_result_text(item)
        if tool.hidden:
            self._output(tool, _HIDDEN_OUTPUT)
        else:
            # Codex normally supplies the full aggregate at completion. Emit
            # only bytes outside the live prefix, and keep the final short line.
            source = "".join(tool.source)
            if output and not output.startswith(source):
                raise protocol("Completed tool output differs from the streamed prefix")
            self._output(tool, _redact(tool.pending + output[len(source) :]))

        outcome = item.get("status")
        if outcome == "interrupted":
            outcome = "cancelled"
        if item["type"] == "webSearch" and outcome is None:
            outcome = "completed"
        if outcome not in ("completed", "failed", "declined", "cancelled"):
            raise protocol("Invalid provider tool outcome")
        exit_code = item.get("exitCode")
        if type(exit_code) is not int:
            exit_code = None
        if outcome == "completed" and (
            exit_code not in (None, 0)
            or (item.get("result") or {}).get("isError") is True
            or item.get("success") is False
        ):
            outcome = "failed"
        duration = item.get("durationMs")
        if type(duration) is not int or duration < 0:
            duration = None

        touched = []
        if item["type"] == "fileChange" and outcome == "completed":
            for change in item["changes"]:
                touched.extend(self.file_changed(tool.tool_id, change))

        preview = (
            tool_receipt_preview(tool.target, "".join(tool.output))
            .strip("\n")
            .splitlines()
        )
        self.send(
            "tool.finished",
            **tool.scope(),
            outcome=outcome,
            exit_code=exit_code,
            duration_ms=duration,
            preview=[
                _preview_text(line, TOOL_PREVIEW_LINE_BYTES)
                for line in preview[:TOOL_PREVIEW_LINES]
            ],
            omitted_lines=max(0, len(preview) - TOOL_PREVIEW_LINES),
            touched=touched,
            inferred=tool.inferred,
        )

    def file_changed(self, identity: str, change: dict) -> list[str]:
        path = change["path"]
        change_kind = change["kind"]["type"]
        fields = {}
        if change_kind == "update":
            if rename_to := change["kind"].get("move_path"):
                change_kind = "rename"
                fields["rename_to"] = rename_to
            else:
                change_kind = "modify"
        elif change_kind not in ("add", "delete"):
            raise protocol("Invalid provider file change")
        self.send(
            "file.changed",
            tool_id=identity,
            path=path,
            change=change_kind,
            diff=change["diff"],
            **fields,
        )
        return [path, *fields.values()]
