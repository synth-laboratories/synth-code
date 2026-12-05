"""Agent panels for the terminal: the subagents pack's panels, or a single-agent panel.

The subagents pack supplies the side-agent and subagent panels through the
``synth_code.agent_panel`` entry-point group. The public edition is single-agent and
ships without that pack, so the panel is resolved lazily: when the pack is absent, or
the runtime announces the public edition, the terminal gets ``SingleAgentPanels``.
The pack's presence is read with ``find_spec`` so a real failure inside a shipped pack
(or stale entry-point metadata) still raises instead of silently degrading.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import cache
from importlib.util import find_spec
from typing import Any, Protocol

from .edition import Edition, side_agents_available

__all__ = [
    "SUBAGENTS_PACK",
    "AgentPanelView",
    "SingleAgentPanels",
    "agent_panels",
    "subagent_snapshot",
]

SUBAGENTS_PACK = "synth_code_plugins.subagents"
_ENTRY_GROUP = "synth_code.agent_panel"


class AgentPanelView(Protocol):
    """The panel surface the terminal, journal, layout and viewport use."""

    seen: dict[str, int]
    agents: dict[str, Any]
    group: str | None
    selected: str | None
    focused: bool
    detail: bool
    offset: int

    def observe(self, event: dict) -> None: ...
    def observe_live(self, frame: dict) -> None: ...
    def open(self, group: str | None, *, finding: bool = False) -> None: ...
    def move(self, step: int) -> None: ...
    def enter(self) -> None: ...
    def back(self) -> None: ...
    def unread(self, key: str) -> bool: ...
    def rows(self, events, width: int, capacity: int, advisor_model: str = "") -> list: ...
    def title(self) -> str: ...
    def subagent_summary(self) -> str: ...


class SingleAgentPanels:
    """The panel of a single-agent session: no side agents, no subagents, never opens.

    Opening a group leaves the panel closed, so F2/F3, ``/sidebar`` and panel requests
    from a runtime that predates the edition field are inert rather than failing.
    Unread findings already recorded in the saved view are kept as they were.
    """

    def __init__(self, seen: dict[str, int]) -> None:
        self.seen = seen
        self.agents: dict[str, Any] = {}
        self.group: str | None = None
        self.selected: str | None = None
        self.focused = False
        self.detail = False
        self.offset = 0

    def observe(self, event: dict) -> None:
        return None

    def observe_live(self, frame: dict) -> None:
        return None

    def open(self, group: str | None, *, finding: bool = False) -> None:
        self.group, self.selected, self.focused, self.detail, self.offset = (
            None, None, False, False, 0,
        )

    def move(self, step: int) -> None:
        return None

    def enter(self) -> None:
        return None

    def back(self) -> None:
        self.open(None)

    def unread(self, key: str) -> bool:
        return False

    def rows(self, events, width: int, capacity: int, advisor_model: str = "") -> list:
        return [("muted", "This edition runs a single agent")]

    def title(self) -> str:
        return "Agent"

    def subagent_summary(self) -> str:
        return ""


def subagents_shipped() -> bool:
    return find_spec(SUBAGENTS_PACK) is not None


@cache
def _pack_entries() -> dict[str, Callable[..., Any]]:
    from synth_code_plugins._sdk.discovery import bundled_entries

    return {entry.name: entry.load() for entry in bundled_entries(_ENTRY_GROUP)}


def agent_panels(seen: dict[str, int], edition: Edition) -> AgentPanelView:
    """Build the terminal's agent panel for this edition and build."""
    if side_agents_available(edition) and subagents_shipped():
        return _pack_entries()["panel"](seen)
    return SingleAgentPanels(seen)


def subagent_snapshot(active_nodes: dict) -> dict:
    """Bounded subagent status for turn context; empty when the pack is not shipped."""
    if not subagents_shipped():
        return {}
    return _pack_entries()["status"](active_nodes)
