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


class _DisplayState(StrEnum):
    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            return cls.UNKNOWN
        return None


class ToolKind(_DisplayState):
    UNKNOWN = "?"
    COMMAND = "command"
    READ = "read"
    SEARCH = "search"
    LIST = "list"
    PATCH = "patch"
    MCP = "mcp"
    WEB = "web"
    AGENT = "agent"


class ToolOutcome(_DisplayState):
    UNKNOWN = "?"
    COMPLETED = "completed"
    FAILED = "failed"
    DECLINED = "declined"
    SUPERSEDED = "superseded"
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


class LiveStreamKind(StrEnum):
    MESSAGE_DELTA = "message.delta"
    REASONING_DELTA = "reasoning.delta"
    TOOL_OUTPUT = "tool.output"
    SNAPSHOT = "turn.live_snapshot"


_LIVE_KINDS = {kind.value: kind for kind in LiveStreamKind}


@dataclass(frozen=True, slots=True)
class TextDelta:
    kind: LiveStreamKind
    identity: str
    phase: MessagePhase | None
    offset: int
    text: str

    @classmethod
    def decode(cls, frame: Mapping[str, object], kind: LiveStreamKind) -> TextDelta:
        offset = frame["offset"]
        if type(offset) is not int or offset < 0:
            raise ValueError("Invalid live UTF-8 offset")
        match kind:
            case LiveStreamKind.MESSAGE_DELTA:
                return cls(
                    kind, _text(frame, "message_id"), MessagePhase(_text(frame, "phase")),
                    offset, _text(frame, "text"),
                )
            case LiveStreamKind.REASONING_DELTA:
                return cls(kind, _text(frame, "item"), None, offset, _text(frame, "text"))
            case LiveStreamKind.TOOL_OUTPUT:
                return cls(kind, _text(frame, "tool_id"), None, offset, _text(frame, "chunk"))
            case _:
                raise ValueError(f"Invalid nested live transcript stream {kind}")


@dataclass(frozen=True, slots=True)
class LiveSnapshot:
    sequence: int
    part: int
    final: bool
    streams: tuple[TextDelta, ...]

    @classmethod
    def decode(cls, frame: Mapping[str, object]) -> LiveSnapshot:
        sequence, part, final = frame["sequence"], frame["part"], frame["final"]
        if (
            type(sequence) is not int
            or type(part) is not int
            or part < 0
            or type(final) is not bool
        ):
            raise ValueError("Invalid active turn snapshot header")
        decoded = tuple(
            TextDelta.decode(stream, LiveStreamKind(stream["kind"])) for stream in frame["streams"]
        )
        return cls(sequence, part, final, decoded)


class AppendOutcome(StrEnum):
    APPENDED = "appended"
    DUPLICATE = "duplicate"  # every byte already held: a replayed or rewound delta
    CONFLICT = "conflict"  # overlaps held bytes but disagrees, or splits a UTF-8 sequence
    GAP = "gap"  # starts past the held tail: bytes are missing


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

    def append(self, offset: int, text: str, after: int) -> AppendOutcome:
        if offset > self.offset:
            return AppendOutcome.GAP
        data = text.encode("utf-8")
        if offset < self.offset:
            held = self.offset - offset
            overlap = min(held, len(data))
            tail = "".join(self.parts).encode("utf-8")[offset : offset + overlap]
            if tail != data[:overlap]:
                return AppendOutcome.CONFLICT
            if overlap == len(data):
                return AppendOutcome.DUPLICATE
            # The overlap equals the held tail, which ends on a UTF-8 boundary, and UTF-8
            # is self-synchronizing: the remainder always starts on a boundary of `data`.
            data = data[overlap:]
            text = data.decode("utf-8")
        self.parts.append(text)
        self.part_after.append(after)
        self.offset += len(data)
        return AppendOutcome.APPENDED


class LiveTranscript:
    """Discard speculative text on gaps and keep durable receipts authoritative."""

    def __init__(self) -> None:
        self._order = 0
        self._snapshots: dict[str, tuple[int, int]] = {}
        self._sealed: dict[str, set[tuple[str, str]]] = {}
        # Not cleared by reset: a late delta for a finished turn must never render.
        self._finished: set[str] = set()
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
        kind = _LIVE_KINDS.get(frame["kind"])
        if kind is None:
            return
        turn = _text(frame, "turn")
        if turn in self._finished:
            return
        if kind is LiveStreamKind.SNAPSHOT:
            self._snapshot(turn, LiveSnapshot.decode(frame), after)
        else:
            self._observe_delta(turn, TextDelta.decode(frame, kind), after)

    def _observe_delta(self, turn: str, delta: TextDelta, after: int) -> None:
        match delta.kind:
            case LiveStreamKind.MESSAGE_DELTA:
                stream_kind, streams = "message", self.messages
            case LiveStreamKind.REASONING_DELTA:
                stream_kind, streams = "reasoning", self.reasoning
            case LiveStreamKind.TOOL_OUTPUT:
                stream_kind, streams = "tool", self.tools
            case _:
                raise ValueError(f"Invalid live transcript delta {delta.kind}")
        if (stream_kind, delta.identity) not in self._sealed.get(turn, ()):
            self._append(streams, (turn, delta.identity), after, delta.phase, delta.offset, delta.text)

    def _append(self, streams, key, after, phase, offset, text) -> None:
        if not text:
            return
        pending = streams.get(key)
        if pending is None:
            if offset != 0:
                return
            pending = PendingText(after, phase, self._order)
            streams[key] = pending
        if pending.phase != phase:
            streams.pop(key)
            return
        if pending.append(offset, text, after) is AppendOutcome.GAP:
            # Bytes are missing. Only a complete durable receipt can fill the gap
            # and provide the message or tool body. A duplicate or a conflicting
            # overlap keeps the bytes already held.
            streams.pop(key)

    def _snapshot(self, turn: str, snapshot: LiveSnapshot, after: int) -> None:
        sequence, part = snapshot.sequence, snapshot.part
        if part == 0:
            self._discard_turn(turn)
            self._snapshots[turn] = (sequence, 0)
        if self._snapshots.get(turn) != (sequence, part):
            raise ValueError(f"Discontinuous active snapshot for turn {turn}")
        for stream in snapshot.streams:
            self._order += 1
            self._observe_delta(turn, stream, after)
        if snapshot.final:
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
        # The terminal supplies its already-decoded event. Older fixture and pack
        # callers can still provide the minimal wire receipt used for sealing.
        from .renderer_events import (
            ReasoningSummary,
            RenderEvent,
            ToolFinished,
            TurnFinished,
        )

        if isinstance(event, RenderEvent):
            turn = event.turn
            match event.transcript:
                case MessageCompleted(message_id=key):
                    self._seal(turn, "message", key, self.messages)
                case ReasoningSummary(item=key):
                    self._seal(turn, "reasoning", key, self.reasoning)
                case ToolFinished(tool_id=key):
                    self._seal(turn, "tool", key, self.tools)
                case TurnFinished():
                    self._finish_turn(turn)
            return
        match event["kind"]:
            case "message.completed":
                self._seal(event["turn"], "message", event["payload"]["message_id"], self.messages)
            case "reasoning.summary":
                self._seal(event["turn"], "reasoning", event["payload"]["item"], self.reasoning)
            case "tool.finished":
                self._seal(event["turn"], "tool", event["payload"]["tool_id"], self.tools)
            case "turn.finished":
                self._finish_turn(event["turn"])

    def has_message(self, turn: str) -> bool:
        return any(key[0] == turn for key in self.messages)

    def _finish_turn(self, turn: str) -> None:
        self._finished.add(turn)
        self._discard_turn(turn)
        self._snapshots.pop(turn, None)
        self._sealed.pop(turn, None)

    def _seal(self, turn: str, stream_kind: str, key: str, streams) -> None:
        pending = streams.pop((turn, key), None)
        if pending is not None and stream_kind == "message":
            self.stream_anchors.record(turn, key, pending.after)
        self._sealed.setdefault(turn, set()).add((stream_kind, key))


def _text(fields: Mapping[str, object], name: str) -> str:
    value = fields[name]
    if not isinstance(value, str):
        raise TypeError(f"Invalid transcript field {name}")
    return value
