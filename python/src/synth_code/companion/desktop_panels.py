"""One row in the app's thread for each panel that is there, as the terminal has one (`panel_rows`)."""

from __future__ import annotations

from collections.abc import Mapping

from ..block_store import surface_id
from ..blocks import BlockId
from ..panel_rows import PanelKey, PanelRows, Place, panel_change

__all__ = ("PanelItems",)


class PanelItems:
    """Keeps the rows of panels in ITEMS, the thread that is being made."""

    def __init__(self, items: list[dict]) -> None:
        self._items = items
        self._rows = PanelRows()
        self._shown: dict[PanelKey, dict] = {}

    def observe(self, event: Mapping, *, core: bool) -> None:
        change = panel_change(event["payload"])
        if change is None:
            return
        turn, key = event.get("turn"), change.written
        if key is not None and self._rows.place(key, turn, core=core) is Place.HERE:
            self._drop(key)
            self._rows.blocks[key] = event["seq"]
            self._shown[key] = {"seq": event["seq"], "turn": turn, "recipient": "core", "role": "activity", "text": "",
                                "panel": surface_id(BlockId(key.panel))}
            self._items.append(self._shown[key])
        for panel, item in list(self._shown.items()):
            if (title := change.titles.get(panel)) is None:
                self._drop(panel)
            else:
                item["text"] = f"Panel · {title}"

    def _drop(self, key: PanelKey) -> None:
        self._rows.blocks.pop(key, None)
        if (item := self._shown.pop(key, None)) is not None:
            self._items.remove(item)
