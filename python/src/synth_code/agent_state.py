"""Small owner-visible lifecycle projection shared by the native rail and F2.

Never infer a future wake from the time of the last one. An armed cadence
can be suppressed, superseded or removed independently of a turn.
"""

from __future__ import annotations

from collections import deque

from .agent_labels import ADVICE_LABELS, NO_REPLY, OUTCOME_LABELS, WATCH_LABELS, agent_name, wake_label
from .limits import LIMITS
from .side_panel import profile_side_agents

_HISTORY = LIMITS.agent_history_rows
_MAX_SIGNALS = LIMITS.agent_signal_names
_MAX_TURNS = LIMITS.agent_turn_cache
_FACTS = {
    "agent.profile.applied": (),
    "budget.threshold": (),
    "wake.fired": ("role", "key"),
    "wake.skipped": ("role", "key", "reason"),
    "turn.finished": ("role",),
    "turn.cancel_requested": ("role",),
    "side_digest.skipped_unchanged": ("role",),
    "side.outcome": ("role", "outcome"),
    "advisor.review.finished": ("outcome",),
    "advisor.handoff_included": ("recipient",),
    "advisor.handoff_resolved": ("disposition",),
    "machine.transition": ("machine", "from", "to", "role", "action", "profile"),
    "message.completed": ("role", "phase"),
}
_TRIGGERS = {
    "input.received": "Input",
    "pressure.correction": "Correction",
    "tanha.constraint": "Constraint",
    "experiment.observation": "Observation",
    "experiment.paired_grade": "Paired grade",
    "swarms.result": "Swarm result",
    "index.observation": "Index observation",
    "node.closed": "Task closed",
}
_CONTEXT = {
    "goal": "Owner requests",
    "journal_digest_since_last_review": "Journal updates",
    "previous_review_notes": "Review notes",
    "evidence_cohort": "Matched evidence",
    "hypothesis": "Hypothesis",
    "prior_recommendations": "Prior advice",
    "active_sources": "Active sources",
    "panel_specs": "Panels",
    "width_tiers": "Widths",
    "glyph_skills": "Glyph skills",
}


# Where an agent's review limit is set (`LimitSource`, src/review_limit.rs).
_LIMIT_SOURCES = {"runtime": "Default", "project": "Project", "profile": "Profile"}

# Closed mapping of Rust `SkipReason` (`src/wakes/stale_card.rs`).
_WAKE_SKIP_LABELS = {
    "card_answered": "Already answered",
    "idle_terminal_panels": "No new panel evidence",
    "idle_ended_streams": "All streams ended",
    "role_removed": "Agent removed",
    "reaction_depth_exceeded": "Reaction depth limit reached",
}


def _policy_rows(policy):
    """Summarize the active role grants without exposing prompt, rule or tool text."""
    rows = []
    version = policy.get("version")
    if type(version) is int:
        rows.append(f"Agent profile · v{version}")
    seconds = policy.get("cadence_seconds")
    if type(seconds) is int and seconds > 0:
        minutes, remainder = divmod(seconds, 60)
        cadence = f"{seconds}s" if remainder else f"{minutes} min"
        suffix = " · Skip if unchanged" if policy.get("skip_when_unchanged") else ""
        rows.append(f"Cadence · {cadence}{suffix}")
    elif "cadence_seconds" in policy and seconds is None:
        rows.append("Cadence · Off")
    if limit := _review_limit(policy.get("review_limit")):
        rows.append(limit)
    context = [_CONTEXT[key] for key in policy.get("context", ()) if key in _CONTEXT]
    if context:
        rows.append("Context · " + " · ".join(context))
    recipients = [agent_name(_name(name)) for name in policy.get("recipients", ())]
    if recipients:
        rows.append("Can message · " + " · ".join(recipients))
    authority = {"own_only": "Own monitors", "cross_agent": "All monitors"}.get(policy.get("monitors"))
    if authority:
        rows.append(f"Monitor access · {authority}")
    count, fires = policy.get("monitor_count"), policy.get("monitor_fires")
    if type(count) is int and type(fires) is int and (authority or count):
        unit = "trigger" if fires == 1 else "triggers"
        rows.append(f"Owned monitors · {count} active · {fires} {unit}")
    if policy.get("can_revise"):
        scope = "Self and others" if policy.get("can_revise_others") else "Self"
        rows.append("Profile revisions · " + scope)
    if policy.get("workspace_write") is False:
        rows.append("Workspace · Read only")
    return rows


def _review_limit(limit):
    """`Waiting reviews · 2 max · Profile`: the agent's limit and the setting it comes from."""
    if not isinstance(limit, dict):
        return ""
    value, source = limit.get("value"), _LIMIT_SOURCES.get(limit.get("source"))
    return f"Waiting reviews · {value} max · {source}" if type(value) is int and source else ""


def _name(value):
    return " ".join(value.split())[:LIMITS.agent_wake_name_chars] if isinstance(value, str) else ""


def _signal(key):
    if known := wake_label(key):
        return known
    return _name(key.removeprefix("signal:")) if key.startswith("signal:") else "Scheduled wake"


def lifecycle_fields(kind, data, roles):
    """Select scalar fields only. No prompts, message parts or tool output, and of a fault only its code and sentence."""
    if kind == "agent_wakes.armed":
        return {"wakes": [
            {"role": row["role"], "key": _name(row.get("key"))}
            for row in data.get("wakes", ()) if row.get("role") in roles
        ][:LIMITS.agent_armed_wakes]}
    if kind not in _FACTS or (data.get("role") and data["role"] not in roles):
        return None
    if kind == "agent.profile.applied":
        by, version = data.get("by") or {}, data.get("version")
        if by.get("kind") != "agent" or by.get("name") not in roles or type(version) is not int:
            return None
        return {"by": {"kind": "agent", "name": by["name"]}, "version": version}
    if kind == "budget.threshold":
        threshold = data.get("threshold_percent")
        if data.get("role") not in roles or type(threshold) is not int or not 0 < threshold <= 100:
            return None
        return {"role": data["role"], "threshold_percent": threshold}
    result = {key: _name(data[key]) for key in _FACTS[kind] if key in data}
    if kind == "turn.finished":
        # A refusal, a time limit and a stop are told apart by the reason and the code, not by the kind.
        outcome, fault = data.get("outcome") or {}, data.get("fault")
        result["outcome"] = {key: _name(outcome[key]) for key in ("kind", "reason") if isinstance(outcome.get(key), str)}
        if isinstance(fault, dict):
            result["fault"] = {key: fault[key] for key in ("code", "label") if isinstance(fault.get(key), str)}
    return result


class AgentState:
    """Scope events to the active profile and to one run. Snapshots own current status."""

    def __init__(self):
        self.keys = {}
        self.rules = {}
        self.routes = {}
        self.policies = {}
        self.signals = {}
        self._watches: dict[str, list[str]] = {}
        self.turns = {}
        self.history = {}
        self.machines = {}
        self.deadlines = {}
        self.partial = False

    def configure(self, profile):
        keys = profile_side_agents(profile)
        if profile.get("side"):
            keys["side"] = keys["advisor"] = "side"
        self.keys = keys
        self.rules = {}
        self.routes = {}
        for machine in profile.get("machines") or ():
            for rule in machine.get("transitions", ()):
                action = rule.get("action") or {}
                target = action.get("role") or action.get("recipient")
                if target in keys:
                    name, role = _name(machine["name"]), keys[target]
                    self.rules.setdefault(name, set()).add(role)
                    # Summarize only edges addressed to this role. The predicate
                    # value and message body are private, even inside a rule.
                    source, dest = _name(rule.get("from")), _name(rule.get("to"))
                    trigger = _TRIGGERS.get(rule.get("on"))
                    action_label = {"wake": "Wake", "message": "Message"}.get(action.get("kind"))
                    if source and dest and trigger and action_label:
                        guard = " · Conditional" if rule.get("field") is not None else ""
                        label = f"{trigger} → {dest} · {action_label}{guard}"
                        edges = self.routes.setdefault((name, role, source), [])
                        if label not in edges:
                            edges.append(label)
        for turn, role in list(self.turns.items()):
            if role not in keys.values():
                del self.turns[turn]
        for role, entries in self.machines.items():
            for name in list(entries):
                if role not in self.rules.get(name, ()):
                    del entries[name]
        for store in (self.signals, self._watches, self.history, self.machines, self.deadlines, self.policies):
            for role in store.keys() - set(keys.values()):
                del store[role]

    def _restore_recent(self, facts):
        """Merge indexed last-turn facts with live events, preserving newer transitions."""
        by_role = {}
        for fact in facts:
            role = self.keys.get(fact.get("role"))
            seq, kind = fact.get("seq"), fact.get("kind")
            if not role or type(seq) is not int or seq < 1:
                continue
            value = _name(fact.get("value"))
            if kind == "turn.reserved":
                data = {"trigger": {"cause": {"kind": value}}}
            elif kind == "turn.finished":
                data = {"outcome": {"kind": value}}
            elif kind in ("side.outcome", "advisor.review.finished"):
                data = {"outcome": value}
            elif kind == "message.completed":
                data = {"phase": value}
            elif kind == "advisor.handoff_included":
                data = {"recipient": value}
            elif kind == "advisor.handoff_resolved":
                data = {"disposition": value}
            elif kind in ("turn.cancel_requested", "side_digest.skipped_unchanged"):
                data = {}
            else:
                continue
            if label := self._label(kind, data):
                by_role.setdefault(role, {})[seq] = self._entry(fact, label)
        for role, entries in by_role.items():
            entries.update((item["seq"], item) for item in self.history.get(role, ()))
            self.history[role] = deque((entries[k] for k in sorted(entries)), maxlen=_HISTORY)

    def restore(self, snapshot):
        """Current live rows supersede older arms and machine transitions."""
        if not isinstance(snapshot, dict):
            return
        self.observe({"kind": "agent_wakes.armed", "payload": snapshot})
        self.partial = bool(snapshot.get("truncated"))
        self._restore_recent(snapshot.get("recent", ()))
        self.policies.clear()
        for policy in snapshot.get("policies", ()):
            role = self.keys.get(policy.get("role"))
            if role:
                self.policies[role] = _policy_rows(policy)
        self.machines.clear()
        for row in snapshot.get("machines", ()):
            name, state = _name(row.get("name")), _name(row.get("state"))
            count, limit = row.get("count"), row.get("limit")
            if not state or type(count) is not int or type(limit) is not int:
                continue
            for key in self.rules.get(name, ()):
                suffix = " · Limit reached" if count >= limit else ""
                label = f"{name} · {state} · {count}/{limit}{suffix}"
                entry = self._entry({}, label)
                if count < limit and (edges := self.routes.get((name, key, state))):
                    entry["edges"] = list(edges)
                self.machines.setdefault(key, {})[name] = entry

    def observe(self, event):
        kind, data = event["kind"], event["payload"]
        if kind == "agent_wakes.armed":
            self.signals.clear()
            self._watches.clear()
            self.deadlines.clear()
            self.partial = False
            for wake in data.get("wakes", ()):
                role = self.keys.get(wake.get("role"))
                if role:
                    signals = self.signals.setdefault(role, [])
                    name = _signal(wake.get("key", ""))
                    watched = self._watches.setdefault(role, [])
                    if (looks_for := WATCH_LABELS.get(wake.get("key", ""))) and looks_for not in watched:
                        watched.append(looks_for)
                    due = wake.get("due_ms")
                    if type(due) is int and 0 < due < 253402300800000:
                        self.deadlines[role] = min(self.deadlines.get(role, due), due)
                    if name not in signals and len(signals) < _MAX_SIGNALS:
                        signals.append(name)
            return
        if kind == "machine.transition":
            name = _name(data.get("machine"))
            role = self.keys.get(data.get("role"))
            targets = {role} if role else self.rules.get(name, ())
            before, after = _name(data.get("from")), _name(data.get("to"))
            if not name or not before or not after:
                return
            for key in targets:
                label = f"{name} · {before} → {after}"
                if data.get("action") == "block":
                    label = f"{name} · {before} · Blocked"
                entry = self._entry(event, label)
                rows = self.history.setdefault(key, deque(maxlen=_HISTORY))
                if not rows or entry["seq"] > rows[-1]["seq"]:
                    rows.append(entry)
                    self.machines.setdefault(key, {})[name] = entry
            return
        if kind not in _FACTS and kind != "turn.reserved":
            return
        if kind in {"budget.threshold", "agent.profile.applied"}:
            # A profile change takes effect on the next turn, which may belong to
            # another role. Attribute it to its recorded author only.
            data = lifecycle_fields(kind, data, self.keys)
            if data is None:
                return
        turn = event.get("turn") or data.get("id")
        role = self.keys.get(data.get("role")) or self.turns.get(turn)
        if kind == "agent.profile.applied":
            role = self.keys[data["by"]["name"]]
        if kind in ("advisor.review.finished", "advisor.handoff_included", "advisor.handoff_resolved"):
            role = self.keys.get("advisor")
        if not role:
            return
        if kind in {"wake.fired", "wake.skipped"} and not data.get("key", "").startswith("signal:"):
            self.deadlines.pop(role, None)
        if kind == "turn.reserved" and turn:
            if len(self.turns) >= _MAX_TURNS:
                self.turns.pop(next(iter(self.turns)))
            self.turns[turn] = role
        rows = self.history.setdefault(role, deque(maxlen=_HISTORY))
        label = self._label(kind, data)
        if kind == "turn.finished":
            self.turns.pop(turn, None)
        if label and (not rows or not event.get("seq") or event["seq"] > rows[-1]["seq"]):
            rows.append(self._entry(event, label))

    @staticmethod
    def _entry(event, label):
        return {"seq": event.get("seq") or 0, "at": event.get("at"), "label": label}

    @staticmethod
    def _label(kind, data):
        if kind == "turn.reserved":
            cause = (data.get("trigger") or {}).get("cause") or {}
            return "Direct message" if cause.get("kind") == "input" else "Started"
        if kind == "agent.profile.applied":
            return f"Applied profile v{data['version']}"
        if kind == "budget.threshold":
            return f"Budget threshold · {data['threshold_percent']}%"
        if kind == "wake.fired":
            return _signal(data.get("key", ""))
        if kind == "wake.skipped":
            return _WAKE_SKIP_LABELS.get(data.get("reason"), "Check skipped")
        if kind == "side_digest.skipped_unchanged":
            return "No changes"
        if kind == "message.completed" and data.get("phase") == "final":
            return "Replied"
        if kind == "turn.cancel_requested":
            return "Stopping"
        if kind == "turn.finished":
            return OUTCOME_LABELS.get((data.get("outcome") or {}).get("kind"), "Ended")
        if kind == "advisor.handoff_included" and data.get("recipient") == "core":
            return "Included in Core request"
        if kind == "advisor.handoff_resolved":
            return ADVICE_LABELS.get(data.get("disposition"))
        if kind in ("side.outcome", "advisor.review.finished"):
            return OUTCOME_LABELS.get(data.get("outcome"), "Review finished")
        return None

    def recent_labels(self, role):
        """Keep the recommendation in a short timeline even when the review has no chat reply."""
        rows = [item["label"] for item in reversed(self.history.get(role, ()))]
        if rows and rows[0] in {*ADVICE_LABELS.values(), "Included in Core request"}:
            rows = [label for label in rows if label not in {"Completed", NO_REPLY, "Started"}]
        return rows[:LIMITS.agent_timeline_preview_rows]

    def watches(self, role: str) -> tuple[str, ...]:
        """What the agent's armed wakes look out for."""
        return tuple(self._watches.get(role, ()))

    def detail(self, role):
        return {
            "history": list(reversed(self.history.get(role, ()))),
            "signals": self.signals.get(role, []),
            "policy": self.policies.get(role, []),
            "due_ms": self.deadlines.get(role),
            "partial": self.partial,
            "machines": sorted(self.machines.get(role, {}).values(), key=lambda row: -row["seq"])[:_HISTORY],
        }
