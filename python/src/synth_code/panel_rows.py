"""One row in the talk for each panel that is there. Selected, it opens the panel as `/blocks ID` does.

The row stands where Core last changed the panel. A second change in the same turn, or one by a person or a side
agent, is written into the row that is there: news of a panel never moves the talk.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum, auto

__all__ = ["PanelChange", "PanelKey", "PanelRows", "Place", "panel_change"]


@dataclass(frozen=True, slots=True)
class PanelKey:
    """The panel that a row in the talk opens."""

    panel: str


@dataclass(frozen=True, slots=True)
class PanelChange:
    """The titles of every panel after one `agent.ui.changed`, and the panel it wrote, if it wrote one."""

    titles: Mapping[PanelKey, str]
    written: PanelKey | None


class Place(Enum):
    HERE = auto()  # A new row, and the earlier one of this panel goes.
    KEPT = auto()


def panel_change(payload: Mapping[str, object]) -> PanelChange | None:
    """None for a record of before panels were kept: it says nothing about them."""
    state = payload.get("state")
    presentation = state.get("presentation") if isinstance(state, Mapping) else None
    panels = presentation.get("swift_panels") if isinstance(presentation, Mapping) else None
    if not isinstance(panels, Mapping):
        return None
    titles = {PanelKey(name): panel["title"] for name, panel in panels.items()}
    # A change that still waits for the person's answer is recorded as `observe`, so it writes nothing.
    written = PanelKey(payload["id"]) if payload.get("action") == "swift_panel" else None
    return PanelChange(titles, written if written in titles else None)


class PanelRows:
    """Which block of the talk is a panel's row, and the turn that put it there."""

    def __init__(self) -> None:
        self.blocks: dict[PanelKey, int] = {}
        self._turns: dict[PanelKey, str | None] = {}

    def place(self, key: PanelKey, turn: str | None, *, core: bool) -> Place:
        if key in self.blocks and (not core or self._turns[key] == turn):
            return Place.KEPT
        self._turns[key] = turn
        return Place.HERE
