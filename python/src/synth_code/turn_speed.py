"""How fast the model that drives a turn answers: one definition for the Mac app and the terminal.

- Speed: the output tokens of the turn's steps, reasoning included, for each second between the first and the last
  token of those steps. The wait for a first token is not in it.
- Time to first token: the median over the steps, by itself.
- Steps without the times of their tokens (an older runtime) never mix with timed ones. When no step has them, the
  speed is over whole steps and says so.
- A step without reported usage gives no number, and fewer than MIN_TOKENS give no speed.
- A step whose tokens came in one piece (under MIN_WRITING_MS) counts for the time to first token alone.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime


def _median(values: list[int]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2.0

__all__ = ["MIN_TOKENS", "ModelSpeed", "TurnSpeeds"]

MIN_TOKENS = 20
# A short answer often arrives in one piece: the time between its tokens then says nothing of the model.
MIN_WRITING_MS = 200


@dataclass(frozen=True, slots=True)
class ModelSpeed:
    model: str
    tokens_per_second: float | None
    first_token_seconds: float | None
    # The speed is over whole steps, so the wait for the first token is in it.
    includes_wait: bool
    # The part of the input that the provider still had, and the output that was reasoning. None: not reported.
    cached_share: float | None = None
    thinking_tokens: int | None = None

    @property
    def rate(self) -> str:
        """`210 tok/s`, for a line with no room for more. Empty when no speed was measured."""
        rate = self.tokens_per_second
        return "" if rate is None else f"{rate:.0f} tok/s" if rate >= 10 else f"{rate:.1f} tok/s"

    @property
    def words(self) -> str:
        """`210 tok/s · 3.3 s to first token · 92% cached · 1240 thinking`: what is known of them."""
        wait = "" if self.first_token_seconds is None else f"{self.first_token_seconds:.1f} s to first token"
        cached = "" if self.cached_share is None else f"{self.cached_share:.0%} cached"
        thinking = f"{self.thinking_tokens} thinking" if self.thinking_tokens is not None else ""
        return " · ".join(filter(None, (self.rate, wait, cached, thinking)))

    def to_wire(self) -> dict[str, str]:
        return {"model": self.model, "words": self.words} | (
            {"rate": self.rate} if self.rate else {}) | ({"note": "incl. wait"} if self.includes_wait else {})


@dataclass(frozen=True, slots=True)
class _Step:
    model: str
    tokens: int | None
    # From the first to the last token; None when the runtime did not keep them.
    writing_ms: int | None
    first_token_ms: int | None
    whole_ms: int | None
    sent: int | None
    cached: int | None
    thinking: int | None


@dataclass(slots=True)
class _Turn:
    steps: list[_Step] = field(default_factory=list)
    requested: datetime | None = None


class TurnSpeeds:
    """Reads `step.requested` and `step.answered`. Each turn has its own steps, so no other agent's work is in it."""

    def __init__(self) -> None:
        self._turns: dict[str, _Turn] = {}
        self.revision = 0

    def observe(self, event: Mapping[str, object]) -> None:
        kind, turn = event.get("kind"), event.get("turn")
        if kind not in ("step.requested", "step.answered") or not isinstance(turn, str):
            return
        held = self._turns.setdefault(turn, _Turn())
        if kind == "step.requested":
            held.requested = _instant(event.get("at"))
            return
        began, held.requested = held.requested, None
        payload = event.get("payload")
        receipt = payload.get("receipt") if isinstance(payload, Mapping) else None
        if isinstance(receipt, Mapping) and isinstance(model := receipt.get("model"), str) and model:
            held.steps.append(_step(model, receipt, began, _instant(event.get("at"))))
            self.revision += 1

    def requested_at(self, turn: str) -> float | None:
        """UTC seconds for the current unanswered step. A request contributes zero incoming events."""
        held = self._turns.get(turn)
        when = held.requested if held else None
        if when is None or when.tzinfo is None:
            return None
        return when.timestamp()

    def of(self, turn: object) -> tuple[ModelSpeed, ...]:
        """One entry for each model that drove TURN, in the order they began."""
        held = self._turns.get(turn) if isinstance(turn, str) else None
        steps = held.steps if held else []
        found = (_speed(model, [step for step in steps if step.model == model])
                 for model in dict.fromkeys(step.model for step in steps))
        return tuple(speed for speed in found if speed.words)

    def line(self, turn: object) -> str:
        """All of `of(TURN)` for one row; the models are named when there are several."""
        found = self.of(turn)
        return " · ".join(f"{speed.model} {speed.words}" if len(found) > 1 else speed.words for speed in found)


def _step(model: str, receipt: Mapping[str, object], began: datetime | None, ended: datetime | None) -> _Step:
    usage, timing = receipt.get("usage"), receipt.get("timing")
    first = _count(timing, "first_token_ms")
    last = _count(timing, "last_token_ms")
    whole = _count(timing, "answered_ms")
    if whole is None and began is not None and ended is not None:
        whole = round((ended - began).total_seconds() * 1000)
    writing = last - first if first is not None and last is not None and last - first >= MIN_WRITING_MS else None
    return _Step(model, _count(usage, "output_tokens"), writing, first, whole, _count(usage, "input_tokens"),
                 _count(_part(usage, "input_tokens_details"), "cached_tokens"),
                 _count(_part(usage, "output_tokens_details"), "reasoning_tokens"))


def _speed(model: str, steps: list[_Step]) -> ModelSpeed:
    waits = [step.first_token_ms for step in steps if step.first_token_ms is not None]
    timed = [(step.tokens, step.writing_ms) for step in steps if step.first_token_ms is not None]
    whole = not waits
    spans = [(step.tokens, step.whole_ms) for step in steps] if whole else timed
    known = [(tokens, span) for tokens, span in spans if tokens is not None and span]
    tokens, milliseconds = sum(row[0] for row in known), sum(row[1] for row in known)
    rate = tokens * 1000 / milliseconds if tokens >= MIN_TOKENS and milliseconds > 0 else None
    read = [(step.cached, step.sent) for step in steps if step.cached is not None and step.sent]
    thought = [step.thinking for step in steps if step.thinking is not None]
    return ModelSpeed(
        model, rate, _median(waits) / 1000 if waits else None, whole and rate is not None,
        cached_share=min(1.0, sum(row[0] for row in read) / sum(row[1] for row in read)) if read and len(read) == len(steps) else None,
        thinking_tokens=sum(thought) if thought and len(thought) == len(steps) else None)


def _part(usage: object, name: str) -> object:
    return usage.get(name) if isinstance(usage, Mapping) else None


def _count(fields: object, name: str) -> int | None:
    value = fields.get(name) if isinstance(fields, Mapping) else None
    return value if type(value) is int and value >= 0 else None


def _instant(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
