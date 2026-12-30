"""The card of an automation in the terminal's talk: one block where it was made, current in place.

Three rows, and one more for the steps of a plan or the states of a machine. How many follows from the definition, so
a change of state never moves the talk. The drawer (F4) has the rest.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Final

from .automation_inline import GraphNode, Made, NodeState
from .automation_model import HistoryEvent
from .automation_view import AutomationsView, DetailView
from .automation_words import HISTORY_LABEL
from .cells import cell_width, fit_cells
from .render_types import Row, Span
from .terminal_automations import state_row, state_style

__all__ = ["CARD", "AutomationTalk", "TalkCard", "card_rows"]

CARD: Final = "automation"  # The style of the block.
_INDENT: Final = "  "
_WIDTH_MAX: Final = 88
_UNKNOWN: Final = "Unknown"
_MARKS: Final[Mapping[NodeState, str]] = {
    NodeState.WAITING: "○", NodeState.RUNNING: "●", NodeState.DONE: "✓", NodeState.FAILED: "×", NodeState.BLOCKED: "–",
    NodeState.CANCELLED: "–", NodeState.UNKNOWN: "?", NodeState.CURRENT: "●", NodeState.STATE: "○",
}


class Standing(Enum):
    LISTED = auto()
    UNKNOWN = auto()  # No list was read yet, or it does not have this one yet.
    REMOVED = auto()


@dataclass(frozen=True, slots=True)
class TalkCard:
    """What one block shows. DETAIL is what the list said last."""

    made: Made
    detail: DetailView | None = None
    standing: Standing = Standing.UNKNOWN


@dataclass(slots=True)
class AutomationTalk:
    """The cards by their block, and the list that is held for them."""

    cards: dict[int, TalkCard] = field(default_factory=dict)
    _view: AutomationsView | None = None
    _through: int = 0

    def add(self, block: int, made: Made) -> None:
        self.cards[block] = self._current(TalkCard(made))

    def hold(self, view: AutomationsView, through: int) -> Sequence[int]:
        """The blocks that change with VIEW, which was read after the event THROUGH."""
        self._view, self._through = view, through
        now = {block: self._current(card) for block, card in self.cards.items()}
        changed = [block for block, card in now.items() if card != self.cards[block]]
        self.cards = now
        return changed

    def move(self, moved: Callable[[int], int]) -> None:
        self.cards = {moved(block): card for block, card in self.cards.items()}

    def _current(self, card: TalkCard) -> TalkCard:
        if self._view is None:
            return card
        found = self._view.detail(card.made.id)
        # A name can be given again after a removal; the newer one has a card of its own.
        if found is not None and found.card.created_seq in (None, card.made.seq):
            return TalkCard(card.made, found, Standing.LISTED)
        gone = card.standing is not Standing.UNKNOWN or self._through >= (card.made.seq or 0)
        return TalkCard(card.made, card.detail, Standing.REMOVED if gone else Standing.UNKNOWN)


def card_rows(card: TalkCard, width: int) -> tuple[Row, ...]:
    room = max(1, min(width, _WIDTH_MAX))
    detail = card.detail
    match card.standing:
        case Standing.LISTED if detail is not None:
            word, style = detail.card.word, state_style(detail.row.state)
        case Standing.REMOVED:
            word, style = HISTORY_LABEL[HistoryEvent.REMOVED], "muted"
        case _:
            word, style = _UNKNOWN, "muted"
    name = card.made.label if detail is None else f"{detail.row.label} · {detail.row.kind}"
    head, parts = state_row("", name, word, room, style, strong=True)
    header = Row(head, tuple(Span(part.text, part.style) for part in parts))
    if detail is None:
        return (header, *(() if card.standing is Standing.REMOVED else (_line(""), _line(""))))
    lines = [_line(detail.card.does, room, "detail"), _line(detail.card.now, room)]
    if detail.card.graph:
        lines.append(_line(_steps(detail.card.graph, room - len(_INDENT)), room))
    return (header, *lines)


def _line(text: str, room: int = 0, style: str = "muted") -> Row:
    return Row(style, _INDENT + fit_cells(text, max(0, room - len(_INDENT))) if text else _INDENT)


def _steps(nodes: Sequence[GraphNode], room: int) -> str:
    """`✓ fetch → × render → – publish`; the marks alone when the names do not fit. The arrow is the order of the list."""
    named = " · ".join(f"{_MARKS[node.state]} {node.name}" for node in nodes)
    return named if cell_width(named) <= room else fit_cells(" ".join(_MARKS[node.state] for node in nodes), room)
