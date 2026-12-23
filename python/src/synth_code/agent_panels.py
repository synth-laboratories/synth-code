"""Agent panels for the terminal: the subagents pack's panels, or a single-agent panel.

The subagents pack supplies the side-agent and subagent panels through the
``synth_code.agent_panel`` entry-point group. The public edition is single-agent and
ships without that pack. The build and the runtime must both allow side agents
before the panel looks for a provider. Beta resolves its pack lazily so failures
inside a shipped pack or stale entry-point metadata still surface.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import Future
from functools import cache
from typing import Any, Protocol

from .agent_incidents import AgentIncident
from .agent_totals import EventPages
from .automation_view import AutomationsView
from .edition import Edition, Feature, feature_available, side_agents_shipped
from .render_types import Attention
from .terminal_automations import (
    AutomationControlOutcome,
    AutomationsPane,
    DrawerGroup,
    SendControl,
    ThreeGroupDrawerState,
)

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
    # The turn whose card the person has before them.
    asking_turn: str | None
    # The message box holds text, so it takes every letter.
    drafting: bool
    automations: AutomationsPane

    def restore_snapshot(
        self, profile: dict, activity: list[dict], *, nodes: tuple[dict, ...] = (),
        pauses: tuple[dict, ...] | None = None,
    ) -> None: ...
    def restore_handoffs(self, events: list[dict]) -> None: ...
    def restore_automation(self, snapshot: dict, events: list[dict], arrived: Iterable[dict] = ()) -> None: ...
    def refresh_totals(self, client: EventPages, submit: Callable[..., Future]) -> bool: ...
    def roster_rows(self, width: int) -> tuple: ...
    def observe(self, event: dict) -> None: ...
    def observe_live(self, frame: dict) -> None: ...
    def open(self, group: str | None, *, finding: bool = False) -> None: ...
    def move(self, step: int) -> None: ...
    def enter(self) -> None: ...
    def back(self) -> None: ...
    def playbook_agent(self) -> str | None: ...
    def load_playbook(self, history: Any) -> None: ...
    def pick_revision(self, step: int, *, older: bool) -> None: ...
    def unread(self, key: str) -> bool: ...
    def running(self) -> bool: ...
    def stoppable(self) -> tuple[str, str] | None: ...
    def messageable(self) -> str | None: ...
    def recovery(self) -> AgentIncident | None: ...
    def rows(self, events, width: int, capacity: int, advisor_model: str = "", *, side_models: dict[str, str] | None = None) -> list: ...
    def title(self, *, width: int | None = None) -> str: ...
    def side_summary(self) -> str: ...
    def subagent_summary(self) -> str: ...
    def subagents_attention(self) -> Attention: ...
    def link_lost(self, at: str | None) -> None: ...
    def link_restored(self) -> None: ...
    def delegation_status(self) -> tuple[str, str] | None: ...
    def automation_summary(self) -> str: ...
    def set_automations(self, view: AutomationsView) -> None: ...
    def toggle_playbook(self) -> bool: ...
    def handle_automation_key(self, key: int | str, *, on_control: SendControl) -> AutomationControlOutcome: ...


class SingleAgentPanels:
    """The panel of a single-agent session: no side agents or subagents, with F4 automations.

    Opening side/subagents leaves the panel closed, so F2/F3, ``/sidebar`` and panel requests
    from a runtime that predates the edition field are inert rather than failing.
    Opening ``automations`` (F4) shows the workspace's live Temper automations drawer.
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
        self.asking_turn: str | None = None
        self.drafting = False
        self.automations = AutomationsPane()
        self.drawer_state = ThreeGroupDrawerState()

    def restore_snapshot(
        self, profile: dict, activity: list[dict], *, nodes: tuple[dict, ...] = (),
        pauses: tuple[dict, ...] | None = None,
    ) -> None:
        return None

    def restore_handoffs(self, events: list[dict]) -> None:
        return None

    def restore_automation(self, snapshot: dict, events: list[dict], arrived: Iterable[dict] = ()) -> None:
        return None

    def refresh_totals(self, client: EventPages, submit: Callable[..., Future]) -> bool:
        return False

    def roster_rows(self, width: int) -> tuple:
        return ()

    def observe(self, event: dict) -> None:
        return None

    def observe_live(self, frame: dict) -> None:
        return None

    def open(self, group: str | None, *, finding: bool = False) -> None:
        if group == "automations":
            self.group = "automations"
            self.focused = True
            self.detail = False
            self.offset = 0
            self.drawer_state.expand(DrawerGroup.AUTOMATIONS)
            self.automations.detail_open = False
            self.selected = self.automations.selected_id
            return
        self.group, self.selected, self.focused, self.detail, self.offset = (
            None, None, False, False, 0,
        )
        self.drawer_state.expand(None)

    def move(self, step: int) -> None:
        if self.group == "automations":
            self.automations.move(step)
            self.selected = self.automations.selected_id

    def enter(self) -> None:
        if self.group == "automations" and self.automations.enter():
            self.detail, self.offset = True, 0

    def back(self) -> None:
        if self.group == "automations":
            if self.automations.back():
                self.detail, self.offset = False, 0
            else:
                self.open(None)
            return
        self.open(None)

    def playbook_agent(self) -> str | None:
        return None

    def load_playbook(self, history: Any) -> None:
        return None

    def pick_revision(self, step: int, *, older: bool) -> None:
        return None

    def unread(self, key: str) -> bool:
        return False

    def running(self) -> bool:
        return False

    def stoppable(self) -> tuple[str, str] | None:
        return None

    def messageable(self) -> str | None:
        return None

    def recovery(self) -> AgentIncident | None:
        return None

    def rows(self, events, width: int, capacity: int, advisor_model: str = "", *, side_models: dict[str, str] | None = None) -> list:
        if self.group == "automations":
            return self.automations.rows(width, focused=self.focused)
        return [("muted", "This edition runs a single agent")]

    def title(self, *, width: int | None = None) -> str:
        if self.group == "automations":
            return self.automations.title(width=width)
        return "Agent"

    def side_summary(self) -> str:
        return ""

    def subagent_summary(self) -> str:
        return ""

    def subagents_attention(self) -> Attention:
        return Attention.QUIET

    def delegation_status(self) -> tuple[str, str] | None:
        return None

    def link_lost(self, at: str | None) -> None:
        """A single agent has no members to mark."""

    def link_restored(self) -> None:
        """A single agent has no members to mark."""

    def automation_summary(self) -> str:
        return self.automations.summary()

    def set_automations(self, view: AutomationsView) -> None:
        self.automations.set_view(view)
        if self.group == "automations":
            self._follow_automations()

    def _follow_automations(self) -> None:
        """Take the pane's selection; the scroll stays where it is while its detail stays open."""
        self.selected = self.automations.selected_id
        if self.detail is not self.automations.detail_open:
            self.detail, self.offset = self.automations.detail_open, 0

    def toggle_playbook(self) -> bool:
        return False

    def handle_automation_key(self, key: int | str, *, on_control: SendControl) -> AutomationControlOutcome:
        if self.group != "automations":
            return AutomationControlOutcome(handled=False)
        outcome = self.automations.handle_key(key, on_control=on_control)
        self._follow_automations()
        if outcome.close_drawer:
            self.open(None)
        return outcome


def subagents_shipped() -> bool:
    return feature_available(Feature.MULTI_AGENT)


@cache
def _pack_entries() -> dict[str, Callable[..., Any]]:
    from synth_code_plugins._sdk.discovery import bundled_entries

    return {entry.name: entry.load() for entry in bundled_entries(_ENTRY_GROUP)}


def agent_panels(seen: dict[str, int], edition: Edition) -> AgentPanelView:
    """Build the terminal's agent panel for this edition and build."""
    # The pack's panel where this build can show side agents; whether a run shows it is the
    # run's pack switch (edition.side_agents_available at each open, key and footer).
    if side_agents_shipped(edition) and subagents_shipped():
        return _pack_entries()["panel"](seen)
    return SingleAgentPanels(seen)


def subagent_snapshot(active_nodes: dict) -> dict:
    """Bounded subagent status for turn context; empty when the pack is not shipped."""
    if not subagents_shipped():
        return {}
    return _pack_entries()["status"](active_nodes)
