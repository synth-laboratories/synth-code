"""Pin upstream gepa-ai callback events as JSON receipts (SYN-6482).

Upstream ``gepa`` hands each callback a TypedDict that may hold live engine
objects (``GEPAState``, ``DataLoader``, exceptions). A receipt keeps every
JSON-representable field verbatim, names what it drops, and stamps a cursor
ordinal so a replay can be compared against the receipts that produced it.
This module has no dependency on ``gepa`` or Glyph: the recorder (which runs
the real upstream engine) and the replay share it.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

__all__ = (
    "CALLBACKS",
    "DROPPED_FIELDS",
    "Receipt",
    "ReceiptError",
    "ReceiptRecorder",
    "UpstreamIdentity",
    "receipt_from_event",
)


class Callback(StrEnum):
    """Every callback method on upstream ``gepa.core.callbacks.GEPACallback``."""

    OPTIMIZATION_START = "on_optimization_start"
    OPTIMIZATION_END = "on_optimization_end"
    ITERATION_START = "on_iteration_start"
    ITERATION_END = "on_iteration_end"
    CANDIDATE_SELECTED = "on_candidate_selected"
    MINIBATCH_SAMPLED = "on_minibatch_sampled"
    EVALUATION_START = "on_evaluation_start"
    EVALUATION_END = "on_evaluation_end"
    EVALUATION_SKIPPED = "on_evaluation_skipped"
    VALSET_EVALUATED = "on_valset_evaluated"
    REFLECTIVE_DATASET_BUILT = "on_reflective_dataset_built"
    PROPOSAL_START = "on_proposal_start"
    PROPOSAL_END = "on_proposal_end"
    CANDIDATE_ACCEPTED = "on_candidate_accepted"
    CANDIDATE_REJECTED = "on_candidate_rejected"
    MERGE_ATTEMPTED = "on_merge_attempted"
    MERGE_ACCEPTED = "on_merge_accepted"
    MERGE_REJECTED = "on_merge_rejected"
    PARETO_FRONT_UPDATED = "on_pareto_front_updated"
    STATE_SAVED = "on_state_saved"
    BUDGET_UPDATED = "on_budget_updated"
    ERROR = "on_error"


CALLBACKS = tuple(Callback)

# Live engine handles and local paths never cross into a receipt. ``exception``
# is kept as its type and message under ``exception`` instead.
DROPPED_FIELDS = frozenset({"state", "final_state", "trainset_loader", "run_dir"})


class ReceiptError(ValueError):
    """An upstream event could not be pinned faithfully."""


@dataclass(frozen=True, slots=True)
class UpstreamIdentity:
    package: str
    version: str
    commit: str
    source: str

    def as_json(self) -> dict[str, str]:
        return {
            "package": self.package,
            "version": self.version,
            "commit": self.commit,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class Receipt:
    cursor: int
    callback: Callback
    event: dict[str, Any]
    dropped: tuple[str, ...]

    def as_json(self) -> dict[str, Any]:
        return {
            "cursor": self.cursor,
            "callback": self.callback.value,
            "event": self.event,
            "dropped": list(self.dropped),
        }

    @classmethod
    def from_json(cls, raw: object) -> Receipt:
        if not isinstance(raw, dict) or set(raw) != {"cursor", "callback", "event", "dropped"}:
            raise ReceiptError("receipt_shape")
        cursor = raw["cursor"]
        if type(cursor) is not int or cursor < 0:
            raise ReceiptError("receipt_cursor")
        try:
            callback = Callback(raw["callback"])
        except ValueError as error:
            raise ReceiptError("receipt_callback_unknown") from error
        if not isinstance(raw["event"], dict) or not isinstance(raw["dropped"], list):
            raise ReceiptError("receipt_shape")
        return cls(cursor, callback, raw["event"], tuple(raw["dropped"]))


def _json_value(value: Any, path: str) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ReceiptError(f"receipt_non_finite:{path}")
        return value
    if isinstance(value, dict):
        # Upstream keys val ids by the caller's own ids; JSON needs strings.
        return {str(key): _json_value(item, f"{path}.{key}") for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item, f"{path}[]") for item in value]
    raise ReceiptError(f"receipt_unsupported:{path}:{type(value).__name__}")


def receipt_from_event(cursor: int, callback: Callback, event: dict[str, Any]) -> Receipt:
    pinned: dict[str, Any] = {}
    dropped = []
    for key, value in event.items():
        if key in DROPPED_FIELDS:
            dropped.append(key)
        elif key == "exception":
            pinned[key] = {"type": type(value).__name__, "message": str(value)}
        else:
            pinned[key] = _json_value(value, key)
    receipt = Receipt(cursor, callback, pinned, tuple(sorted(dropped)))
    json.dumps(receipt.as_json(), allow_nan=False)
    return receipt


class ReceiptRecorder:
    """An upstream ``GEPACallback`` that pins every event it receives, in order.

    ``sink`` sees each receipt as it is made, so a live consumer (the Glyph
    adapter) and the recorder observe the same cursor sequence.
    """

    def __init__(self, sink=None) -> None:
        self.receipts: list[Receipt] = []
        # Upstream ``notify_callbacks`` logs and swallows callback exceptions,
        # so failures are retained here and the caller must check them.
        self.failures: list[str] = []
        self._sink = sink

    def _record(self, callback: Callback, event: dict[str, Any]) -> None:
        try:
            receipt = receipt_from_event(len(self.receipts), callback, event)
            self.receipts.append(receipt)
            if self._sink is not None:
                self._sink(receipt)
        except Exception as error:
            self.failures.append(f"{callback.value}:{type(error).__name__}:{error}")
            raise

    def __getattr__(self, name: str):
        try:
            callback = Callback(name)
        except ValueError:
            raise AttributeError(name) from None
        return lambda event: self._record(callback, event)
