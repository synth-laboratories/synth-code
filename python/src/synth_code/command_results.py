"""How a command run ended: its exit status and its time arrive on the command's own metric stream, not with its call."""

from __future__ import annotations

from collections.abc import Mapping

from .limits import LIMITS
from .renderer_events import EventKind

__all__ = ["CommandResults"]


class CommandResults:
    """The exit status and the run time of each command, by the effect that ran it."""

    def __init__(self) -> None:
        self.exits: dict[str, int] = {}
        self.durations_ms: dict[str, int] = {}
        self._streams: dict[str, str] = {}

    def observe(self, kind: object, data: Mapping) -> str | None:
        """Take one event; the effect whose exit status it brought."""
        if kind == EventKind.EFFECT_PROPOSED and data.get("action") == "command_run" and isinstance(
                operation := data.get("op_id"), str):
            self._streams[f"command-{operation[:LIMITS.command_stream_prefix_chars]}"] = data["effect"]
        elif kind == "glyph.event" and (effect := self._streams.get(data.get("source"))) is not None:
            name, last = (data.get("ids") or {}).get("name"), data["values"].get("last")
            if name == "duration_ms" and last is not None:
                self.durations_ms[effect] = int(last)
            elif name == "exit_status" and last:
                self.exits[effect] = int(last)
                return effect
        return None
