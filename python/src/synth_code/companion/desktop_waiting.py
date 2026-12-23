"""The owner's messages that wait for their turn, folded from the journal for the Mac thread.

A message is queued, then admitted to a turn. When the provider pauses before that turn has answered, the runtime
puts the message back in the queue, so `input.queued` can follow `input.admitted`; a later turn answers it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from typing import Any

__all__ = ["OwnerQueue", "mark_paused", "resumable", "waiting_rows"]

_TAKEN = frozenset({
    "input.admitted", "input.steered", "input.withdrawn", "input.not_delivered", "input.quarantined",
})
_FAILED, _PAUSED = "Failed", "Provider paused"
_NOTICE = "woken-"  # Starts the id of an input that a wake of the engine made: `WOKEN_INPUT_PREFIX` in src/wakes.rs.


class OwnerQueue:
    """Which messages of the owner wait, by the agent they are for."""

    def __init__(self, events: Iterable[Mapping[str, Any]] = ()) -> None:
        self._sent: dict[str, str] = {}
        self._queued: dict[str, str] = {}
        self._paused: set[str] = set()
        self.put_back: set[str] = set()
        """The turns that a pause ended and whose message went back to the queue."""
        for event in events:
            self.observe(event)

    def observe(self, event: Mapping[str, Any]) -> None:
        kind, data, turn = event["kind"], event["payload"], event.get("turn")
        if kind == "provider.paused" and turn:
            self._paused.add(turn)
        elif kind == "input.received":
            if data.get("from") == "owner" and data.get("delivery") != "turn_only":
                self._sent[data["id"]] = data["target"]
        elif kind == "input.queued":
            self._queued[data["id"]] = data["target"]
            if turn in self._paused:
                self.put_back.add(turn)
                # The engine's own notices to Core go back too. Any other is the owner's, also when its arrival was not read.
                if not data["id"].startswith(_NOTICE):
                    self._sent.setdefault(data["id"], data["target"])
        elif kind in _TAKEN:
            self._queued.pop(data.get("id"), None)

    def counts(self) -> dict[str, int]:
        return dict(Counter(target for identity, target in self._sent.items() if identity in self._queued))

    def holding(self) -> frozenset[str]:
        """The agents that something waits for: a message of the owner, or a notice of the engine that starts a turn."""
        return frozenset(self._queued.values())


def mark_paused(items: Iterable[dict[str, Any]], finished: Mapping[str, int], put_back: Collection[str]) -> None:
    """The row of a turn whose message waits names the pause. `finished` has the event that ended each turn.

    Under "Failed" the app offers the message for sending again, and then both would be answered.
    """
    rows = {finished[turn] for turn in put_back if turn in finished}
    for item in items:
        if item.get("seq") in rows and item["role"] == "activity":
            reason = item["text"].removeprefix(_FAILED).removeprefix(" · ")
            item["text"] = " · ".join(filter(None, (_PAUSED, reason)))


def waiting_rows(waiting: Mapping[str, int], active: Collection[str]) -> list[dict[str, Any]]:
    """The last row of a side agent's thread whose messages wait. Core's number stands beside its message field."""
    return [{"recipient": recipient, "role": "activity", "text": f"{count} queued"}
            for recipient, count in waiting.items() if recipient != "core" and recipient not in active]


def resumable(waiting: Collection[str], targets: Mapping[str, Mapping[str, Any]],
              pauses: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """The paused provider that holds what waits for each agent, by the agent. The owner may resume it there."""
    paused = {pause["provider"] for pause in pauses}
    held = {recipient: targets.get(recipient, {}).get("provider") for recipient in waiting}
    return {recipient: provider for recipient, provider in held.items() if provider in paused}
