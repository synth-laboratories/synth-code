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
from typing import TYPE_CHECKING, Any, Protocol

from .agent_incidents import AgentIncident
from .agent_totals import EventPages
from .edition import Edition, Feature, feature_available, side_agents_shipped
from .render_types import Attention

if TYPE_CHECKING:
    from .automation_view import AutomationsView
    from .terminal_automations import (
        AutomationControlOutcome,
        AutomationsPane,
        SendControl,
        ThreeGroupDrawerState,
    )

__all__ = [
    "SUBAGENTS_PACK",
    "AgentPanelView",
    "LazyAgentPanels",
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
    def side_health(self) -> tuple[int, int, int]: ...
    def side_summary(self) -> str: ...
    def subagent_summary(self) -> str: ...
    def subagents_attention(self) -> Attention: ...
    def link_lost(self, at: str | None) -> None: ...
    def link_restored(self) -> None: ...
    def delegation_status(self) -> tuple[str, str] | None: ...
    def automation_summary(self) -> str: ...
    def set_automations(self, view: AutomationsView) -> None: ...
    def open_automation(self, automation_id: str | None) -> None: ...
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
        self._automations: AutomationsPane | None = None
        self._drawer_state: ThreeGroupDrawerState | None = None

    @property
    def automations(self) -> AutomationsPane:
        if self._automations is None:
            from .terminal_automations import AutomationsPane

            self._automations = AutomationsPane()
        return self._automations

    @automations.setter
    def automations(self, value: AutomationsPane) -> None:
        self._automations = value

    @property
    def drawer_state(self) -> ThreeGroupDrawerState:
        if self._drawer_state is None:
            from .terminal_automations import ThreeGroupDrawerState

            self._drawer_state = ThreeGroupDrawerState()
        return self._drawer_state

    @drawer_state.setter
    def drawer_state(self, value: ThreeGroupDrawerState) -> None:
        self._drawer_state = value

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
            from .terminal_automations import DrawerGroup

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
        if self._drawer_state is not None:
            self._drawer_state.expand(None)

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

    def side_health(self) -> tuple[int, int, int]:
        return 0, 0, 0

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
        if self._automations is None:
            return ""
        return self._automations.summary()

    def open_automation(self, automation_id: str | None) -> None:
        if self.automations.choose(automation_id):
            self.enter()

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
        from .terminal_automations import AutomationControlOutcome

        if self.group != "automations":
            return AutomationControlOutcome(handled=False)
        outcome = self.automations.handle_key(key, on_control=on_control)
        self._follow_automations()
        if outcome.close_drawer:
            self.open(None)
        return outcome


_PANEL_EVENT_KINDS = frozenset({
    "node.opened",
    "node.status",
    "node.closed",
    "agent.message",
    "delegation.refused",
    "panel.updated",
    "panel.stale",
    "panel.fresh",
    "provider.paused",
    "provider.resumed",
    "agent.playbook",
})


def _profile_enables_agents(profile: Any) -> bool:
    if not isinstance(profile, dict):
        return False
    if profile.get("side") or profile.get("advisor"):
        return True
    agents = profile.get("agents")
    if isinstance(agents, list):
        return any(isinstance(item, dict) and item.get("enabled") for item in agents)
    return False


def _event_needs_panel(event: Any) -> bool:
    if not isinstance(event, dict):
        return False
    kind = event.get("kind")
    if kind in _PANEL_EVENT_KINDS:
        return True
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return False
    if kind == "turn.reserved":
        role = payload.get("role")
        return isinstance(role, str) and role != "core"
    if kind == "core.profile.active":
        return _profile_enables_agents(payload.get("config"))
    if kind == "config.changed" and payload.get("field") == "profile":
        to = payload.get("to")
        return isinstance(to, dict) and _profile_enables_agents(to.get("config"))
    return False


class LazyAgentPanels:
    """Defer loading the subagents pack until side-agent state arrives or a panel is opened."""

    def __init__(
        self,
        seen: dict[str, int],
        factory: Callable[[dict[str, int]], AgentPanelView],
    ) -> None:
        self._seen = seen
        self._factory = factory
        self._inner: AgentPanelView | None = None
        self._pending: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self._drafting = False
        self._asking_turn: str | None = None
        self._offset = 0
        self._focused = False

    @property
    def hydrated(self) -> bool:
        return self._inner is not None

    def hydrate(self) -> AgentPanelView:
        if self._inner is None:
            inner = self._factory(self._seen)
            self._inner = inner
            pending, self._pending = self._pending, []
            for method, args, kwargs in pending:
                getattr(inner, method)(*args, **kwargs)
            inner.drafting = self._drafting
            inner.asking_turn = self._asking_turn
            inner.offset = self._offset
            if self._focused:
                inner.focused = True
        return self._inner

    @property
    def seen(self) -> dict[str, int]:
        return self._seen if self._inner is None else self._inner.seen

    @seen.setter
    def seen(self, value: dict[str, int]) -> None:
        self._seen = value
        if self._inner is not None:
            self._inner.seen = value

    @property
    def agents(self) -> dict[str, Any]:
        return {} if self._inner is None else self._inner.agents

    @property
    def group(self) -> str | None:
        return None if self._inner is None else self._inner.group

    @property
    def selected(self) -> str | None:
        return None if self._inner is None else self._inner.selected

    @selected.setter
    def selected(self, value: str | None) -> None:
        self.hydrate().selected = value

    @property
    def focused(self) -> bool:
        return self._focused if self._inner is None else self._inner.focused

    @focused.setter
    def focused(self, value: bool) -> None:
        if self._inner is not None:
            self._inner.focused = value
        elif value:
            self.hydrate().focused = True
        else:
            self._focused = False

    @property
    def detail(self) -> bool:
        return False if self._inner is None else self._inner.detail

    @property
    def offset(self) -> int:
        return self._offset if self._inner is None else self._inner.offset

    @offset.setter
    def offset(self, value: int) -> None:
        if self._inner is not None:
            self._inner.offset = value
        else:
            self._offset = value

    @property
    def asking_turn(self) -> str | None:
        return self._asking_turn if self._inner is None else self._inner.asking_turn

    @asking_turn.setter
    def asking_turn(self, value: str | None) -> None:
        if self._inner is not None:
            self._inner.asking_turn = value
        else:
            self._asking_turn = value

    @property
    def drafting(self) -> bool:
        return self._drafting if self._inner is None else self._inner.drafting

    @drafting.setter
    def drafting(self, value: bool) -> None:
        if self._inner is not None:
            self._inner.drafting = value
        else:
            self._drafting = value

    @property
    def automations(self) -> AutomationsPane:
        return self.hydrate().automations

    def restore_snapshot(
        self, profile: dict, activity: list[dict], *, nodes: tuple[dict, ...] = (),
        pauses: tuple[dict, ...] | None = None,
    ) -> None:
        if self._inner is not None:
            self._inner.restore_snapshot(profile, activity, nodes=nodes, pauses=pauses)
        elif activity or nodes or pauses or _profile_enables_agents(profile):
            self.hydrate().restore_snapshot(profile, activity, nodes=nodes, pauses=pauses)
        else:
            self._pending.append(("restore_snapshot", (profile, activity), {"nodes": nodes, "pauses": pauses}))

    def restore_handoffs(self, events: list[dict]) -> None:
        if self._inner is not None:
            self._inner.restore_handoffs(events)
        elif events:
            self.hydrate().restore_handoffs(events)
        else:
            self._pending.append(("restore_handoffs", (events,), {}))

    def restore_automation(self, snapshot: dict, events: list[dict], arrived: Iterable[dict] = ()) -> None:
        if self._inner is not None:
            self._inner.restore_automation(snapshot, events, arrived)
        elif snapshot:
            self.hydrate().restore_automation(snapshot, events, arrived)
        else:
            self._pending.append(("restore_automation", (snapshot, events, arrived), {}))

    def refresh_totals(self, client: EventPages, submit: Callable[..., Future]) -> bool:
        return False if self._inner is None else self._inner.refresh_totals(client, submit)

    def roster_rows(self, width: int) -> tuple:
        return () if self._inner is None else self._inner.roster_rows(width)

    def observe(self, event: dict) -> None:
        if self._inner is not None:
            self._inner.observe(event)
        elif _event_needs_panel(event):
            self.hydrate().observe(event)
        else:
            self._pending.append(("observe", (event,), {}))

    def observe_live(self, frame: dict) -> None:
        if self._inner is not None:
            self._inner.observe_live(frame)
        else:
            self._pending.append(("observe_live", (frame,), {}))

    def open(self, group: str | None, *, finding: bool = False) -> None:
        if self._inner is None and group is None:
            return
        self.hydrate().open(group, finding=finding)

    def move(self, step: int) -> None:
        self.hydrate().move(step)

    def enter(self) -> None:
        self.hydrate().enter()

    def back(self) -> None:
        if self._inner is not None:
            self._inner.back()

    def playbook_agent(self) -> str | None:
        return None if self._inner is None else self._inner.playbook_agent()

    def load_playbook(self, history: Any) -> None:
        self.hydrate().load_playbook(history)

    def pick_revision(self, step: int, *, older: bool) -> None:
        self.hydrate().pick_revision(step, older=older)

    def unread(self, key: str) -> bool:
        return False if self._inner is None else self._inner.unread(key)

    def running(self) -> bool:
        return False if self._inner is None else self._inner.running()

    def stoppable(self) -> tuple[str, str] | None:
        return None if self._inner is None else self._inner.stoppable()

    def messageable(self) -> str | None:
        return None if self._inner is None else self._inner.messageable()

    def recovery(self) -> AgentIncident | None:
        return None if self._inner is None else self._inner.recovery()

    def rows(self, events, width: int, capacity: int, advisor_model: str = "", *, side_models: dict[str, str] | None = None) -> list:
        return self.hydrate().rows(events, width, capacity, advisor_model, side_models=side_models)

    def title(self, *, width: int | None = None) -> str:
        return "Agent" if self._inner is None else self._inner.title(width=width)

    def side_health(self) -> tuple[int, int, int]:
        return (0, 0, 0) if self._inner is None else self._inner.side_health()

    def side_summary(self) -> str:
        return "" if self._inner is None else self._inner.side_summary()

    def subagent_summary(self) -> str:
        return "" if self._inner is None else self._inner.subagent_summary()

    def subagents_attention(self) -> Attention:
        return Attention.QUIET if self._inner is None else self._inner.subagents_attention()

    def link_lost(self, at: str | None) -> None:
        if self._inner is not None:
            self._inner.link_lost(at)
        else:
            self._pending.append(("link_lost", (at,), {}))

    def link_restored(self) -> None:
        if self._inner is not None:
            self._inner.link_restored()
        else:
            self._pending.append(("link_restored", (), {}))

    def delegation_status(self) -> tuple[str, str] | None:
        return None if self._inner is None else self._inner.delegation_status()

    def automation_summary(self) -> str:
        return "" if self._inner is None else self._inner.automation_summary()

    def set_automations(self, view: AutomationsView) -> None:
        self.hydrate().set_automations(view)

    def open_automation(self, automation_id: str | None) -> None:
        self.hydrate().open_automation(automation_id)

    def toggle_playbook(self) -> bool:
        return self.hydrate().toggle_playbook()

    def handle_automation_key(self, key: int | str, *, on_control: SendControl) -> AutomationControlOutcome:
        return self.hydrate().handle_automation_key(key, on_control=on_control)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.hydrate(), name)


def subagents_shipped() -> bool:
    return feature_available(Feature.MULTI_AGENT)


@cache
def _pack_entries() -> dict[str, Callable[..., Any]]:
    from synth_code_plugins._sdk.discovery import bundled_entries

    return {entry.name: entry.load() for entry in bundled_entries(_ENTRY_GROUP)}


def agent_panels(seen: dict[str, int], edition: Edition, *, lazy: bool = False) -> AgentPanelView:
    """Build the terminal's agent panel for this edition and build."""
    # The pack's panel where this build can show side agents; whether a run shows it is the
    # run's pack switch (edition.side_agents_available at each open, key and footer).
    if side_agents_shipped(edition) and subagents_shipped():
        if lazy:
            return LazyAgentPanels(seen, lambda current: _pack_entries()["panel"](current))
        return _pack_entries()["panel"](seen)
    return SingleAgentPanels(seen)


def subagent_snapshot(active_nodes: dict) -> dict:
    """Bounded subagent status for turn context; empty when the pack is not shipped."""
    if not subagents_shipped():
        return {}
    return _pack_entries()["status"](active_nodes)
