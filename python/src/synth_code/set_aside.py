"""A stored row the runtime could not work on: the one decoder of `row.set_aside`, and its words."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from .automation_words import free_text, plain

__all__ = ["SET_ASIDE", "SetAside", "SetAsideRow"]

SET_ASIDE = "row.set_aside"


class SetAsideRow(StrEnum):
    """Which of the runtime's lists the row is in."""

    AUTOMATION = "automation"
    AUTOMATION_CHECK = "automation_check"
    AUTOMATION_COMMAND = "automation_command"
    CAMPAIGN = "campaign"
    GLYPH_SOURCE = "glyph_source"
    MONITOR = "monitor"
    MONITOR_FIRE = "monitor_fire"
    MONITOR_OCCURRENCE = "monitor_occurrence"
    SESSION_MONITORS = "session_monitors"
    WAKE = "wake"
    WAKE_REARM = "wake_rearm"
    AGENT_WAKES = "agent_wakes"
    REMOVED_AGENTS = "removed_agents"
    QUEUED_INPUT = "queued_input"
    DETACHED_PANELS = "detached_panels"
    INTERRUPTED_TURN = "interrupted_turn"
    EFFECT = "effect"
    REFUSED_CALL = "refused_call"
    REX_EFFECT = "rex_effect"
    PAUSED_REVIEWS = "paused_reviews"
    APPROVAL_GRANTS = "approval_grants"
    STALLED_WORKER = "stalled_worker"


_WHAT: Final[Mapping[SetAsideRow, str]] = MappingProxyType({
    SetAsideRow.AUTOMATION: "Automation not running",
    SetAsideRow.AUTOMATION_CHECK: "Automation check not handled",
    SetAsideRow.AUTOMATION_COMMAND: "Automation command not followed",
    SetAsideRow.CAMPAIGN: "Hillclimb run not reported",
    SetAsideRow.GLYPH_SOURCE: "Live source not followed",
    SetAsideRow.MONITOR: "Monitor not checked",
    SetAsideRow.MONITOR_FIRE: "Monitor alert not delivered",
    SetAsideRow.MONITOR_OCCURRENCE: "Monitor alert not updated",
    SetAsideRow.SESSION_MONITORS: "Monitors not checked",
    SetAsideRow.WAKE: "Agent wake not handled",
    SetAsideRow.WAKE_REARM: "Agent wake not set again",
    SetAsideRow.AGENT_WAKES: "Side agents not started",
    SetAsideRow.REMOVED_AGENTS: "Side agent changes not applied",
    SetAsideRow.QUEUED_INPUT: "Queued message not started",
    SetAsideRow.DETACHED_PANELS: "Panels not restored",
    SetAsideRow.INTERRUPTED_TURN: "Interrupted turn not settled",
    SetAsideRow.EFFECT: "Interrupted action not settled",
    SetAsideRow.REFUSED_CALL: "Refused action not settled",
    SetAsideRow.REX_EFFECT: "Interrupted Rex action not settled",
    SetAsideRow.PAUSED_REVIEWS: "Reviews not paused",
    SetAsideRow.APPROVAL_GRANTS: "Earlier approvals not cleared",
    SetAsideRow.STALLED_WORKER: "Agent progress not checked",
})
# The person named these; every other row has only the runtime's own id.
_NAMED: Final = frozenset({
    SetAsideRow.AUTOMATION, SetAsideRow.AUTOMATION_CHECK, SetAsideRow.AUTOMATION_COMMAND,
})


@dataclass(frozen=True, slots=True)
class SetAside:
    row: SetAsideRow
    label: str
    cause: str

    @classmethod
    def decode(cls, payload: Mapping) -> SetAside:
        return cls(SetAsideRow(payload["row"]), payload["label"], payload["cause"])

    @property
    def title(self) -> str:
        return _WHAT[self.row]

    @property
    def detail(self) -> str:
        """`Nightly eval · …`: the name the person gave it, then the cause."""
        cause = free_text(self.cause)
        return f"{plain(self.label)} · {cause}" if self.row in _NAMED else cause

    @property
    def words(self) -> tuple[str, str]:
        """The title and the detail of its transcript row."""
        return self.title, self.detail
