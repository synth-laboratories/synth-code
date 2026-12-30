"""One card in the app's thread for each automation and check, at the place where it was made.

The row says which one it is and never how it stands: the app draws that from the list of automations, which every
frame carries, so a change of state moves nothing in the thread. A row whose automation is gone says so itself.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from ..automation_inline import Made, made_by_event
from ..automation_model import HistoryEvent
from ..automation_words import HISTORY_LABEL
from ..limits import LIMITS

__all__ = ("with_cards",)


def with_cards(items: Sequence[dict[str, Any]], events: Iterable[Mapping[str, Any]],
               projection: object) -> list[dict[str, Any]]:
    """ITEMS with the cards at their places. PROJECTION is the frame's list, or None when it could not be read.

    A card from before the first row is left out, for its place is not in this frame. The newest cards stay."""
    if not items:
        return []
    made = {made.seq: made for event in events if (made := made_by_event(event)) is not None}
    listed = _listed(projection)
    if listed is not None:
        made |= {row.seq: row for row in listed.values() if row.seq is not None}
    newest = sorted(at for at in made if at > items[0]["seq"])[-LIMITS.automation_cards_max:]
    placed = list(items)
    for at in newest:
        placed.insert(_place(placed, at), _card(made[at], listed))
    return placed


def _place(rows: Sequence[Mapping[str, Any]], seq: int) -> int:
    """Behind the last finished row that is older than SEQ, and below its group of steps, which can be closed."""
    older = (place for place in reversed(range(len(rows)))
             if rows[place]["seq"] <= seq and not (rows[place].get("live") or rows[place].get("streaming")))
    place = next(older, -1) + 1
    while 0 < place < len(rows) and (step := rows[place].get("step")) and (before := rows[place - 1].get("step")):
        if step["group"] != before["group"]:
            break
        place += 1
    return place


def _listed(projection: object) -> dict[str, Made] | None:
    """What stands in the list, by its id; None when the list was not read. An older runtime sends no SEQ."""
    if not isinstance(projection, Mapping):
        return None
    return {row["id"]: Made(detail["card"]["created_seq"], row["id"], row["label"])
            for detail in projection["automations"] for row in (detail["row"],)}


def _card(made: Made, listed: Mapping[str, Made] | None) -> dict[str, Any]:
    row = {"seq": made.seq, "turn": made.turn, "recipient": "core", "role": "activity", "text": made.label, "box": made.id}
    if listed is None:
        return row
    now = listed.get(made.id)
    # Its name may have been given again to a newer one, which has its own card.
    gone = now is None or now.seq not in (None, made.seq)
    return row | {"gone": HISTORY_LABEL[HistoryEvent.REMOVED]} if gone else row
