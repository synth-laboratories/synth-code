"""Footer count of configured and open side agents in one owner journal."""

from __future__ import annotations

from .advice_words import advice_text, stale_mark
from .agent_labels import AGENT_NAMES
from .renderer_events import EventKind, RenderEvent

_ADVISOR = "side"
# The profile agent the configured advisor row reads its playbook as (`agent.playbook/advisor`):
# with the configured advisor on, that agent's turns are the advisor row's, not a second row.
ADVISOR_AGENT = "advisor"
MANAGER_AGENT = "manager"
_SIDE_ROLE = "side"
# Shipped default side agents seeded by the runtime when `subagents` is `"on"` and `agents` is omitted.
_DEFAULT_SIDE_AGENTS = (MANAGER_AGENT, ADVISOR_AGENT, "visualizer")


def message_name(row: str) -> str:
    """The name a person types to message the agent of this row. The runtime reads it back (`session.message`)."""
    return ADVISOR_AGENT if row == _ADVISOR else row


def profile_side_agents(config) -> dict[str, str]:
    """Each enabled side agent of a profile config, by the row key it shows under:
    `{agent name: row key}`. The configured advisor is the `side` row and absorbs the
    profile agent named `ADVISOR_AGENT`; every other enabled side agent is its own row."""
    agents = config.get("agents")
    if agents is None and config.get("subagents") == "on":
        names = _DEFAULT_SIDE_AGENTS
    else:
        names = [
            agent["name"]
            for agent in (agents or ())
            if agent.get("role") == _SIDE_ROLE and agent.get("enabled")
        ]
    rows = {}
    for name in names:
        rows[name] = _ADVISOR if name == ADVISOR_AGENT and config.get(_ADVISOR) else name
    return rows


def handoff_lines(data):
    """Return only the delivered summary, as seen by the two endpoints."""
    if not isinstance(data, dict):
        return ()
    sender, recipient, text = data.get("from"), data.get("to"), data.get("summary")
    if not all(isinstance(value, str) and value.strip() for value in (sender, recipient, text)):
        return ()
    if sender == recipient:
        return ()
    stale, text = stale_mark(data), advice_text(data)
    return ((sender, f"To {AGENT_NAMES.get(recipient, recipient)}{stale} · {text}"),
            (recipient, f"From {AGENT_NAMES.get(sender, sender)}{stale} · {text}"))


def _event_kind(event) -> EventKind:
    return event.kind if isinstance(event, RenderEvent) else EventKind(event.get("kind", "?"))


class SideSummary:
    """Incremental count of configured and open side agents in one owner journal."""

    def __init__(self) -> None:
        self.configured_advisor = False
        self.profile_agents: set[str] = set()
        self.open_agents: set[str] = set()
        self.run_ended = False

    def observe(self, event) -> None:
        if self.run_ended:
            return
        kind = _event_kind(event)
        if kind is EventKind.RUN_FINISHED:
            self.run_ended = True
            return
        data = event["payload"]
        if kind is EventKind.CONFIG_CHANGED and data["field"] == "profile":
            config = data["to"]["config"]
            self.configured_advisor = bool(config.get(_ADVISOR))
            self.profile_agents = set(profile_side_agents(config).values()) - {_ADVISOR}
        elif kind is EventKind.NODE_OPENED and data["class"] == "side":
            self.open_agents.add(data["node"])
        elif kind is EventKind.NODE_CLOSED:
            self.open_agents.discard(data["node"])

    @property
    def text(self) -> str:
        if self.run_ended:
            return "0 side agents"
        count = len(self.open_agents | self.profile_agents) + self.configured_advisor
        return f"{count} side agent" if count == 1 else f"{count} side agents"
