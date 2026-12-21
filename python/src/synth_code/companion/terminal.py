"""Concise terminal projections. Never retain owner input in the command history."""
from __future__ import annotations

import time
from dataclasses import dataclass

from ..client import bound_workspace
from ..commands import Overlay
from . import SOURCE_CONTEXT, cards, catalog, evidence, memory, owner, panels, questions
from .state import Session
from .storage import Local, canonical, decode, key


def _catalog(items):
    lines = []
    for row in items:
        lines.append(f"{row['id']} · {row['status']} · {row['scope']} · {row['cost']}")
        lines.append(f"  {row['packaging']} · {row['destination']} · {', '.join(row['roles']) or 'no access'}")
        if row.get("permissions"):
            lines.append("  " + " · ".join(cards.safe(p) for p in row["permissions"]))
    return "\n".join(lines)


def _keys(data):
    if "advisor" in data:
        route_label, route = "Advisor", data["advisor"]
    else:
        route_label, route = "Manager", data["manager"]
    plugin = data["hillclimb"]
    speech = data.get("transcription") or {}
    availability = speech.get("availability", "check_on_mac")
    if availability == "check_on_mac":
        speech_line = "Speech · on device only · availability checked on Mac"
    else:
        speech_line = f"Speech · on device only · {availability} · {speech.get('next', 'text_available')}"
    lines = [
        f"Account · {data['identity']} · {data['plan'] or 'unknown plan'} · {data['usage']}",
        f"Organization · {data['organization'] or 'unknown'}",
        f"{route_label} · {route['selected'] or 'none'} · {route['access']} · {route['next']}",
        f"Usage · {cards.cost(route['budget'])}",
        f"Codex · {data['codex']['status']} · separate usage · {data['codex']['next']}",
        speech_line,
        f"Hillclimb · {plugin['activation']} · {plugin['parent']} · separate approval · {plugin['next']}",
        "Feedback · no automatic reporting",
    ]
    if shortcut := data.get("shortcut"):
        lines.insert(6, f"Shortcut · {shortcut['status']} · {shortcut['next']}")
    if allowance := data.get("included"):
        lines.insert(2, f"Included · ${allowance['remaining_usd']} left · {allowance['reset_at']} · "
                        + ("current" if allowance["fresh"] else "unverified"))
    return "\n".join(cards.safe(line) for line in lines)


def _results(session, width, height):
    latest = evidence.return_to_results(session)
    selected = latest["selected"]
    other = latest["peer"]
    hits = latest["hits"]
    content = evidence.open_ref(session.local, selected)
    lines = [f"Local Index · {latest['query']} · {len(hits)} shown"]
    for row in hits[:max(1, height - 8)]:
        ref = row["ref"]
        marker = "A" if ref == selected else "B" if ref == other else " "
        lines.append(f"{marker} {key(ref)[:12]} · {row['excerpt']}")
    lines.extend([cards.record_label(content["record"]), selected.get("citation") or selected["revision"]])
    if other:
        content["peer"] = evidence.open_ref(session.local, other)
    content["findings"] = memory.links(session.local, selected)
    lines.extend(cards.record_lines(content)[1:])
    return "\n".join(cards._line(line, width - 1)[0] for line in lines[:height])


def _navigate(session, action, raw):
    if action == "search":
        options = decode(raw) if raw.startswith("{") else {"query": raw}
        query, limit = options["query"], options.get("limit", 10)
        head, _ = session.snapshot()
        hits = catalog.index(session.local).search(query, limit=limit)
        if not hits:
            return Overlay(f"Local Index · {cards.safe(query)} · No results")
        evidence.show(session, hits[0]["ref"], query=query, limit=limit, expected=head.epoch)
    elif action == "hit":
        tokens = raw.split()
        if not 1 <= len(tokens) <= 2:
            raise ValueError("hit_required")
        prior = evidence.return_to_results(session)
        refs = []
        for token in tokens:
            matches = [row["ref"] for row in prior["hits"] if len(token) >= 12 and key(row["ref"]).startswith(token)]
            if len(matches) != 1:
                raise ValueError("result_changed")
            refs.append(matches[0])
        evidence.show(session, refs[0], query=prior["query"], peer=refs[1] if len(refs) == 2 else None,
                      expected=prior["epoch"], limit=prior["limit"])
    elif raw not in ("", "{}"):
        raise ValueError("invalid_arguments")
    else:
        evidence.return_to_results(session)
    monitor = Monitor(session, results=True)
    return Live(monitor.render(80, 20), monitor)


def _summary(view):
    bound = view["binding"]
    heading = f"{view['run']} · {bound['status']}"
    if view['phase'] != bound['status']:
        heading += f" · {view['phase']}"
    lines = [heading,
             cards.cost(bound.get("budget")), "Recovery · " + view["recovery"]["reason"]]
    recovery = view["recovery"]
    if recovery.get("action"):
        lines.append(f"#{recovery['receipt']} · {recovery['action']}")
    for job in view["activity"]:
        lines.append(f"{job['role']} · {job['turn']} · {job['phase']}")
    for p in view["views"]:
        visibility = "visible" if p["visible"] else "requested"
        lines.append(f"{p['block']} · {p['target']} · {p['status']} · {visibility}")
    for field, label in (("blocked_tasks", "Blocked"), ("continuing_tasks", "Can continue")):
        if tasks := view.get(field):
            lines.append(label + " · " + ", ".join(tasks))
    for q in view["questions"]:
        if q["status"] in {"waiting", "deferred"}:
            lines.extend([f"{q['id'][:12]} · {q['caller']} · {q['status']} · {q['prompt']}", q["consequence"],
                          " · ".join(f"{i} {v}" for i, v in enumerate(q["choices"], 1))])
    return "\n".join(cards.safe(line) for line in lines)


@dataclass(frozen=True, slots=True)
class Live(Overlay):
    monitor: Monitor


class Monitor:
    """Track flushed labels. Never count a hidden or scrolled-out panel as presented."""

    def __init__(self, session, block=None, *, results=False):
        self.session = session
        self.results = results
        self.block = block
        self.last = None
        self.text = ""
        self.deadline = 0
        self.next_proof = 0.0
        self.observed = None
        self.viewport = None

    def render(self, width, height):
        width, height = min(width, 200), min(height, 80)
        if (width, height) == self.viewport and time.monotonic() < self.deadline:
            return self.text
        self.viewport = width, height
        self.deadline = time.monotonic() + 1
        self.last = None
        try:
            if self.results:
                self.text = _results(self.session, max(2, width), max(1, height))
            elif not self.block:
                self.text = _summary(owner.execute(self.session.local, "snapshot", {}))
            elif width < 20 or height < 5:
                self.text = "Display too small"
            else:
                self.last = panels.inspect(self.session, self.block, width=width, height=height)
                self.text = "\n".join(self.last["requested"]["labels"])
        except (ValueError, KeyError, OSError, EOFError, RuntimeError):
            self.text = "Session view unavailable"
        return self.text

    def flush(self, rows):
        if not self.last or self.last["target"] != "tui":
            return
        proof = self.last["requested"]
        actual = [row[1].rstrip() for row in rows]
        expected = [line.rstrip() for line in proof["labels"]]
        if actual[:len(expected)] != expected:
            self.hide()
            return
        if self.observed == self.last["frame"] and time.monotonic() < self.next_proof:
            return
        try:
            panels.present(self.session, self.block, "tui", self.last["frame"], proof["width"], proof["height"])
            self.next_proof = time.monotonic() + 9
            self.observed = self.last["frame"]
        except (OSError, EOFError, ValueError, RuntimeError):
            self.observed = None

    def hide(self):
        if self.observed:
            try:
                panels.detach(self.session, self.block, self.observed)
            except (OSError, EOFError, ValueError, RuntimeError):
                pass
            self.observed = None


def alert(client):
    local = Local(client, bound_workspace(client))
    result = questions.manage(Session(local), take=True, surface="tui")
    if result["alert"]:
        return f"Decision waiting · {result['alert']['ids'][0][:12]}"
    if SOURCE_CONTEXT and not result["waiting"] and local.get("intent").get("notes"):
        from .priorities import claim
        return claim(Session(local)).get("prompt")
    return None


def dispatch(command, client):
    local = Local(client, bound_workspace(client))
    session = Session(local)
    action, _, raw = command.rest.strip().partition(" ")
    if command.name in ("plugins", "experimental"):
        if not action:
            return Overlay(_catalog(owner.execute(local, command.name, {})["integrations"]))
        if action not in {"enable", "disable", "undo"} or raw != (
            "gepa-ai" if command.name == "plugins" else "hillclimb"
        ):
            raise ValueError("unsupported_catalog_operation")
        result = owner.execute(local, "plugin", {"pack": raw, "operation": action})
    elif command.name == "keys":
        if command.rest not in {"", "refresh"}:
            raise ValueError("unsupported_keys_operation")
        return Overlay(_keys(owner.execute(local, "keys-refresh" if command.rest else "keys", {})))
    elif not action or action == "view":
        monitor = Monitor(session, raw or None)
        return Live(monitor.render(80, 20), monitor)
    elif action in {"search", "hit", "results"}:
        return _navigate(session, action, raw.strip())
    elif action == "answer" and not raw.startswith("{"):
        prefix, _, number = raw.partition(" ")
        matches = [q for q in questions.manage(session)["questions"] if q["id"].startswith(prefix)]
        if (len(prefix) < 12 or len(matches) != 1 or not number.isdecimal()
                or not 1 <= int(number) <= len(matches[0].get("choices", ()))):
            raise ValueError("question_or_choice_missing")
        q = matches[0]
        result = questions.answer(session, questions.Answer(
            question=q["id"], operation=key([q["id"], number]), epoch=q["epoch"], choice=q["choices"][int(number)-1],
        ))
    elif action in {"outbox", "citation", "intent", "priority", "priority-edit", "priority-prompt", "guidance-withdraw",
                    "panels", "manager", "preferences", "preference", "show", "decide",
                    "answer", "defer", "recall", "plugin-context", "usage", "index-preview", "index-enable", "index-disable"}:
        result = owner.execute(local, action, decode(raw or "{}"))
        if action == "panels" and "requested" in result:
            monitor = Monitor(session, result["block"])
            return Live(monitor.render(80, 20), monitor)
    else:
        raise ValueError("unknown_session_command")
    return Overlay(cards.safe(canonical(result).decode()))
