"""What a card says about the review of its action (SUB-1539). `src/auto_approve.rs` keeps the review and decides `runs`."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from .approval_marks import visible
from .wire import boolean, choice, obj, opt_obj, text

__all__ = ("WAITS_BECAUSE", "Advice", "Decision", "Hold", "Result", "Risk", "read_advice")


class Result(StrEnum):
    JUDGED = "judged"
    FAILED = "failed"


class Risk(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class Decision(StrEnum):
    ADVICE = "advice"
    RUNS = "runs"
    WAITS = "waits"


class Hold(StrEnum):
    """Why an action waits that was reviewed while low-risk actions could run."""

    DENIED = "denied"
    FAILED = "failed"
    RISK = "risk"
    OLD_TEXT_LEFT_OUT = "old_text_left_out"
    HIDDEN_TEXT = "hidden_text"
    BUILD_FILE = "build_file"
    RESERVED = "reserved"
    STOPPED = "stopped"


WAITS_BECAUSE: Mapping[Hold, str] = MappingProxyType({
    Hold.DENIED: "The reviewer said no", Hold.FAILED: "No answer from the reviewer", Hold.RISK: "Not a clear yes to a low risk",
    Hold.OLD_TEXT_LEFT_OUT: "The old text was too long for the reviewer", Hold.BUILD_FILE: "It can write a file that a build runs",
    Hold.HIDDEN_TEXT: "The change contains invisible or directional characters",
    Hold.RESERVED: "Only you decide this", Hold.STOPPED: "The reviewer had stopped for this turn",
})


@dataclass(frozen=True, slots=True)
class Advice:
    line: str


def read_advice(entry: Mapping[str, object], at: str) -> Advice | None:
    """The review of the pending card ENTRY, None without one. Raises WireError."""
    review = opt_obj(entry, "advice", at)
    if review is None:
        return None
    if choice(review, "result", f"{at}.result", Result) == Result.FAILED:
        return Advice(f"No advice · {visible(text(review, 'cause', f'{at}.cause'))}")
    decided = obj(review, "decided", at)
    match Decision(choice(decided, "decision", f"{at}.decided", Decision)):
        case Decision.WAITS:
            says = f"Waits · {WAITS_BECAUSE[Hold(choice(decided, 'why', f'{at}.decided', Hold))]}"
        case Decision.RUNS:
            says = "The reviewer allowed it"
        case Decision.ADVICE:
            says = "Advice: would run" if boolean(review, "runs", f"{at}.runs") else "Advice: would wait"
    risk = choice(review, "risk_level", f"{at}.risk_level", Risk)
    return Advice(f"{says} · {risk} risk · {visible(text(review, 'rationale', f'{at}.rationale'))}")
