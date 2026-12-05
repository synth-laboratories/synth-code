"""Read-only side agent and Temper projection of the owner journal."""

from collections import defaultdict, deque

from .conversation import _wrapped
from .history_wire import input_text, steering_receipt, steering_request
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


class SideSummary:
    """Incremental count of configured and open side agents in one owner journal."""

    def __init__(self) -> None:
        self.configured_advisor = False
        self.open_agents: set[str] = set()
        self.run_ended = False

    def observe(self, event) -> None:
        if self.run_ended:
            return
        kind = event["kind"]
        if kind == "run.finished":
            self.run_ended = True
            return
        data = event["payload"]
        if kind == "config.changed" and data["field"] == "profile":
            self.configured_advisor = bool(data["to"]["config"].get(_ADVISOR))
        elif kind == "node.opened" and data["class"] == "side":
            self.open_agents.add(data["node"])
        elif kind == "node.closed":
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


def side_rows(events, width, *, only=None):
    """Project one ordered owner run history without observing or dispatching work."""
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
        kind = event["kind"]
        data = event["payload"]
        cause = event.get("cause")
        identity = data.get("id")
        if kind == "config.changed" and data["field"] == "profile":
            profile = data["to"]["config"]
            revision = data["to"]["revision"]
            machine_states.clear()
            machine_counts.clear()
            machine_routes.clear()
        elif kind == "run.finished":
            closed = True
        elif kind == "config.changed" and data["field"] == "model":
            scope = data["scope"]
            models[scope["role"], scope["provider"]] = data["to"]
        elif kind == "node.opened":
            nodes[data["node"]] = (data, "Open")
        elif kind in {"node.status", "node.closed"} and data["node"] in nodes:
            definition, _ = nodes[data["node"]]
            nodes[data["node"]] = (
                definition,
                data["status"].replace("_", " ").capitalize(),
            )
        elif kind == "core.machine.transition" and data.get("profile") == revision:
            name = data["machine"]
            source = data.get("source") or cause
            machine_counts[name] += 1
            machine_states[name].append((seq, data["from"], data["to"], source))
        elif kind in {"core.agent.woken", "core.machine.woken"}:
            role = data["role"]
            if kind == "core.machine.woken" and data.get("profile") == revision:
                transition = history.get(cause, {})
                if transition.get("kind") == "core.machine.transition":
                    machine_routes[role].add(transition["payload"]["machine"])
            by_role[role].append((seq, "detail", "Wake recorded", data.get("goal")))
        elif kind == "turn.reserved":
            role = data["role"]
            turn = event["turn"]
            turns[turn] = role
            last_turn[role] = (seq, "Turn reserved", data.get("provider"))
            source = history.get(cause, {})
            turn_sources[turn] = source.get("kind")
            if turn_sources[turn] == "input.received":
                by_role[role].append(
                    (seq, "detail", f"You → {_name(role)}", input_text(source["payload"]["parts"]))
                )
            for message in data.get("inbox") or ():
                consumed[message.get("event")] = seq
        elif kind == "message.completed":
            turn = event["turn"]
            role = data["role"]
            if turn_sources.get(turn) not in {"core.agent.woken", "core.machine.woken"}:
                label = (
                    f"{_name(role)} → You"
                    if turn_sources.get(turn) == "input.received"
                    else "Turn reply"
                )
                text = data.get("text")
                if text is None:
                    text = f"Reply stored as text attachment · {data['text_ref']['bytes']} bytes"
                by_role[role].append((seq, "detail", label, text))
        elif kind in {"turn.cancel_requested", "turn.finished"}:
            role = turns.get(event["turn"])
            if role:
                if kind == "turn.cancel_requested":
                    last_turn[role] = (seq, "Cancellation requested", None)
                else:
                    outcome = data["outcome"]
                    last_turn[role] = (seq, f"Turn {outcome['kind']}", outcome.get("reason"))
        elif kind in {"core.wake.blocked", "core.machine.blocked"}:
            role = history.get(cause, {}).get("payload", {}).get("role")
            if role:
                last_turn[role] = (seq, "Wake blocked", data.get("reason"))
        elif kind in {"agent.message", "core.message.sent", "core.machine.returned"}:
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
                text = input_text(data["parts"]) if kind == "input.received" else data.get("summary")
                by_role[role].append((seq, "detail", direction, text))
        elif steering_receipt(event):
            bound = event.get("turn") or identity
            role = turns.get(bound)
            if role:
                steering[(bound, data.get("operation"))] = data.get("outcome")
                by_role[role].append((seq, "detail", "Steering receipt", data.get("outcome")))
        elif kind == "side.recommendation":
            by_role[_ADVISOR].append((seq, "detail", "Recommendation", data.get("summary")))
        elif kind == "notification.requested":
            # The request is durable independently of its delivery surface.
            by_role[_ADVISOR].append(
                (seq, "detail", "Side agent → You · notice", data.get("summary"))
            )
        elif kind == "notification.delivered":
            delivered[data["notice_id"]] = seq
        elif (
            kind in {"core.intent.admitted", "core.intent.rejected"}
            and data.get("target") == _ADVISOR
            and data.get("capability") == "core.wake"
        ):
            status = "Wake admitted" if kind == "core.intent.admitted" else "Wake rejected"
            by_role[_ADVISOR].append((seq, "detail", status, data.get("code")))

    blocks = []

    def add(style, text):
        blocks.append((style, text))

    roles = {
        _ADVISOR: None,
        **{role: node for role, node in nodes.items() if node[0]["class"] == "side"},
    }
    for role, node in roles.items():
        if only and only != role:
            continue
        if blocks:
            add("blank", "")
        add("side", "Side agent" if node is None else f"Side agent · {role}")
        if profile and (choice := models.get((role, profile.get("side")))) and choice.get("model"):
            add(
                "detail",
                binding_detail(profile["side"], choice["model"], choice.get("effort")),
            )
        if node is None:
            if profile is None:
                add("muted", "No advisor profile recorded")
            else:
                provider = profile.get("side") or "Unknown provider"
                wake = profile.get("wake") or "Unknown wake rule"
                add("status", f"Configured · {provider} · wake {wake}")
                add(
                    "muted",
                    f"Automatic advisor {'enabled' if profile.get('advisor') else 'disabled'}",
                )
                if profile.get("hillclimb_wake") is True and "hillclimb" in (
                    profile.get("plugins") or ()
                ):
                    add("muted", "Wake grant · Hillclimb → Side agent")
        else:
            definition, state = node
            add("status", f"{state} · parent {_name(definition['parent'])}")
            if goal := _summary(definition.get("goal")):
                add("detail", goal)
            if grants := definition.get("grants"):
                label = "Recorded grant" if state == "Open" else "Historical grant"
                add("muted", f"{label} · {', '.join(grants)}")
        if closed:
            add("muted", "Run closed")

        machines = [
            definition
            for definition in ((profile or {}).get("machines") or ())
            if role in _machine_routes(definition) or definition["name"] in machine_routes[role]
        ]
        if not machines and only is None:
            add("muted", "No role-linked Temper machine recorded")
        for definition in machines:
            name = definition["name"]
            if transitions := machine_states.get(name):
                current = transitions[-1][2]
                add("status", f"Temper · {name} · {current}")
                for sequence, previous, next_state, source in transitions:
                    source_kind = history.get(source, {}).get("kind")
                    trigger = f" · {source_kind} #{source}" if source_kind else ""
                    add("detail", f"{previous} → {next_state} · #{sequence}{trigger}")
            else:
                current = definition["initial"]
                add("muted", f"Temper · {name} · initial {current}")
            limit = definition.get("limit")
            if isinstance(limit, int) and machine_counts[name] >= limit:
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

        if role in last_turn:
            sequence, status, detail = last_turn[role]
            suffix = f" · {detail}" if detail else ""
            add("status", f"Last observed · {status} · #{sequence}{suffix}")
        elif not by_role[role] and only is None:
            add("muted", "No activity recorded")

        for sequence, style, label, text in by_role[role]:
            event = history[sequence]
            suffix = ""
            if event["kind"] == "notification.requested":
                receipt = delivered.get(event["payload"]["notice_id"])
                suffix = f" · delivered #{receipt}" if receipt else " · requested"
            elif event["kind"] in {"core.message.sent", "core.machine.returned"}:
                receipt = consumed.get(sequence)
                suffix = f" · included in #{receipt}" if receipt else " · recorded"
            elif steering_request(event):
                payload = event["payload"]
                bound = event.get("turn") or payload["id"]
                result = steering.get((bound, payload.get("operation")))
                suffix = f" · {result}" if result else " · requested"
            body = _summary(text)
            preview = f" · {body}" if body else ""
            add(style, f"{label}{suffix} · {_event_ref(sequence)}{preview}")

    return [(style, line) for style, text in blocks for line in _wrapped(text, max(1, width))]
