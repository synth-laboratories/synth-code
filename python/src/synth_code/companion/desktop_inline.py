"""The live views of the conversation on the desktop wire: each on the row of the call that made it."""
from __future__ import annotations

from collections.abc import Collection, Mapping, MutableMapping, Sequence
from typing import Any, TypeVar

from ..client import Client
from ..inline_views import StepKey, read_views, show_view
from ..limits import LIMITS

__all__ = ["attach_views", "show", "stand_on"]

Item = MutableMapping[str, Any]
Thing = TypeVar("Thing")


def attach_views(client: Client, items: list[Item], calls: Mapping[StepKey, Item], live: Collection[Item]) -> None:
    """Put `inline` on the rows of CALLS that are among ITEMS. A call that runs has no row but the turn's LIVE one.

    ITEMS hold the steps of the newest events alone. A view whose step is older gets a row of its own at the same place.
    """
    if not items or not (placed := read_views(client)):
        return
    rows = stand_on(items, {key: [(view.seq, view) for view in views] for key, views in placed.items()}, calls, live)
    lines = sum(len(view.series) for _, view in rows)
    each = max(2, LIMITS.desktop_inline_points_max // max(1, lines))
    for row, view in rows:
        row.setdefault("inline", []).append(view.to_wire(each))


def stand_on(items: list[Item], placed: Mapping[StepKey, Sequence[tuple[int | None, Thing]]], calls: Mapping[StepKey, Item],
             live: Collection[Item]) -> list[tuple[Item, Thing]]:
    """The row among ITEMS where each thing of PLACED stands. One whose step is older than ITEMS gets a row of its own."""
    shown = {id(item) for item in items}
    running = {row["turn"]: row for row in live}
    rows: list[tuple[Item, Thing]] = []
    for key, things in placed.items():
        row = calls.get(key)
        if row is not None and id(row) not in shown:
            row = running.get(key[0])
        seq = things[0][0]
        if row is None and (at := _place(items, seq)) is not None:
            row = {"role": "activity", "recipient": "core", "text": "", "seq": seq, "turn": key[0]}
            items.insert(at, row)
        if row is not None:
            rows += [(row, thing) for _, thing in things]
    return rows


def _place(items: Sequence[Item], seq: int | None) -> int | None:
    """Where a row of SEQ goes among ITEMS; None when the conversation there begins later."""
    if seq is None or not isinstance(first := items[0].get("seq"), int) or seq < first:
        return None
    return next((at for at, item in enumerate(items) if isinstance(held := item.get("seq"), int) and held > seq), len(items))


def show(client: Client, args: Mapping[str, object]) -> dict[str, object]:
    match args:
        case {"epoch": _, **rest} if not rest:
            # The app asks again for the views that run on its screen.
            views = [view for held in (read_views(client) or {}).values() for view in held]
            each = max(2, LIMITS.desktop_inline_points_max // max(1, sum(len(view.series) for view in views)))
            return {"views": [view.to_wire(each) for view in views]}
        case {"epoch": _, "view": str(view), "shown": bool(shown), **rest} if not rest:
            show_view(client, view, shown)
            return {"view": view, "shown": shown}
    raise ValueError("invalid_arguments")
