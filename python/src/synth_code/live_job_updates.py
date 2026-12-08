"""Coalesce observational job frames at the terminal's presentation boundary."""

from __future__ import annotations

from dataclasses import dataclass, field
from math import ceil
from typing import Any

from .limits import LIMITS

__all__ = ["LiveJobUpdates"]

INTERVAL = LIMITS.live_job_update_interval_seconds


@dataclass(frozen=True, slots=True)
class LiveJobFrame:
    source: str
    revision: int
    wire: dict[str, Any]

    @classmethod
    def decode(cls, body: dict[str, Any]) -> LiveJobFrame:
        source, frame = body["source"], body["frame"]
        revision = frame["revision"]
        if not isinstance(source, str) or type(revision) is not int or revision < 0:
            raise ValueError("Invalid live job source identity or revision")
        return cls(source, revision, body)


@dataclass(slots=True)
class LiveJobUpdates:
    deadline: float = 0.0
    pending: dict[str, LiveJobFrame] = field(default_factory=dict)

    def retain(self, body: dict[str, Any]) -> None:
        frame = LiveJobFrame.decode(body)
        latest = self.pending.get(frame.source)
        if latest is None or frame.revision > latest.revision:
            self.pending[frame.source] = frame

    def drain(self, now: float) -> tuple[dict[str, Any], ...]:
        if not self.pending or now < self.deadline:
            return ()
        frames = tuple(frame.wire for frame in self.pending.values())
        self.pending.clear()
        self.deadline = now + INTERVAL
        return frames

    def timeout_ms(self, now: float) -> int | None:
        return max(0, ceil((self.deadline - now) * 1000)) if self.pending else None
