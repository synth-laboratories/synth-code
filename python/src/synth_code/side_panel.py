"""Read-only side agent and Temper projection of the owner journal."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass

from .conversation import _wrapped
from .history_wire import input_text, steering_receipt, steering_request
from .render_types import DisplayRole, NodePhase, Row
from .renderer_events import EventKind, RenderEvent, render_node
from .slash import binding_detail, public_role

_ADVISOR = "side"


def _name(role):
    return public_role(role.casefold()) if role.casefold() in {"core", "side", "owner"} else role


def _event_ref(sequence):
    return f"#{sequence}" if isinstance(sequence, int) else "Unknown event"


def _summary(value):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:220]


def _machine_routes(definition):
    for transition in definition.get("transitions", ()):
        action = transition.get("action", {})
        if target := action.get("role") or action.get("recipient"):
            yield target


def _event_kind(event) -> EventKind:
    return event.kind if isinstance(event, RenderEvent) else EventKind(event.get("kind", "?"))


class SideSummary:
    """Incremental count of configured and open side agents in one owner journal."""

    def __init__(self) -> None:
        self.configured_advisor = False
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
            self.configured_advisor = bool(data["to"]["config"].get(_ADVISOR))
        elif kind is EventKind.NODE_OPENED and data["class"] == "side":
            self.open_agents.add(data["node"])
        elif kind is EventKind.NODE_CLOSED:
            self.open_agents.discard(data["node"])

    @property
    def text(self) -> str:
        if self.run_ended:
            return "0 side agents"
        count = len(self.open_agents) + self.configured_advisor
        return f"{count} side agent" if count == 1 else f"{count} side agents"


def side_summary(events):
    """Count configured and open side agents in one ordered owner journal."""
    summary = SideSummary()
    for event in events:
        summary.observe(event)
    return summary.text


@dataclass(slots=True)
class _SideHistory:
    history: dict
    by_role: dict
    last_turn: dict
    nodes: dict
    machine_states: dict
    machine_counts: dict
    machine_routes: dict
    consumed: dict
    delivered: dict
    steering: dict
    models: dict
    profile: dict | None
    closed: bool


def _fold(events):
    history = {event["seq"]: event for event in events}
    by_role = defaultdict(lambda: deque(maxlen=6))
    turns = {}
    turn_sources = {}
    last_turn = {}
    nodes = {}
    machine_states = defaultdict(lambda: deque(maxlen=3))
    machine_counts = defaultdict(int)
    machine_routes = defaultdict(set)
    consumed = {}
    delivered = {}
    steering = {}
    models = {}
    profile = None
    revision = None
    closed = False

    for seq, event in history.items():
        kind = _event_kind(event)
        data = event["payload"]
        cause = event.get("cause")
        identity = data.get("id")
        if kind == EventKind.CONFIG_CHANGED and data["field"] == "profile":
            profile = data["to"]["config"]
            revision = data["to"]["revision"]
            machine_states.clear()
            machine_counts.clear()
            machine_routes.clear()
        elif kind == EventKind.RUN_FINISHED:
            closed = True
        elif kind == EventKind.CONFIG_CHANGED and data["field"] == "model":
            scope = data["scope"]
            models[scope["role"], scope["provider"]] = data["to"]
        elif (node := render_node(event)) is not None:
            if kind is EventKind.NODE_OPENED:
                nodes[node.name] = (data, node.phase)
            elif node.name in nodes:
                definition, _ = nodes[node.name]
                nodes[node.name] = (definition, node.phase)
        elif kind == EventKind.CORE_MACHINE_TRANSITION and data.get("profile") == revision:
            name = data["machine"]
            source = data.get("source") or cause
            machine_counts[name] += 1
            machine_states[name].append((seq, data["from"], data["to"], source))
        elif kind in {EventKind.CORE_AGENT_WOKEN, EventKind.CORE_MACHINE_WOKEN}:
            role = data["role"]
            if kind == EventKind.CORE_MACHINE_WOKEN and data.get("profile") == revision:
                transition = history.get(cause, {})
                if _event_kind(transition) == EventKind.CORE_MACHINE_TRANSITION:
                    machine_routes[role].add(transition["payload"]["machine"])
            by_role[role].append((seq, "detail", "Wake recorded", data.get("goal")))
        elif kind == EventKind.TURN_RESERVED:
            role = data["role"]
            turn = event["turn"]
            turns[turn] = role
            last_turn[role] = (seq, "Turn reserved", data.get("provider"))
            source = history.get(cause, {})
            turn_sources[turn] = _event_kind(source)
            if turn_sources[turn] == EventKind.INPUT_RECEIVED:
                by_role[role].append(
                    (seq, "detail", f"You → {_name(role)}", input_text(source["payload"]["parts"]))
                )
            for message in data.get("inbox") or ():
                consumed[message.get("event")] = seq
        elif kind == EventKind.MESSAGE_COMPLETED:
            turn = event["turn"]
            role = data["role"]
            if turn_sources.get(turn) not in {EventKind.CORE_AGENT_WOKEN, EventKind.CORE_MACHINE_WOKEN}:
                label = (
                    f"{_name(role)} → You"
                    if turn_sources.get(turn) == EventKind.INPUT_RECEIVED
                    else "Turn reply"
                )
                text = data.get("text")
                if text is None:
                    text = f"Reply stored as text attachment · {data['text_ref']['bytes']} bytes"
                by_role[role].append((seq, "detail", label, text))
        elif kind in {EventKind.TURN_CANCEL_REQUESTED, EventKind.TURN_FINISHED}:
            role = turns.get(event["turn"])
            if role:
                if kind == EventKind.TURN_CANCEL_REQUESTED:
                    last_turn[role] = (seq, "Cancellation requested", None)
                else:
                    outcome = data["outcome"]
                    last_turn[role] = (seq, f"Turn {outcome['kind']}", outcome.get("reason"))
        elif kind in {EventKind.CORE_WAKE_BLOCKED, EventKind.CORE_MACHINE_BLOCKED}:
            role = history.get(cause, {}).get("payload", {}).get("role")
            if role:
                last_turn[role] = (seq, "Wake blocked", data.get("reason"))
        elif kind in {EventKind.AGENT_MESSAGE, EventKind.CORE_MESSAGE_SENT, EventKind.CORE_MACHINE_RETURNED}:
            sender, recipient = data.get("from"), data.get("to")
            if sender and recipient and (summary := data.get("summary")):
                direction = f"{_name(sender)} → {_name(recipient)}"
                receipt = (seq, "detail", direction, summary)
                by_role[sender].append(receipt)
                if recipient != sender:
                    by_role[recipient].append(receipt)
        elif steering_request(event):
            bound = event.get("turn") or identity
            role = turns.get(bound)
            if role:
                source = history.get(data.get("source"), {}).get("payload", {})
                sender = data.get("from") or source.get("from", "owner")
                direction = f"{_name(sender)} → {_name(role)} · steering"
                text = input_text(data["parts"]) if kind == EventKind.INPUT_RECEIVED else data.get("summary")
                by_role[role].append((seq, "detail", direction, text))
        elif steering_receipt(event):
            bound = event.get("turn") or identity
            role = turns.get(bound)
            if role:
                steering[(bound, data.get("operation"))] = data.get("outcome")
                by_role[role].append((seq, "detail", "Steering receipt", data.get("outcome")))
        elif kind == EventKind.SIDE_RECOMMENDATION:
            by_role[_ADVISOR].append((seq, "detail", "Recommendation", data.get("summary")))
        elif kind == EventKind.NOTIFICATION_REQUESTED:
            # The request is durable independently of its delivery surface.
            by_role[_ADVISOR].append(
                (seq, "detail", "Side agent → You · notice", data.get("summary"))
            )
        elif kind == EventKind.NOTIFICATION_DELIVERED:
            delivered[data["notice_id"]] = seq
        elif (
            kind in {EventKind.CORE_INTENT_ADMITTED, EventKind.CORE_INTENT_REJECTED}
            and data.get("target") == _ADVISOR
            and data.get("capability") == "core.wake"
        ):
            status = "Wake admitted" if kind == EventKind.CORE_INTENT_ADMITTED else "Wake rejected"
            by_role[_ADVISOR].append((seq, "detail", status, data.get("code")))

    return _SideHistory(
        history, by_role, last_turn, nodes, machine_states, machine_counts, machine_routes,
        consumed, delivered, steering, models, profile, closed,
    )


def _machine_rows(state, role, only, add):
    machines = [
        definition
        for definition in ((state.profile or {}).get("machines") or ())
        if role in _machine_routes(definition) or definition["name"] in state.machine_routes[role]
    ]
    if not machines and only is None:
        add("muted", "No role-linked Temper machine recorded")
    for definition in machines:
        name = definition["name"]
        if transitions := state.machine_states.get(name):
            current = transitions[-1][2]
            add("status", f"Temper · {name} · {current}")
            for sequence, previous, next_state, source in transitions:
                source_kind = state.history.get(source, {}).get("kind")
                trigger = f" · {source_kind} #{source}" if source_kind else ""
                add("detail", f"{previous} → {next_state} · #{sequence}{trigger}")
        else:
            current = definition["initial"]
            add("muted", f"Temper · {name} · initial {current}")
        limit = definition.get("limit")
        if isinstance(limit, int) and state.machine_counts[name] >= limit:
            add("muted", "Configured transition limit reached")
        else:
            next_triggers = dict.fromkeys(
                rule["on"]
                for rule in definition.get("transitions", ())
                if rule.get("from") == current and rule.get("on")
            )
            if next_triggers:
                add("muted", f"Configured next · {', '.join(next_triggers)}")
        if requirements := definition.get("requires"):
            add("muted", f"Requires · {', '.join(requirements)}")


def side_rows(events, width, *, only=None) -> list[Row]:
    """Project one ordered owner run history without observing or dispatching work."""
    return [
        Row(style, line)
        for style, text in _compose_side(_fold(events), only)
        for line in _wrapped(text, max(1, width))
    ]


def _compose_side(state: _SideHistory, only: str | None) -> list[Row]:
    blocks: list[Row] = []

    def add(style, text):
        blocks.append(Row(DisplayRole(style), text))

    roles = {
        _ADVISOR: None,
        **{role: node for role, node in state.nodes.items() if node[0]["class"] == "side"},
    }
    for role, node in roles.items():
        if only and only != role:
            continue
        if blocks:
            add("blank", "")
        add("side", "Side agent" if node is None else f"Side agent · {role}")
        if state.profile and (choice := state.models.get((role, state.profile.get("side")))) and choice.get("model"):
            add(
                "detail",
                binding_detail(state.profile["side"], choice["model"], choice.get("effort")),
            )
        if node is None:
            if state.profile is None:
                add("muted", "No advisor profile recorded")
            else:
                provider = state.profile.get("side") or "Unknown provider"
                wake = state.profile.get("wake") or "Unknown wake rule"
                add("status", f"Configured · {provider} · wake {wake}")
                add(
                    "muted",
                    f"Automatic advisor {'enabled' if state.profile.get('advisor') else 'disabled'}",
                )
                if state.profile.get("hillclimb_wake") is True and "hillclimb" in (
                    state.profile.get("plugins") or ()
                ):
                    add("muted", "Wake grant · Hillclimb → Side agent")
        else:
            definition, lifecycle = node
            add("status", f"{lifecycle.label} · parent {_name(definition['parent'])}")
            if goal := _summary(definition.get("goal")):
                add("detail", goal)
            if grants := definition.get("grants"):
                label = "Recorded grant" if lifecycle is NodePhase.OPEN else "Historical grant"
                add("muted", f"{label} · {', '.join(grants)}")
        if state.closed:
            add("muted", "Run closed")

        _machine_rows(state, role, only, add)
        if role in state.last_turn:
            sequence, status, detail = state.last_turn[role]
            suffix = f" · {detail}" if detail else ""
            add("status", f"Last observed · {status} · #{sequence}{suffix}")
        elif not state.by_role[role] and only is None:
            add("muted", "No activity recorded")

        for sequence, style, label, text in state.by_role[role]:
            event = state.history[sequence]
            suffix = ""
            if _event_kind(event) == EventKind.NOTIFICATION_REQUESTED:
                receipt = state.delivered.get(event["payload"]["notice_id"])
                suffix = f" · delivered #{receipt}" if receipt else " · requested"
            elif _event_kind(event) in {EventKind.CORE_MESSAGE_SENT, EventKind.CORE_MACHINE_RETURNED}:
                receipt = state.consumed.get(sequence)
                suffix = f" · included in #{receipt}" if receipt else " · recorded"
            elif steering_request(event):
                payload = event["payload"]
                bound = event.get("turn") or payload["id"]
                result = state.steering.get((bound, payload.get("operation")))
                suffix = f" · {result}" if result else " · requested"
            body = _summary(text)
            preview = f" · {body}" if body else ""
            add(style, f"{label}{suffix} · {_event_ref(sequence)}{preview}")

    return blocks
