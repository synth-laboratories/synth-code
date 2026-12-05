"""Typed transcript frames and contiguous byte streams for the terminal.

See docs/engine-v2/02-spec.md §4.2–4.3.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from .transcript_placement import StreamAnchors

__all__ = ["LiveTranscript", "MessageCompleted", "MessagePhase", "ToolKind", "ToolOutcome"]


class MessagePhase(StrEnum):
    COMMENTARY = "commentary"
    FINAL = "final"


class ToolKind(StrEnum):
    COMMAND = "command"
    READ = "read"
    SEARCH = "search"
    LIST = "list"
    PATCH = "patch"
    MCP = "mcp"
    WEB = "web"
    AGENT = "agent"


class ToolOutcome(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    DECLINED = "declined"
    CANCELLED = "cancelled"
    INCOMPLETE = "incomplete"


@dataclass(frozen=True, slots=True)
class MessageCompleted:
    message_id: str
    index: int
    phase: MessagePhase
    text: str
    stream_final: bool

    @classmethod
    def decode(cls, payload: Mapping[str, object]) -> MessageCompleted:
        index = payload["index"]
        stream_final = payload["stream_final"]
        if type(stream_final) is not bool:
            raise TypeError("Invalid message stream_final flag")
        if type(index) is not int or index < 0:
            raise ValueError("Invalid message index")
        return cls(
            _text(payload, "message_id"),
            index,
            MessagePhase(_text(payload, "phase")),
            _text(payload, "text"),
            stream_final,
        )


@dataclass(slots=True)
class PendingText:
    after: int
    phase: MessagePhase | None
    order: int
    parts: list[str] = field(default_factory=list)
    offset: int = 0
    # Journal sequence each part arrived after, so a stream that keeps growing past a
    # committed row (a steer, a tool call) is drawn on both sides of it.
    part_after: list[int] = field(default_factory=list)

    def append(self, offset: int, text: str, after: int) -> bool:
        if self.offset != offset:
            return False
        self.parts.append(text)
        self.part_after.append(after)
        self.offset += len(text.encode("utf-8"))
        return True


class LiveTranscript:
    """Discard speculative text on gaps and keep durable receipts authoritative."""

    def __init__(self) -> None:
        self._order = 0
        self._snapshots: dict[str, tuple[int, int]] = {}
        self._sealed: dict[str, set[tuple[str, str]]] = {}
        self.messages: dict[tuple[str, str], PendingText] = {}
        self.reasoning: dict[tuple[str, str], PendingText] = {}
        self.tools: dict[tuple[str, str], PendingText] = {}
        # Not cleared by reset: a projection rebuilt later must place messages the same way.
        self.stream_anchors = StreamAnchors()

    def reset(self) -> None:
        self._order = 0
        self._snapshots.clear()
        self.messages.clear()
        self.reasoning.clear()
        self.tools.clear()

    def observe(self, frame: Mapping[str, object], after: int) -> None:
        self._order += 1
        kind = frame["kind"]
        if kind == "turn.live_snapshot":
            self._snapshot(frame, after)
            return
        self._observe_delta(frame, after)

    def _observe_delta(self, frame: Mapping[str, object], after: int) -> None:
        match frame["kind"]:
            case "message.delta":
                key = (_text(frame, "turn"), _text(frame, "message_id"))
                phase = MessagePhase(_text(frame, "phase"))
                if ("message", key[1]) not in self._sealed.get(key[0], ()):
                    self._append(
                        self.messages, key, after, phase, frame["offset"], _text(frame, "text")
                    )
            case "reasoning.delta":
                key = (_text(frame, "turn"), _text(frame, "item"))
                if ("reasoning", key[1]) not in self._sealed.get(key[0], ()):
                    self._append(
                        self.reasoning, key, after, None, frame["offset"], _text(frame, "text")
                    )
            case "tool.output":
                key = (_text(frame, "turn"), _text(frame, "tool_id"))
                if ("tool", key[1]) not in self._sealed.get(key[0], ()):
                    self._append(
                        self.tools, key, after, None, frame["offset"], _text(frame, "chunk")
                    )

    def _append(self, streams, key, after, phase, offset, text) -> None:
        if type(offset) is not int or offset < 0:
            raise ValueError("Invalid live UTF-8 offset")
        if not text:
            return
        pending = streams.get(key)
        if pending is None:
            if offset != 0:
                return
            pending = PendingText(after, phase, self._order)
            streams[key] = pending
        if pending.phase != phase or not pending.append(offset, text, after):
            # A subscriber can attach after offset zero. Only a complete durable
            # receipt can fill the gap and provide the message or tool body.
            streams.pop(key)

    def _snapshot(self, frame, after: int) -> None:
        turn = _text(frame, "turn")
        sequence, part, final = frame["sequence"], frame["part"], frame["final"]
        if (
            type(sequence) is not int
            or type(part) is not int
            or part < 0
            or type(final) is not bool
        ):
            raise ValueError("Invalid active turn snapshot header")
        if part == 0:
            self._discard_turn(turn)
            self._snapshots[turn] = (sequence, 0)
        if self._snapshots.get(turn) != (sequence, part):
            raise ValueError(f"Discontinuous active snapshot for turn {turn}")
        for stream in frame["streams"]:
            if stream["kind"] not in {"message.delta", "reasoning.delta", "tool.output"}:
                raise ValueError(f"Invalid active stream for turn {turn}")
            self._order += 1
            self._observe_delta({**stream, "turn": turn}, after)
        if final:
            del self._snapshots[turn]
        else:
            self._snapshots[turn] = (sequence, part + 1)

    def visible(self, turn: str) -> bool:
        return turn not in self._snapshots

    def _discard_turn(self, turn: str) -> None:
        for streams in (self.messages, self.reasoning, self.tools):
            for key in tuple(streams):
                if key[0] == turn:
                    del streams[key]

    def commit(self, event) -> None:
        kind = event["kind"]
        if kind not in {"message.completed", "reasoning.summary", "tool.finished", "turn.finished"}:
            return
        turn, payload = event["turn"], event["payload"]
        if kind == "turn.finished":
            self._discard_turn(turn)
            self._snapshots.pop(turn, None)
            self._sealed.pop(turn, None)
            return
        stream_kind, identity, streams = {
            "message.completed": ("message", "message_id", self.messages),
            "reasoning.summary": ("reasoning", "item", self.reasoning),
            "tool.finished": ("tool", "tool_id", self.tools),
        }[kind]
        key = payload[identity]
        pending = streams.pop((turn, key), None)
        if pending is not None and kind == "message.completed":
            self.stream_anchors.record(turn, key, pending.after)
        self._sealed.setdefault(turn, set()).add((stream_kind, key))


def _text(fields: Mapping[str, object], name: str) -> str:
    value = fields[name]
    if not isinstance(value, str):
        raise TypeError(f"Invalid transcript field {name}")
    return value
