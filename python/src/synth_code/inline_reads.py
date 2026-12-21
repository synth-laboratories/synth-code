"""Side-agent findings the owner has read in the transcript, so the footer stops calling them new.

A finding is read in a view once that view has painted the agent's own row for it
(`Manager → Core › …`) or a later Core reply, which reports what Core did with it. A view that
was not attached at the time paints those rows on attach, and only then counts them read;
opening the agent in F2 still marks it read as before.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

__all__ = ["InlineReads"]


class _Agent(Protocol):
    group: str
    finding: int


class _Panels(Protocol):
    agents: Mapping[str, _Agent]
    seen: dict[str, int]
    profile_rows: Mapping[str, str]

    def unread(self, key: str) -> bool: ...


class InlineReads:
    def __init__(self) -> None:
        # Latest painted row per sender (bounded by the number of agents), and Core's latest reply.
        self._side: dict[str, int] = {}
        self._core_through = 0

    def side(self, sender: object, sequence: int) -> None:
        if isinstance(sender, str) and sender:
            self._side[sender] = max(sequence, self._side.get(sender, 0))

    def core(self, sequence: int) -> None:
        self._core_through = max(sequence, self._core_through)

    def mark(self, panels: _Panels) -> None:
        """Mark read every side finding whose row, or a later Core reply, this view has painted."""
        painted: dict[str, int] = {}
        for sender, sequence in self._side.items():
            key = panels.profile_rows.get(sender, sender)
            painted[key] = max(sequence, painted.get(key, 0))
        for key, agent in panels.agents.items():
            if agent.group != "side" or not panels.unread(key):
                continue
            if painted.get(key, 0) >= agent.finding or self._core_through > agent.finding:
                panels.seen[key] = agent.finding
