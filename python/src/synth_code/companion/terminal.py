"""Concise terminal projections. Never retain owner input in the command history."""
from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from ..client import bound_workspace
from ..commands import FillDraft, Overlay, StatusRow
from ..labels import capital, code_label, refusal_words
from ..transcript_markdown import one_line_formulas
from ..transcript_wrap import wrap_line
from . import (
    SOURCE_CONTEXT,
    cards,
    catalog,
    codex_turn_view,
    evidence,
    excerpt,
    index_setup,
    index_text,
    memory,
    owner,
    panels,
    questions,
)
from .state import Session
from .storage import Local, canonical, decode, key

# An account or route that no one connected yet; the runtime calls it unbound.
_ACCESS = {"unbound": "Not connected"}


class _WayOn(StrEnum):
    """What brings back a view that cannot be shown."""

    AGAIN = "Trying again"  # an open view is read again every second
    SEARCH = "/angel search"
    SESSION = "/angel"


# The keys of a result beside Enter, the same as in its Rex pane.
_BY_KEY: Final[Mapping[str, excerpt.Act]] = {keys: act for act, (keys, _) in excerpt.KEYS.items() if len(keys) == 1}


def _catalog(items):
    lines = []
    for row in items:
        lines.append(f"{row['id']} · {capital(refusal_words(row['status']))}")
        lines.append(f"  Used by {', '.join(row['roles'])}" if row["roles"] else "  No agent uses it")
        if row.get("permissions"):
            lines.append("  May use " + ", ".join(cards.safe(p).replace("_", " ") for p in row["permissions"]))
    return "\n".join(lines)


def _keys(data):
    if "advisor" in data:
        route_label, route = "Advisor", data["advisor"]
    else:
        route_label, route = "Manager", data["manager"]
    plugin = data["hillclimb"]
    speech = data.get("transcription") or {}
    availability = speech.get("availability", "check_on_mac")
    # `next` codes are for clients that draw a button; a person reads the state itself.
    speech_line = "Speech · On this device only"
    if availability != "check_on_mac":
        speech_line += f" · {code_label(availability)}"
    account = [code_label(data["identity"]), data["plan"], data["organization"]]
    lines = [
        "Account · " + " · ".join(filter(None, account)),
        " · ".join(filter(None, (route_label, route["selected"], _ACCESS.get(route["access"]) or code_label(route["access"])))),
        f"Cost · {cards.cost(route['budget'])}",
        f"Codex · {_ACCESS.get(data['codex']['status']) or code_label(data['codex']['status'])}",
        speech_line,
        f"Hillclimb · {capital(refusal_words(plugin['activation']))}",
    ]
    if shortcut := data.get("shortcut"):
        lines.insert(5, f"Shortcut · {code_label(shortcut['status'])}")
    if allowance := data.get("included"):
        lines.insert(2, f"Included · ${allowance['remaining_usd']} left · {allowance['reset_at']} · "
                        + ("Current" if allowance["fresh"] else "Stale"))
    return "\n".join(cards.safe(line) for line in lines)


def _excerpt(row):
    """The matching text. The search cuts it at a fixed length, so drop a leading half word."""
    ref, text = row["ref"], row["excerpt"]
    whole = text.startswith(f"{ref['producer']} {ref['item']}")
    return text if whole else "… " + text.partition(" ")[2]


def _last_query(session):
    return session.snapshot()[1].get("search_by_role", {}).get("owner", {}).get("query", "")


def _explained(session, action, raw):
    """Navigate, and turn a Local Index refusal into words the owner can act on."""
    try:
        return _navigate(session, action, raw)
    except ValueError as error:
        opening = action != "search"
        text = index_text.refused(getattr(error, "code", str(error)), query=_last_query(session) if opening else raw, opening=opening)
        if text is None:
            raise
        return Overlay(text)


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
        lines.append(f"{marker} {key(ref)[:12]} · {_excerpt(row)}")
    lines.append(cards.record_label(content["record"]))
    if other:
        content["peer"] = evidence.open_ref(session.local, other)
    content["findings"] = memory.links(session.local, selected)
    shown = [cards.fitted(line, width - 1)[0] for line in lines]
    # The reference and the record are the evidence, so wrap them. A cut sentence can hide the result.
    for line in (selected.get("citation") or selected["revision"], *cards.record_lines(content)[1:]):
        shown.extend(wrap_line(line, width - 1) or [""])
    if len(shown) > height:
        shown[height - 1:] = [f"… {len(shown) - height + 1} more rows"]
    return "\n".join(shown)


def _navigate(session, action, raw):
    if action == "search":
        options = decode(raw) if raw.startswith("{") else {"query": raw}
        query, limit = options["query"], options.get("limit", 10)
        head, _ = session.snapshot()
        hits = catalog.index(session.local).search(query, limit=limit)
        if not hits:
            return Overlay(f"Local Index · {cards.safe(query)} · No match\nNo record in the approved file has all of these words. Try fewer or other words.")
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
                raise ValueError("hit_not_in_result")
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
    heading = f"{view['run']} · {code_label(bound['status'])}"
    if view['phase'] != bound['status']:
        heading += f" · {code_label(view['phase'])}"
    lines = [heading,
             cards.cost(bound.get("budget")), "Recovery · " + code_label(view["recovery"]["reason"])]
    recovery = view["recovery"]
    if recovery.get("action"):
        lines.append(f"#{recovery['receipt']} · {code_label(recovery['action'])}")
    if turns := view.get("codex_turns"):
        lines.extend(codex_turn_view.lines(turns))
    for job in view["activity"]:
        lines.append(f"{code_label(job['role'])} · {job['turn']} · {code_label(job['phase'])}")
    for p in view["views"]:
        visibility = "Visible" if p["visible"] else "Requested"
        lines.append(f"{p['block']} · {p['target']} · {code_label(p['status'])} · {visibility}")
    for field, label in (("blocked_tasks", "Blocked"), ("continuing_tasks", "Can continue")):
        if tasks := view.get(field):
            lines.append(label + " · " + ", ".join(tasks))
    for q in view["questions"]:
        if q["status"] in {"waiting", "deferred"}:
            lines.extend([f"{q['id'][:12]} · {q['caller']} · {code_label(q['status'])} · {one_line_formulas(q['prompt'])}",
                          one_line_formulas(q["consequence"]),
                          " · ".join(f"{i} {one_line_formulas(v)}" for i, v in enumerate(q["choices"], 1))])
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

    def render(self, width, height, *, keys=True):
        """The view for its size. `keys`: the card's own keys work now, so a last line names them."""
        width, height = min(width, 200), min(height, 80)
        if (width, height, keys) == self.viewport and time.monotonic() < self.deadline:
            return self.text
        self.viewport = width, height, keys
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
                if self._acts and height >= 7:  # room for the line of the keys
                    self.last = panels.inspect(self.session, self.block, width=width, height=height - 2)
                shown = list(self.last["requested"]["labels"])
                if self._acts and keys:
                    shown += ["", cards.fitted(excerpt.keys_line(self._acts), width - 1)[0]]
                self.text = "\n".join(shown)
        except (ValueError, KeyError, OSError, EOFError, RuntimeError) as error:
            said = index_text.refused(getattr(error, "code", str(error)), query=_last_query(self.session), opening=True) if self.results else None
            self.text = said or self._unavailable(error)
        return self.text

    def _unavailable(self, error: Exception) -> str:
        from .bridge import refusal
        if isinstance(error, OSError | EOFError) or not (self.results or self.block):
            way_on = _WayOn.AGAIN
        else:
            way_on = _WayOn.SEARCH if self.results else _WayOn.SESSION
        return "\n".join(("Session view unavailable", capital(refusal_words(refusal(error))), way_on.value))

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

    @property
    def _acts(self) -> tuple[excerpt.Act, ...]:
        return tuple(excerpt.Act(offer["act"]) for offer in self.last.get("offers", ())) if self.last else ()

    @property
    def action(self):
        """The name of the card's action on Enter, or empty when it has none."""
        if not self.last:
            return ""
        if excerpt.Act.ADD in self._acts:
            return excerpt.KEYS[excerpt.Act.ADD][1]
        return self.last.get("retest", "")

    @property
    def hint(self) -> str:
        """The key of a card that has one. A result names its keys in its own last line."""
        return f"Enter {self.action}" if self.action and not self._acts else ""

    def press(self, key: int | str, suspend: Callable[[], AbstractContextManager[None]]) -> StatusRow | None:
        """One key of the card, for exactly the result on screen. None: the card has no such key now."""
        act = _BY_KEY.get(chr(key) if isinstance(key, int) and 0 <= key < 0x110000 else key)
        if act is None or act not in self._acts:
            return None
        size = self.last["requested"]
        try:
            if act is excerpt.Act.OPEN_FILE:
                path, line = excerpt.file_of(self.session.local, excerpt.Excerpt.of(self.last["excerpt"]))
                command, sealed = excerpt.pager(path, line)
                with suspend():
                    subprocess.run(command, check=False, cwd=path.parent, env={**os.environ, **sealed})
            else:
                panels.command(self.session, panels.Command(
                    action=act, block=self.block, epoch=self.last["epoch"], frame=self.last["frame"],
                    width=size["width"], height=size["height"]))
        except (ValueError, KeyError, OSError, EOFError, RuntimeError) as error:
            from .bridge import refusal
            return StatusRow(capital(refusal_words(refusal(error))))
        self.deadline = 0
        return StatusRow("")

    def act(self):
        """The draft for exactly the evidence on screen; evidence that has changed since is refused."""
        if not self.action:
            return None
        if excerpt.Act.ADD in self._acts:
            return self._add()
        try:
            retest = panels.retest(self.session, self.last["ref"])
        except (ValueError, KeyError, OSError, EOFError, RuntimeError) as error:
            from .bridge import refusal
            return StatusRow(f"Retest · {refusal_words(refusal(error))}")
        return FillDraft(retest.text, retest.label, "")

    def _add(self):
        """The words on screen, if they still stand in the file."""
        size = self.last["requested"]
        try:
            text = panels.command(self.session, panels.Command(
                action=excerpt.Act.ADD, block=self.block, epoch=self.last["epoch"], frame=self.last["frame"],
                width=size["width"], height=size["height"]))["text"]
        except (ValueError, KeyError, OSError, EOFError, RuntimeError) as error:
            from .bridge import refusal
            return StatusRow(f"Not added · {refusal_words(refusal(error))}")
        return FillDraft(text, "Added to message", "")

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
        if prompt := claim(Session(local)).get("prompt"):
            return prompt
    return codex_turn_view.stale_line(Session(local))


def dispatch(command, client):
    local = Local(client, bound_workspace(client))
    session = Session(local)
    action, _, raw = command.rest.strip().partition(" ")
    if command.name in ("plugins", "experimental"):
        if not action:
            return Overlay(_catalog(owner.execute(local, command.name, {})["integrations"]))
        pack, _, rest = raw.strip().partition(" ")
        if command.name == "experimental" and pack == "local-index":
            lines = index_setup.terminal(local, action, rest.strip()).splitlines()
            return Overlay("\n".join(cards.safe(line) for line in lines))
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
        return _explained(session, action, raw.strip())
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
    elif action == "codex-turns":
        shown = codex_turn_view.command(local, codex_turn_view.typed(raw))
        return Overlay("\n".join(cards.safe(line) for line in codex_turn_view.lines(shown)))
    elif action in {"outbox", "citation", "intent", "priority", "priority-edit", "priority-prompt", "guidance-withdraw",
                    "panels", "manager", "preferences", "preference", "show", "decide", "study", "outcome",
                    "answer", "defer", "recall", "plugin-context", "usage", "index-preview", "index-enable", "index-disable"}:
        result = owner.execute(local, action, decode(raw or "{}"))
        if action == "panels" and "requested" in result:
            monitor = Monitor(session, result["block"])
            return Live(monitor.render(80, 20), monitor)
    else:
        raise ValueError("unknown_session_command")
    return Overlay(cards.safe(canonical(result).decode()))
