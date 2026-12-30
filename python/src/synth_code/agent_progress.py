"""What an agent read, spent and reported, folded from journal events for both clients.

The terminal panels and the Mac bridge each feed committed events to one `AgentProgress`. After a
reconnect the runtime's `side_activity` rows supply what the short history page cannot. A missing
measurement stays missing: it is never shown as zero, and delivery to Core never implies use.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from .accounting import cut_without_count
from .agent_incidents import AgentIncidents
from .agent_labels import (
    CHECK_LABELS,
    HANDOFF_LABELS,
    TOKENS_UNAVAILABLE,
    WAKE_LABELS,
    Check,
    Handoff,
    clock_label,
    lost_answers_label,
    wake_label,
)
from .agent_messages import AgentMessages
from .agent_totals import AgentTotals
from .limits import LIMITS
from .side_model_bindings import (
    TokenCounts,
    Usage,
    UsageKind,
    combine_usage,
    format_decimal_usd,
    usage_from_step_receipt,
)
from .side_quiet import ACTED_OUTCOME, QUIET_OUTCOME
from .tool_call_paths import ToolCallPaths

__all__ = ["AgentProgress", "without_handoff_markers", "without_live_handoff_markers"]

_CORE = "core"
_MARKER = re.compile(r"\[(used|deferred):([a-zA-Z0-9_.-]+)\]")
_MARKER_LINE = re.compile(r"\n[ \t]*(?:\[(?:used|deferred):[a-zA-Z0-9_.-]+\][ \t]*)+(?=\n|$)")
_MARKED = {"used": Handoff.USED, "deferred": Handoff.DEFERRED}
_CHECKS = {QUIET_OUTCOME: Check.QUIET, ACTED_OUTCOME: Check.ACTED}
_FURTHER = {Handoff.SENT: 0, Handoff.DELIVERED: 1, Handoff.USED: 2, Handoff.DEFERRED: 2}


def without_handoff_markers(text: str) -> str:
    """Core's reply without its `[used:id]` / `[deferred:id]` markers: F3 and the Mac rows show them."""
    if "[used:" not in text and "[deferred:" not in text:
        return text
    return _MARKER.sub("", _MARKER_LINE.sub("", "\n" + text)[1:]).rstrip()


def without_live_handoff_markers(text: str) -> str:
    """The same for a reply still being written: a marker does not show for the moment it is half there."""
    start = text.rfind("[")
    begun = text[start + 1:] if start >= 0 else ""
    if begun and "]" not in begun and any(name.startswith(begun) or begun.startswith(name) for name in ("used:", "deferred:")):
        text = text[:start].rstrip()
    return without_handoff_markers(text)


def _tokens_label(tokens: TokenCounts) -> str:
    parts = ((tokens.input_tokens, "in"), (tokens.output_tokens, "out"))
    counts = [f"{count:,} {side}" for count, side in parts if count is not None]
    return "Tokens · " + (" · ".join(counts) or f"{tokens.total_tokens:,} total")


@dataclass(frozen=True, slots=True)
class _Check:
    kind: Check
    at: datetime | None


@dataclass(slots=True)
class _Turn:
    """An agent's latest turn. `whole` is false when its start was before the events seen here."""

    id: str
    whole: bool
    trigger: str = ""
    reads: list[str] = field(default_factory=list)
    check: _Check | None = None
    finished: bool = False
    # The answer was cut off and has no count: what is known is from the requests before it.
    cut: bool = False
    tokens: TokenCounts | None = None
    repeated: int = 0
    receipts: Usage | None = None

    def add_receipt(self, receipt: Mapping[str, object]) -> None:
        step = usage_from_step_receipt(receipt)
        self.receipts = step if self.receipts is None else combine_usage(self.receipts, step)

    def usage_label(self) -> str:
        if not self.finished:
            return ""
        return " · ".join(filter(None, (self._tokens(), lost_answers_label(self.repeated))))

    def _tokens(self) -> str:
        label = TOKENS_UNAVAILABLE if self.tokens is None else _tokens_label(self.tokens)
        if self.cut:
            return f"{label} · cut answer not counted" if self.tokens is not None else label
        # A price is shown only when every step of the turn was seen and carried one.
        if self.whole and self.receipts is not None and self.receipts.kind is UsageKind.REPORTED:
            label += f" · {format_decimal_usd(self.receipts.cost_usd)}"
        return label

    def reads_label(self) -> str:
        shown = self.reads[: LIMITS.agent_timeline_preview_rows]
        more = len(self.reads) - len(shown)
        return " · ".join(["Read", *shown, *([f"+{more}"] if more else [])]) if shown else ""

    def check_label(self) -> str:
        if self.check is None:
            return ""
        at = clock_label(self.check.at) if self.check.at is not None else ""
        return " · ".join(filter(None, (CHECK_LABELS[self.check.kind], at, self.trigger)))


@dataclass(slots=True)
class _Sent:
    seq: int
    state: Handoff

    def advance(self, state: Handoff) -> None:
        if _FURTHER[state] >= _FURTHER[self.state]:
            self.state = state


def _instant(at: object) -> datetime | None:
    return datetime.fromisoformat(at) if isinstance(at, str) and at else None


class AgentProgress:
    """Latest turn and latest message to Core, by the row key each agent shows under."""

    def __init__(self) -> None:
        self._rows: Mapping[str, str] = {}
        self._turns: dict[str, _Turn] = {}
        self._sent: dict[str, _Sent] = {}
        self._paths = ToolCallPaths()
        self._core_turn: str | None = None
        self.incidents, self.messages = AgentIncidents(), AgentMessages()
        self.totals = AgentTotals()

    def configure(self, rows: Mapping[str, str], side_provider: str | None = None) -> None:
        """`{agent name: row key}` of the profile in force (`side_panel.profile_side_agents`)."""
        self._rows = dict(rows)
        self.incidents.configure(rows, side_provider)

    def _key(self, role: str) -> str:
        return self._rows.get(role, role)

    def subject(self, tool_id: str) -> str | None:
        """The file or command a tool call named, from the step that asked for it."""
        return self._paths.path(tool_id)

    def observe(self, event: Mapping) -> None:
        kind, data = event["kind"], event["payload"]
        turn_id = event.get("turn") or (data.get("id") if kind == "turn.reserved" else None)
        self._paths.note(event)
        self.incidents.observe(event)
        self.messages.observe(event)
        self.totals.note(event)
        if kind == "turn.reserved" and turn_id:
            if data["role"] == _CORE:
                self._core_turn = turn_id
                self._delivered(row["event"] for row in data.get("inbox", ()))
            else:
                self._turns[self._key(data["role"])] = _Turn(turn_id, True, self._cause(data))
            return
        if kind == "step.requested" and turn_id and turn_id == self._core_turn:
            self._delivered(data.get("inbox_events", ()))
        elif kind == "agent.message" and data["to"] == _CORE and data["summary"]:
            self._sent[self._key(data["from"])] = _Sent(event["seq"], Handoff.SENT)
        elif kind == "message.completed" and data.get("role") == _CORE:
            for decision, node in _MARKER.findall(data.get("text") or ""):
                if node in self._sent:
                    self._sent[node].advance(_MARKED[decision])
        elif (turn := self._turn(turn_id)) is not None:
            self._observe_turn(turn, kind, data, event)

    def _turn(self, turn_id: str | None) -> _Turn | None:
        return next((turn for turn in self._turns.values() if turn.id == turn_id), None) if turn_id else None

    @staticmethod
    def _cause(data: Mapping) -> str:
        cause = (data.get("trigger") or {}).get("cause") or {}
        return WAKE_LABELS["input"] if cause.get("kind") == "input" else ""

    def _observe_turn(self, turn: _Turn, kind: str, data: Mapping, event: Mapping) -> None:
        if kind == "wake.fired":
            turn.trigger = wake_label(data.get("key") or "") or turn.trigger
        elif kind == "tool.started" and data["kind"] == "read":
            name = self.subject(data["tool_id"]) or _read_name(data.get("target") or "")
            if name and name not in turn.reads:
                turn.reads.append(name)
        elif kind == "step.answered" and isinstance(receipt := data.get("receipt"), Mapping):
            turn.add_receipt(receipt)
        elif kind == "side.outcome" and data["outcome"] in _CHECKS:
            turn.check = _Check(_CHECKS[data["outcome"]], _instant(event.get("at")))
        elif kind == "side_digest.skipped_unchanged":
            turn.check = _Check(Check.UNCHANGED, _instant(event.get("at")))
        elif kind == "turn.finished":
            turn.finished, turn.cut = True, cut_without_count(data)
            turn.repeated = data.get("repeated_calls") or 0
            before = (data.get("completed_step_usage") or {}) if turn.cut else data
            turn.tokens = TokenCounts.from_mapping(before.get("usage"))

    def _delivered(self, events: Iterable[int]) -> None:
        included = set(events)
        for sent in self._sent.values():
            if sent.seq in included:
                sent.advance(Handoff.DELIVERED)

    def restore(
        self, activity: Iterable[Mapping], automation: Mapping | None = None, *,
        pauses: Iterable[Mapping] | None = None, arrived: Iterable[Mapping] = (),
    ) -> None:
        """Fill in what the runtime recorded before the events this client has seen.

        ARRIVED are activity rows that may be older than those events: only their deliveries still hold.
        """
        if pauses is not None:
            self.incidents.restore(pauses)
        for row in activity:
            key, recorded = self._key(row["role"]), row.get("progress") or {}
            turn = self._turns.get(key)
            if turn is None or turn.id != row["turn"]:
                turn = self._turns[key] = _Turn(row["turn"], False)
            if recorded.get("finished_at") and not turn.finished:
                turn.finished = True
                turn.tokens = TokenCounts.from_mapping(recorded)
                turn.repeated = recorded.get("repeated_calls") or 0
            if "stall" in recorded:  # an older runtime does not say
                self.incidents.restore_stall(row["role"], row["turn"], recorded["stall"])
            if handoff := recorded.get("handoff"):
                sent = self._sent.get(key)
                if sent is None or sent.seq != handoff["seq"]:
                    self._sent[key] = _Sent(handoff["seq"], Handoff.SENT)
                self._confirm(row)
        for row in arrived:
            self._confirm(row)
        for fact in (automation or {}).get("recent", ()):
            self._restore_check(fact)

    def _confirm(self, row: Mapping) -> None:
        """The runtime's own word that an agent's latest message is in a request of Core."""
        handoff = (row.get("progress") or {}).get("handoff")
        if handoff and handoff["delivered"]:
            self._delivered((handoff["seq"],))
            self.totals.confirm(handoff["seq"])

    def _restore_check(self, fact: Mapping) -> None:
        turn = self._turns.get(self._key(fact["role"]))
        if turn is None:
            return
        if fact["kind"] == "turn.reserved" and fact.get("value") == "input":
            turn.trigger = turn.trigger or WAKE_LABELS["input"]
        elif turn.check is None and fact["kind"] == "side.outcome" and fact.get("value") in _CHECKS:
            turn.check = _Check(_CHECKS[fact["value"]], _instant(fact.get("at")))
        elif turn.check is None and fact["kind"] == "side_digest.skipped_unchanged":
            turn.check = _Check(Check.UNCHANGED, _instant(fact.get("at")))

    def handoff(self, key: str) -> Handoff | None:
        """`None`: this agent has sent Core nothing that is known here."""
        sent = self._sent.get(key)
        return sent.state if sent is not None else None

    def handoff_label(self, key: str) -> str:
        state = self.handoff(key)
        return HANDOFF_LABELS[state] if state is not None else ""

    def usage_label(self, key: str) -> str:
        turn = self._turns.get(key)
        return turn.usage_label() if turn is not None else ""

    def total_label(self, key: str) -> str:
        """All finished turns of the agent in this run and their tokens."""
        return self.totals.label(*{key, *(role for role, row in self._rows.items() if row == key)})

    def reads_label(self, key: str) -> str:
        turn = self._turns.get(key)
        return turn.reads_label() if turn is not None else ""

    def check_label(self, key: str) -> str:
        turn = self._turns.get(key)
        return turn.check_label() if turn is not None else ""

    def incident_label(self, key: str) -> str:
        incident = self.incidents.current(key)
        return incident.label if incident is not None else ""

    def headline(self, key: str) -> str:
        """The one line under an agent's name: what holds its work up, else how its own check ended."""
        return self.incident_label(key) or self.check_label(key)

    def turn_rows(self, key: str) -> tuple[str, ...]:
        """What holds the agent up, and the latest turn's check, reads and usage: only the ones that are known."""
        incident = self.incidents.current(key)
        return tuple(filter(None, (
            incident.full_label if incident is not None else "",
            self.check_label(key), self.reads_label(key), self.usage_label(key))))

    def detail_rows(self, key: str, *, side: bool) -> tuple[str, ...]:
        """`turn_rows` for a view with room for one agent. Only a side agent has many turns to add up."""
        rows = (*self.turn_rows(key), self.total_label(key) if side else "")
        return tuple(row for row in rows if row and row != TOKENS_UNAVAILABLE)


def _read_name(target: str) -> str:
    """`read_journal` reads the journal: name what it reads when the call named no file."""
    return target.removeprefix("read_").removesuffix("_read").replace("_", " ")
