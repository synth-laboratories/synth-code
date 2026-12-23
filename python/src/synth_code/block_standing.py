"""The one state the runtime decides for a panel, beside the panel's rows in the published document.

`src/surface/panel_standing.rs` decides it from the turn that wrote the rows. Nothing here makes a panel more
current than the runtime said.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from .agent_labels import ago_label
from .block_store import PLUGIN_VIEW
from .client import Client
from .source_standing import Standing

__all__ = ["BLOCK_STANDING", "BlockState", "Standing", "decorate"]

COMMAND: Final = "panels.standing"
# Beside `block`, not inside it: `synth.block.v1` refuses a field it does not know.
BLOCK_STANDING: Final = "block_standing"
# The Mac app has the same words (macos/SideAngel/BlockStanding.swift).
_WORDS: Final = {Standing.LIVE: "Running", Standing.FINISHED: "Finished", Standing.STALE: "Stale",
                 Standing.UNAVAILABLE: "Unavailable"}


@dataclass(frozen=True, slots=True)
class BlockState:
    standing: Standing
    recorded_at: datetime | None = None

    def to_json(self) -> dict[str, object]:
        at = None if self.recorded_at is None else self.recorded_at.isoformat().replace("+00:00", "Z")
        return {"standing": self.standing.value, "recorded_at": at}

    @classmethod
    def decode(cls, raw: object) -> BlockState:
        match raw:
            case {"standing": str(standing), "recorded_at": None, **rest} if not rest:
                return cls(Standing(standing))
            case {"standing": str(standing), "recorded_at": str(at), **rest} if not rest and at.endswith("Z"):
                return cls(Standing(standing), datetime.fromisoformat(at))
        raise ValueError("block_standing_malformed")

    def text(self, now: datetime) -> str:
        """The state in words, and how long ago the rows were written."""
        label = _WORDS[self.standing]
        if self.recorded_at is None or self.standing in (Standing.LIVE, Standing.UNAVAILABLE):
            return label
        return f"{label} · {ago_label(self.recorded_at, now)}"


def _decode(raw: object, run: str) -> dict[str, BlockState]:
    match raw:
        case {"run": str(named), "panels": list(panels), **rest} if not rest and named == run:
            states: dict[str, BlockState] = {}
            for panel in panels:
                match panel:
                    case {"id": str(name), **state} if name not in states:
                        states[name] = BlockState.decode(state)
                    case _:
                        raise ValueError("block_standing_malformed")
            return states
    raise ValueError("block_standing_malformed")


def decorate(client: Client | None, projection: Mapping[str, object], *, prefix: str = "swift-") -> None:
    """Put the runtime's state beside every block of the document that all surfaces draw.

    A reader with no runtime passes None.
    """
    payloads = {window["surface_id"].removeprefix(prefix): window["content"]["payload"]
                for window in projection.get("windows", ()) if "block" in window["content"]["payload"]}
    # No turn writes a plugin's view: its rows are the answer of a read that ended, or there is none.
    for name in [name for name, payload in payloads.items() if payload.get("managed_by") == PLUGIN_VIEW]:
        payload = payloads.pop(name)
        payload[BLOCK_STANDING] = BlockState(
            Standing.FINISHED if payload["filled"] else Standing.UNAVAILABLE).to_json()
    if not payloads:
        return
    # Nothing is live when the runtime cannot be asked. The rows are the last ones it kept.
    states: Mapping[str, BlockState] = {}
    missing = BlockState(Standing.STALE)
    if client is not None:
        try:
            states = _decode(client.send(COMMAND), client.run)
            missing = BlockState(Standing.UNAVAILABLE)
        except (OSError, EOFError, ValueError):
            pass
    for name, payload in payloads.items():
        payload[BLOCK_STANDING] = states.get(name, missing).to_json()
