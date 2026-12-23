"""Where a completed message sits among the transcript blocks committed around it.

A message streamed live is drawn where its first chunk arrived. When it completes
after later rows (a steer, a tool call), it keeps that place. History replay has no
stream, so the message sits at its `message.completed` sequence.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "NotStreamed", "StreamAnchor", "StreamAnchors", "StreamedAfter",
    "committed_key", "live_key", "message_key",
]


@dataclass(frozen=True, slots=True)
class StreamedAfter:
    """The message's live stream started right after journal event `sequence`."""

    sequence: int


@dataclass(frozen=True, slots=True)
class NotStreamed:
    """No live stream was seen: history replay, or a stream dropped on a gap."""


StreamAnchor = StreamedAfter | NotStreamed
_NOT_STREAMED = NotStreamed()


class StreamAnchors:
    """Stream starts of committed messages, kept for the session so rebuilds agree."""

    def __init__(self) -> None:
        self._starts: dict[tuple[str, str], StreamedAfter] = {}

    def record(self, turn: str, message_id: str, after: int) -> None:
        self._starts[(turn, message_id)] = StreamedAfter(after)

    def anchor(self, turn: str, message_id: str) -> StreamAnchor:
        return self._starts.get((turn, message_id), _NOT_STREAMED)


# Placement keys are ascending integers: a committed block at seq S has key 2S; a
# message whose stream started after seq A has key 2A+1, between A and A+1.
def committed_key(sequence: int) -> int:
    return 2 * sequence


def message_key(anchor: StreamAnchor, sequence: int) -> int:
    match anchor:
        case StreamedAfter(sequence=after) if after < sequence:
            return 2 * after + 1
        case _:
            return committed_key(sequence)


def live_key(after: int) -> int:
    """Live text that arrived after seq `after` follows every block placed at or before it."""
    return 2 * after + 1
