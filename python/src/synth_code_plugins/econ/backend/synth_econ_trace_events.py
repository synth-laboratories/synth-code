"""Decode one recorded event log: keep every event, and name every line that is not one.

A runner's log is untrusted. Codex writes warnings, and their continuation lines, into the same
file as its events, and a killed runner leaves a last line cut short. Such a line becomes a
``LineGap`` with its number, size and digest. The original bytes stay in the object store.
"""

from __future__ import annotations

import hashlib
import json
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

__all__ = [
    "LINE_GAPS_SCHEMA",
    "EventStream",
    "EventStreamError",
    "EventStreamRefusal",
    "LineGap",
    "LineGapKind",
    "StreamEnd",
    "TokenUsage",
    "read_event_stream",
]

LINE_GAPS_SCHEMA = "econ-trace.event-line-gaps/1"
MAX_STREAM_BYTES = 256 * 1024 * 1024
MAX_STREAM_LINES = 1_000_000
_GZIP_MAGIC = b"\x1f\x8b"
_GZIP_WINDOW = 31


class LineGapKind(StrEnum):
    NOT_JSON = "not_json"
    NOT_AN_EVENT = "not_an_event"
    NOT_UTF8 = "not_utf8"
    CUT_SHORT = "cut_short"


class StreamEnd(StrEnum):
    WHOLE = "whole"
    COMPRESSION_CUT = "compression_cut"


class EventStreamRefusal(StrEnum):
    NO_READABLE_EVENT = "no_readable_event"
    COMPRESSION_DAMAGED = "compression_damaged"
    STREAM_TOO_LARGE = "stream_too_large"
    TOO_MANY_LINES = "too_many_lines"


class EventStreamError(ValueError):
    """The log cannot be read as events at all."""

    def __init__(self, code: EventStreamRefusal, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class LineGap:
    line: int
    size: int
    sha256: str
    kind: LineGapKind

    def to_dict(self) -> dict[str, int | str]:
        return {"line": self.line, "bytes": self.size, "sha256": self.sha256, "kind": self.kind.value}


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Token counts as the provider reported them. ``None`` is a count nobody reported."""

    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_write_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_output_tokens: int | None = None

    @classmethod
    def from_payload(cls, payload: object) -> TokenUsage | None:
        """Return the reported counts, or ``None`` when the row is not a usage record."""
        if type(payload) is not dict or not payload:
            return None
        if not payload.keys() <= set(cls.__slots__):
            return None
        if any(value is not None and (type(value) is not int or value < 0) for value in payload.values()):
            return None
        return cls(**payload)

    def plus(self, other: TokenUsage) -> TokenUsage:
        """Add two reports. A count missing from either side stays unknown."""

        def add(left: int | None, right: int | None) -> int | None:
            return None if left is None or right is None else left + right

        return TokenUsage(
            add(self.input_tokens, other.input_tokens),
            add(self.cached_input_tokens, other.cached_input_tokens),
            add(self.cache_write_input_tokens, other.cache_write_input_tokens),
            add(self.output_tokens, other.output_tokens),
            add(self.reasoning_output_tokens, other.reasoning_output_tokens),
        )

    def known(self) -> dict[str, int]:
        counts = {
            "input_tokens": self.input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "cache_write_input_tokens": self.cache_write_input_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_output_tokens": self.reasoning_output_tokens,
        }
        return {name: count for name, count in counts.items() if count is not None}


@dataclass(frozen=True, slots=True)
class EventStream:
    events: tuple[Mapping[str, object], ...]
    gaps: tuple[LineGap, ...]
    end: StreamEnd

    @property
    def complete(self) -> bool:
        return not self.gaps and self.end is StreamEnd.WHOLE

    def gap_record(self, *, call_id: str, events_sha256: str) -> dict[str, object]:
        """The object that lists each unread line. Equal logs give equal bytes."""
        return {
            "schema": LINE_GAPS_SCHEMA,
            "call": call_id,
            "events": events_sha256,
            "stream": self.end.value,
            "lines": [gap.to_dict() for gap in self.gaps],
        }

    def describe_gaps(self, call_id: str) -> str:
        parts = []
        if self.gaps:
            noun = "line is" if len(self.gaps) == 1 else "lines are"
            parts.append(
                f"{len(self.gaps)} {noun} not an event, the first at line {self.gaps[0].line}"
            )
        if self.end is StreamEnd.COMPRESSION_CUT:
            parts.append("the compressed log ends early")
        return f"Event log of call {call_id}: {'; '.join(parts)}"


def _inflate(raw: bytes) -> tuple[bytes, StreamEnd]:
    if not raw.startswith(_GZIP_MAGIC):
        if len(raw) > MAX_STREAM_BYTES:
            raise EventStreamError(EventStreamRefusal.STREAM_TOO_LARGE, f"{len(raw)} bytes")
        return raw, StreamEnd.WHOLE
    chunks: list[bytes] = []
    size = 0
    rest = raw
    while rest:
        member = zlib.decompressobj(_GZIP_WINDOW)
        try:
            chunk = member.decompress(rest, MAX_STREAM_BYTES - size + 1)
        except zlib.error as exc:
            raise EventStreamError(EventStreamRefusal.COMPRESSION_DAMAGED, str(exc)) from exc
        size += len(chunk)
        if size > MAX_STREAM_BYTES:
            raise EventStreamError(EventStreamRefusal.STREAM_TOO_LARGE, f"over {MAX_STREAM_BYTES} bytes")
        chunks.append(chunk)
        if not member.eof:
            return b"".join(chunks), StreamEnd.COMPRESSION_CUT
        rest = member.unused_data
    return b"".join(chunks), StreamEnd.WHOLE


def _parse(line: bytes) -> tuple[object, LineGapKind | None]:
    try:
        return json.loads(line.decode("utf-8")), None
    except UnicodeDecodeError:
        return None, LineGapKind.NOT_UTF8
    except (ValueError, RecursionError):
        return None, LineGapKind.NOT_JSON


def _whole_document(payload: bytes) -> tuple[Mapping[str, object], ...] | None:
    """A log may be one JSON array of events, or one event spread over several lines."""
    if not payload.lstrip().startswith((b"[", b"{")):
        return None
    value, gap = _parse(payload)
    if gap is not None:
        return None
    items = value if isinstance(value, list) else [value]
    if items and all(isinstance(item, dict) for item in items):
        return tuple(items)
    return None


def read_event_stream(raw: bytes) -> EventStream:
    """Decode ``raw``, plain or gzip. Refuse a log that holds no readable event."""
    payload, end = _inflate(raw)
    whole = _whole_document(payload)
    if whole is not None:
        return EventStream(whole, (), end)
    lines = payload.split(b"\n")
    if len(lines) > MAX_STREAM_LINES:
        raise EventStreamError(EventStreamRefusal.TOO_MANY_LINES, f"{len(lines)} lines")
    events: list[Mapping[str, object]] = []
    gaps: list[LineGap] = []
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        value, kind = _parse(line)
        if kind is None and isinstance(value, dict):
            events.append(value)
            continue
        if kind is None:
            kind = LineGapKind.NOT_AN_EVENT
        elif number == len(lines):
            kind = LineGapKind.CUT_SHORT
        gaps.append(LineGap(number, len(line), hashlib.sha256(line).hexdigest(), kind))
    if not events:
        raise EventStreamError(
            EventStreamRefusal.NO_READABLE_EVENT, f"{len(gaps)} lines, none of them an event"
        )
    return EventStream(tuple(events), tuple(gaps), end)
