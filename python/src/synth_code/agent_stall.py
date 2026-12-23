"""A worker the runtime found without progress: the one decoder of `agent.stalled`, and its words (SUB-241)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from .agent_labels import elapsed_label

__all__ = ["RESUMED", "STALLED", "LastSign", "Stall", "StallReason"]

STALLED = "agent.stalled"
RESUMED = "agent.resumed"


class StallReason(StrEnum):
    PROVIDER_RETRY = "provider_retry"
    MODEL_SILENT = "model_silent"
    UNKNOWN = "unknown"


class LastSign(StrEnum):
    FACT = "fact"
    OUTPUT = "output"


# The journal facts a worker's own turn ends on. Another fact is "last event".
_SIGNS = {
    "turn.reserved": "turn start",
    "turn.started": "turn start",
    "step.requested": "model request",
    "step.answered": "model answer",
    "tool.settled": "tool result",
    "tool.finished": "tool result",
    "message.completed": "reply",
}


@dataclass(frozen=True, slots=True)
class Stall:
    role: str
    silent_ms: int
    reason: StallReason
    reason_label: str
    """Empty when the runtime does not know the reason."""
    sign_label: str
    sign_seq: int | None
    """The journal event of the last sign of life. `None`: it was streamed output, which has no event."""

    @classmethod
    def decode(cls, payload: Mapping) -> Stall:
        reason, sign = payload["reason"], payload["last_sign"]
        kind = StallReason(reason["kind"])
        words = {
            StallReason.PROVIDER_RETRY: lambda: f"{reason['label']} · Retrying",
            StallReason.MODEL_SILENT: lambda: "No model answer",
            StallReason.UNKNOWN: lambda: "",
        }[kind]()
        if LastSign(sign["kind"]) is LastSign.OUTPUT:
            last, seq = "output", None
        else:
            last, seq = _SIGNS.get(sign["fact"], "event"), int(sign["seq"])
        return cls(payload["role"], int(payload["silent_ms"]), kind, words, last, seq)

    @property
    def cause(self) -> str:
        """The reason alone, for a row that already says how long."""
        return self.reason_label or "No output"

    @property
    def label(self) -> str:
        """`5m 0s since model request · No model answer`."""
        since = f"{elapsed_label(self.silent_ms)} since {self.sign_label}"
        return f"{since} · {self.reason_label}" if self.reason_label else since
