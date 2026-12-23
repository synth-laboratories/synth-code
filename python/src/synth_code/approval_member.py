"""Which swarm member or side agent an approval card waits for, read from the owner view."""

from __future__ import annotations

from collections.abc import Mapping

from .agent_labels import AGENT_NAMES

__all__ = ["asking_members"]


def asking_members(view: Mapping[str, object]) -> dict[str, str]:
    """Turn id to the shown name of the agent that runs it. Core's own turns are not listed."""
    rows = view.get("side_activity")
    if not isinstance(rows, list):
        return {}
    named = {}
    for row in rows:
        turn, role = (row.get("turn"), row.get("role")) if isinstance(row, Mapping) else (None, None)
        if isinstance(turn, str) and turn and isinstance(role, str) and role:
            named[turn] = AGENT_NAMES.get(role, role)
    return named
