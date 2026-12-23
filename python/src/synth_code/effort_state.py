"""The reasoning effort a role uses now, and a chosen one that has not reached it (SUB-631).

The runtime decides both (`src/effort_policy.rs`) and reports them on each `model_targets` row
and `set_model` receipt. The Mac app and the terminal only decode and show them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from .model_catalog_schema import ReasoningEffort

__all__ = ["EffortState", "EffortTiming", "PendingEffort", "effort_label"]


class EffortTiming(StrEnum):
    NEXT_TURN = "next_turn"
    AFTER_COMPACTION = "after_compaction"


_WHEN = {EffortTiming.NEXT_TURN: "next turn", EffortTiming.AFTER_COMPACTION: "after compaction"}


def effort_label(effort: ReasoningEffort) -> str:
    return "XHigh" if effort is ReasoningEffort.XHIGH else effort.value.capitalize()


@dataclass(frozen=True, slots=True)
class PendingEffort:
    effort: ReasoningEffort
    applies: EffortTiming


@dataclass(frozen=True, slots=True)
class EffortState:
    in_use: ReasoningEffort
    pending: PendingEffort | None = None

    @classmethod
    def of(cls, row: Mapping[str, object]) -> EffortState | None:
        """Decode a target or receipt. None: the route offers no effort control."""
        if row.get("effort") is None:
            return None
        pending = row.get("pending_effort")
        if pending is None:
            return cls(ReasoningEffort(row["effort"]))
        return cls(
            ReasoningEffort(row["effort"]),
            PendingEffort(ReasoningEffort(pending["effort"]), EffortTiming(pending["applies"])),
        )

    def during(self, running: ReasoningEffort) -> EffortState:
        """The state while a turn that started at `running` still works."""
        if self.pending is not None or self.in_use is running:
            return self
        return EffortState(running, PendingEffort(self.in_use, EffortTiming.NEXT_TURN))

    @property
    def label(self) -> str:
        """`Low`, or `Low · High after compaction` while a change waits."""
        if self.pending is None:
            return effort_label(self.in_use)
        return f"{effort_label(self.in_use)} · {effort_label(self.pending.effort)} {_WHEN[self.pending.applies]}"
