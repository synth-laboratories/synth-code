"""What connected tools answered, as the cards that stand under their steps in the conversation.

The terminal and the Mac app show the same cards. They are made from the runtime's `mcp.results`, which reads the journal
alone: to draw a card or to open a session again asks no server and costs nothing. A server's data are data: every text
becomes visible characters, a link stays text, and what is too long is cut and says so. A server that needs a card of its
own has a maker (`_MAKERS`); every other result is a table, names with values, or text.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from importlib import import_module
from typing import Any, Final, TypeAlias

from .approvals import approve_with_receipt
from .block_text import plain_line
from .cells import graphemes, sanitize_text
from .client import Client, Rejected
from .limits import LIMITS

__all__ = [
    "Act", "Answer", "Block", "Call", "CallState", "Card", "CardState", "Fields", "Follow", "Item", "Items", "ResultCards", "StepKey", "Table", "Words",
    "clip", "decode", "line", "make", "paragraphs", "perform", "quoted", "read_cards", "without_acts",
]

_LOG = logging.getLogger(__name__)
COMMAND: Final = "mcp.results"
FOLLOW: Final = "mcp.follow"
_MORE: Final = "…"

# The turn and the call of the step where a card stands.
StepKey: TypeAlias = tuple[str, str]


class CallState(StrEnum):
    """The runtime's own words (`src/mcp_bridge/results.rs`)."""

    NEEDS_YOU = "needs_you"
    RUNNING = "running"
    ANSWERED = "answered"
    DECLINED = "declined"
    REFUSED = "refused"
    IN_DOUBT = "in_doubt"
    STOPPED = "stopped"


class CardState(StrEnum):
    """Which mark and which color a card has. Its words say what happened."""

    NEEDS_YOU = "needs_you"
    RUNNING = "running"
    DONE = "done"
    # An end that nobody has to repair: no answer, cancelled, declined.
    QUIET = "quiet"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class Answer:
    is_error: bool
    structured: Any
    text: str
    cut: bool


@dataclass(frozen=True, slots=True)
class Call:
    """One call of a tool on a connected server."""

    at: StepKey
    # The person asked for it on a card.
    owner: bool
    seq: int | None
    server: str
    tool: str
    arguments: Mapping[str, Any]
    effect: str | None
    state: CallState
    code: str
    began: datetime | None
    ended: datetime | None
    answer: Answer | None

    @property
    def data(self) -> Mapping[str, Any]:
        """The server's structured answer, when it is an object."""
        held = None if self.answer is None else self.answer.structured
        return held if isinstance(held, Mapping) else {}


@dataclass(frozen=True, slots=True)
class Follow:
    """Another tool of the same server. One that costs nothing needs no card beside the press itself."""

    at: StepKey
    tool: str
    arguments: Mapping[str, Any]
    free: bool


@dataclass(frozen=True, slots=True)
class Act:
    id: str
    label: str
    follow: Follow


@dataclass(frozen=True, slots=True)
class Words:
    text: str
    quiet: bool = False


@dataclass(frozen=True, slots=True)
class Fields:
    rows: tuple[tuple[str, str], ...]
    more: int = 0


@dataclass(frozen=True, slots=True)
class Table:
    columns: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    more: int = 0
    more_columns: int = 0


@dataclass(frozen=True, slots=True)
class Item:
    """One row that a person can open: its number, what it is, a short passage, and its whole text when it is there."""

    mark: str
    title: str
    note: str = ""
    passage: str = ""
    body: str = ""
    act: Act | None = None


@dataclass(frozen=True, slots=True)
class Items:
    title: str
    items: tuple[Item, ...]
    more: int = 0


Block: TypeAlias = Words | Fields | Table | Items


@dataclass(frozen=True, slots=True)
class Card:
    id: str
    step: StepKey
    seq: int | None
    name: str
    state: CardState
    # What happened, in one or two words: `Searching`, `No answer`.
    word: str
    facts: tuple[str, ...] = ()
    blocks: tuple[Block, ...] = ()
    acts: tuple[Act, ...] = ()
    # From when it runs; None when it does not.
    since: datetime | None = None
    # It stays when the steps of its turn are folded.
    stands: bool = False

    def find(self, act: str) -> Act | None:
        offered = [*self.acts, *(item.act for block in self.blocks if isinstance(block, Items) for item in block.items if item.act)]
        return next((one for one in offered if one.id == act), None)

    def to_wire(self) -> dict[str, object]:
        """The card for the Mac app. What an act sends stays here: the app gives back its name alone."""
        return {
            "id": self.id, "name": self.name, "state": self.state.value, "word": self.word, "facts": list(self.facts), "stands": self.stands,
            "since": None if self.since is None else self.since.isoformat().replace("+00:00", "Z"),
            "blocks": [_block_wire(block) for block in self.blocks], "acts": [_act_wire(act) for act in self.acts],
        }


ResultCards: TypeAlias = Mapping[StepKey, tuple[Card, ...]]
# Takes the calls of its server, in their order, and the time now.
Maker: TypeAlias = Callable[[Sequence[Call], datetime], Sequence[Card]]

# A server of ours whose results have cards of their own.
_MAKERS: Final[Mapping[str, str]] = {
}


def _act_wire(act: Act) -> dict[str, str]:
    return {"id": act.id, "label": act.label}


def _block_wire(block: Block) -> dict[str, object]:
    match block:
        case Words(text, quiet):
            return {"kind": "words", "text": text, "quiet": quiet}
        case Fields(rows, more):
            return {"kind": "fields", "rows": [list(row) for row in rows], "more": more}
        case Table(columns, rows, more, more_columns):
            return {"kind": "table", "columns": list(columns), "rows": [list(row) for row in rows], "more": more, "more_columns": more_columns}
        case Items(title, items, more):
            return {"kind": "items", "title": title, "more": more, "items": [
                {"mark": item.mark, "title": item.title, "note": item.note, "passage": item.passage, "body": item.body,
                 "act": None if item.act is None else _act_wire(item.act)} for item in items]}


# ── text of a server ──────────────────────────────────────────────────────────────────────────────────────────────


def clip(text: str, most: int) -> str:
    """At most MOST characters of TEXT, ending at a whole one, with a mark when something is left out."""
    if len(text) <= most:
        return text
    kept: list[str] = []
    size = 0
    for piece, _ in graphemes(text):
        size += len(piece)
        if size >= most:
            break
        kept.append(piece)
    return "".join(kept).rstrip() + _MORE


def line(raw: object, most: int | None = None) -> str:
    """One visible line of a value from a server: no control, no turned direction, no break."""
    text = " ".join(sanitize_text(str(raw)[:LIMITS.result_card_text_chars * 4]).split())
    text = text if plain_line(text) else "".join(char for char in text if char.isprintable())
    return clip(text, LIMITS.result_card_cell_chars if most is None else most)


def quoted(raw: str, most: int) -> str:
    """The words of a source exactly as they are, with their lines and spaces. A character that nobody can see, or that turns
    the direction of the text, is shown as `\ufffd`: it is not left out in silence."""
    kept = [one if plain_line(one) else "".join(char if char.isprintable() else "\ufffd" for char in one)
            for one in raw[:most * 4].replace("\r\n", "\n").replace("\t", "    ").split("\n")]
    return clip("\n".join(kept), most)


def paragraphs(raw: str, most: int | None = None) -> str:
    """The visible text of a server with its own lines, and no more than one empty line between two."""
    most = LIMITS.result_card_text_chars if most is None else most
    kept: list[str] = []
    for one in sanitize_text(raw[:most * 4]).split("\n"):
        text = one.rstrip()
        text = text if plain_line(text) else "".join(char for char in text if char.isprintable())
        if text or kept and kept[-1]:
            kept.append(text)
    return clip("\n".join(kept).strip("\n"), most)


# ── any result ────────────────────────────────────────────────────────────────────────────────────────────────────


def _cell(value: object) -> str:
    match value:
        case None:
            return "—"
        case bool():
            return "yes" if value else "no"
        case str():
            return line(value) or "—"
        case int() | float():
            return line(value)
        case Mapping():
            return f"{len(value)} field{'' if len(value) == 1 else 's'}"
        case [*values] if len(values) <= 4 and all(isinstance(one, (str, int, float)) for one in values):
            return line(", ".join(map(str, values))) or "—"
        case [*values]:
            return f"{len(values)} item{'' if len(values) == 1 else 's'}"
    return line(value)


def _table(rows: Sequence[Mapping[str, Any]]) -> Table:
    shown = rows[:LIMITS.result_card_rows]
    names = list(dict.fromkeys(str(name) for row in shown for name in row))
    columns = names[:LIMITS.result_card_columns]
    return Table(tuple(line(name, 40) or "—" for name in columns), tuple(tuple(_cell(row.get(name)) for name in columns) for row in shown),
                 len(rows) - len(shown), len(names) - len(columns))


def _is_rows(value: object) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(row, Mapping) and row for row in value)


def _blocks(value: object) -> tuple[Block, ...]:
    """VALUE as a person reads it. A list of objects is a table, an object is names with values."""
    match value:
        case str():
            return (Words(paragraphs(value)),) if value.strip() else ()
        case Mapping() if len(value) == 1 and (only := next(iter(value))) in ("result", "results", "items", "data"):
            return _blocks(value[only])
        case Mapping() if value:
            tables = {name: held for name, held in value.items() if _is_rows(held)}
            plain = [(name, held) for name, held in value.items() if name not in tables]
            shown = plain[:LIMITS.result_card_rows]
            fields = (Fields(tuple((line(name, 40) or "—", _cell(held)) for name, held in shown), len(plain) - len(shown)),) if shown else ()
            # One table is what a person reads; the others say how long they are.
            first, *others = tables.items() if tables else (None,)
            named = () if first is None else (Words(line(first[0], 40), quiet=True), _table(first[1]))
            rest = tuple(Words(f"{line(name, 40)} · {_cell(held)}", quiet=True) for name, held in others[:LIMITS.result_card_rows])
            return (*fields, *named, *rest)
        case [*rows] if _is_rows(rows):
            return (_table(rows),)
        case [*values] if values:
            kept = values[:LIMITS.result_card_rows]
            return (Words("\n".join(map(_cell, kept))), *((Words(f"{len(values) - len(kept)} more", quiet=True),) if len(values) > len(kept) else ()))
        case bool() | int() | float():
            return (Words(_cell(value)),)
    return ()


def _is_json(text: str) -> bool:
    if not text.lstrip().startswith(("{", "[")):
        return False
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _general(call: Call) -> Card | None:
    """A readable card of any answer. A call without one has its row in the conversation, which says how it ended."""
    answer = call.answer
    if answer is None:
        return None
    # A server that wrote its data as text gets no card: the text is not for a person.
    blocks = _blocks(answer.structured) if answer.structured is not None else () if _is_json(answer.text) else _blocks(answer.text)
    if answer.cut:
        blocks = (*blocks, Words("Not all of it is shown", quiet=True))
    if not blocks:
        return None
    return Card(f"{call.at[0]}:{call.at[1]}", call.at, call.seq, f"{line(call.server, 40)} · {line(call.tool, 60).replace('_', ' ')}",
                CardState.FAILED if answer.is_error else CardState.DONE, "Error" if answer.is_error else "Answered", blocks=blocks)


def _made_by(server: str, calls: Sequence[Call], now: datetime) -> Sequence[Card]:
    if (module := _MAKERS.get(server)) is not None:
        try:
            made: Maker = import_module(module).cards
            return made(calls, now)
        except ModuleNotFoundError:
            _LOG.debug("no cards for %s in this build", server)
        except (ArithmeticError, KeyError, TypeError, ValueError) as error:
            _LOG.warning("the results of %s do not have their usual form: %s", server, type(error).__name__)
    return [card for call in calls if not call.owner and (card := _general(call)) is not None]


def make(calls: Sequence[Call], now: datetime | None = None) -> ResultCards:
    """The cards of CALLS by the step where they stand."""
    now = now or datetime.now(UTC)
    by_server: dict[str, list[Call]] = {}
    for call in calls:
        by_server.setdefault(call.server, []).append(call)
    placed: dict[StepKey, tuple[Card, ...]] = {}
    for server, held in by_server.items():
        for card in _made_by(server, held, now):
            placed[card.step] = (*placed.get(card.step, ()), card)
    return placed


# ── the runtime ───────────────────────────────────────────────────────────────────────────────────────────────────


def _time(raw: str | None) -> datetime | None:
    return None if raw is None else datetime.fromisoformat(raw.replace("Z", "+00:00"))


def _answer(raw: object) -> Answer | None:
    match raw:
        case None:
            return None
        case {"is_error": bool(failed), "structured": structured, "text": str(text), "cut": bool(cut), **rest} if not rest:
            return Answer(failed, structured, text, cut)
    raise ValueError("mcp_results_malformed: answer")


def _call(raw: object) -> Call:
    match raw:
        case {"at": {"turn": str(turn), "call": str(call)}, "owner": bool(owner), "seq": int() | None as seq, "server": str(server),
              "tool": str(tool), "arguments": arguments, "effect": str() | None as effect, "state": str(state), "code": str() | None as code,
              "began": str() | None as began, "ended": str() | None as ended, "answer": answer, **rest} if not rest:
            return Call((turn, call), owner, seq, server, tool, arguments if isinstance(arguments, Mapping) else {}, effect,
                        CallState(state), code or "", _time(began), _time(ended), _answer(answer))
    raise ValueError("mcp_results_malformed: call")


def decode(raw: object, run: str) -> tuple[Call, ...]:
    match raw:
        case {"run": str(named), "calls": list(calls), "omitted": int(), **rest} if not rest and named == run:
            return tuple(map(_call, calls))
    raise ValueError("mcp_results_malformed")


def read_cards(client: Client) -> ResultCards | None:
    """The cards now, or None when they cannot be read. The conversation is there without them."""
    try:
        return make(decode(client.send(COMMAND), client.run))
    except (Rejected, OSError, ValueError) as error:
        _LOG.warning("mcp.results could not be read: %s", error)
        return None


def perform(client: Client, card: str, act: str) -> bool:
    """The person pressed ACT on CARD. True when it was sent; False when its price now waits on an approval card.

    What is sent is made here from the journal, never from what a client names.
    """
    placed = make(decode(client.send(COMMAND), client.run))
    offered = next((one for held in placed.values() for one in held if one.id == card), None)
    if offered is None or (chosen := offered.find(act)) is None:
        raise ValueError("result_card_changed")
    follow = chosen.follow
    made = client.send(FOLLOW, at={"turn": follow.at[0], "call": follow.at[1]}, tool=follow.tool, arguments=dict(follow.arguments))
    if follow.free:
        approve_with_receipt(client, made["effect"], made["digest"])
    return follow.free


def without_acts(card: Card) -> Card:
    """The same card where nobody may act: a shared or an old view."""
    blocks = tuple(replace(block, items=tuple(replace(item, act=None) for item in block.items)) if isinstance(block, Items) else block
                   for block in card.blocks)
    return replace(card, acts=(), blocks=blocks)
