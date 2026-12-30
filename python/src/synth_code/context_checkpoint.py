"""The summary a long turn writes for itself when its context fills up.

The runtime records it as `step.checkpoint_written`, never as `message.completed`, and reads an older
journal's message the same way (`src/checkpoint_text.rs`). It is the agent's note to itself, not an answer:
a client shows one quiet row, and the text only when the person opens the row.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from .limits import LIMITS

__all__ = ("CHECKPOINT_LABEL", "CheckpointSizes", "checkpoint_text", "saved_checkpoint")

CHECKPOINT_LABEL = "Context summarised"


def saved_checkpoint(event: Mapping) -> dict[str, object] | None:
    """Present a durable journal boundary without copying potentially private summary text into chat."""
    if event.get("kind") != "context.checkpoint":
        return None
    payload = event.get("payload")
    if not isinstance(payload, Mapping):
        return None
    through, seq = payload.get("through"), event.get("seq")
    if type(through) is not int or type(seq) is not int or not 0 < through < seq:
        return None
    label = "Checkpoint"
    if str(payload.get("id", "")).startswith("model-switch-"):
        label = "Model switch checkpoint"
    return {
        "seq": seq, "recipient": "core", "role": "activity", "turn": None,
        "text": f"{label} · through #{through}", "checkpoint_through": through,
    }


def checkpoint_text(payload: Mapping[str, object]) -> str:
    """The note, for a row that is open. The journal keeps all of a longer one."""
    text = payload.get("text")
    if not isinstance(text, str):
        return ""
    limit = LIMITS.desktop_checkpoint_chars_max
    return text if len(text) <= limit else text[:limit] + "…"


@dataclass(slots=True)
class _Size:
    before: int | None
    began: datetime | None
    written: int | None = None
    ended: datetime | None = None
    applied: bool = False
    after: int | None = None
    applied_at: int | None = None
    measured_at: int | None = None
    first_after: int | None = None


class CheckpointSizes:
    """What each summary saved: the tokens that went to the model before and after it, and how long it took."""

    def __init__(self) -> None:
        self._sizes: dict[str, list[_Size]] = {}

    def observe(self, event: Mapping[str, object]) -> None:
        turn, data = event.get("turn"), event.get("payload")
        if not isinstance(turn, str) or not isinstance(data, Mapping):
            return
        sizes = self._sizes.setdefault(turn, []) if event["kind"] == "step.checkpoint_requested" else self._sizes.get(turn)
        if sizes is None:
            return
        if event["kind"] == "step.checkpoint_requested":
            sizes.append(_Size(_tokens(data, "projected_input_tokens"), _instant(event.get("at"))))
        elif event["kind"] == "step.checkpoint_written":
            sizes[-1].written, sizes[-1].ended = event["seq"], _instant(event.get("at"))
        elif event["kind"] == "step.checkpoint_applied":
            sizes[-1].applied = True
            sizes[-1].applied_at = event.get("seq")
        elif event["kind"] == "step.answered" and sizes[-1].applied and sizes[-1].after is None:
            receipt = data.get("receipt")
            sizes[-1].after = _tokens(receipt.get("usage") if isinstance(receipt, Mapping) else None, "input_tokens")
            if sizes[-1].measured_at is None:
                sizes[-1].measured_at = event.get("seq")
                sizes[-1].first_after = sizes[-1].after

    def comparison(self, turn: str) -> dict[str, int] | None:
        """Use the first answered step after application. A later answer could contain newly added input."""
        sizes = self._sizes.get(turn)
        if not sizes:
            return None
        last = sizes[-1]
        if (type(last.written) is not int or type(last.applied_at) is not int or type(last.measured_at) is not int
                or not 0 < last.written < last.applied_at < last.measured_at or not last.before or not last.first_after):
            return None
        return {"written": last.written, "applied": last.applied_at, "measured": last.measured_at,
                "estimated_before": last.before, "measured_after": last.first_after}

    def label(self, seq: int) -> str:
        """The row of the summary written at SEQ, with what is known of it."""
        size = next((size for sizes in self._sizes.values() for size in sizes if size.written == seq), None)
        if size is None:
            return CHECKPOINT_LABEL
        counts = f"{_short(size.before)} → {_short(size.after)} tokens" if size.before and size.after else ""
        took = f"{(size.ended - size.began).total_seconds():.0f} s" if size.began and size.ended else ""
        return " · ".join(filter(None, (CHECKPOINT_LABEL, counts, took)))


def _tokens(fields: object, name: str) -> int | None:
    value = fields.get(name) if isinstance(fields, Mapping) else None
    return value if type(value) is int and value > 0 else None


def _short(count: int) -> str:
    return str(count) if count < 1000 else f"{count / 1000:.0f}k"


def _instant(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
