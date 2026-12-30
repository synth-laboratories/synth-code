"""The owner's messages that wait for their turn, folded from the journal for the Mac thread.

A message is queued, then admitted to a turn. When the provider pauses before that turn has answered, the runtime
puts the message back in the queue, so `input.queued` can follow `input.admitted`; a later turn answers it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from typing import Any

from ..agent_incidents import pause_incident, resumable_providers

__all__ = ["OwnerQueue", "held_back", "held_by", "mark_paused", "name_holds", "resumable", "waiting_rows"]

_TAKEN = frozenset({
    "input.admitted", "input.steered", "input.withdrawn", "input.not_delivered", "input.quarantined",
})
_GIVEN = frozenset({"input.admitted", "input.steered"})
_FAILED, _PAUSED = "Failed", "Provider paused"
_NOTICE = "woken-"  # Starts the id of an input that a wake of the engine made: `WOKEN_INPUT_PREFIX` in src/wakes.rs.


class OwnerQueue:
    """Which messages of the owner wait, by the agent they are for."""

    def __init__(self, events: Iterable[Mapping[str, Any]] = ()) -> None:
        self._sent: dict[str, str] = {}
        self._queued: dict[str, str] = {}
        self._unread: dict[str, str] = {}
        """Received, and not yet seen in the queue or in a turn."""
        self._paused: set[str] = set()
        self.put_back: set[str] = set()
        """The turns that a pause ended and whose message went back to the queue."""
        self.put_back_inputs: set[str] = set()
        """The owner input ids that a pause put back into the queue after admission."""
        self.withdrawn: dict[str, int] = {}
        """The owner's messages that were taken out of the queue, with the event that did it."""
        self.waited: set[str] = set()
        """The messages that stood in the queue, now or before."""
        self.taken_at: dict[str, int] = {}
        """The event with which an agent first got the message."""
        for event in events:
            self.observe(event)

    def observe(self, event: Mapping[str, Any]) -> None:
        kind, data, turn = event["kind"], event["payload"], event.get("turn")
        if kind == "provider.paused" and turn:
            self._paused.add(turn)
        elif kind == "input.received":
            if data.get("from") == "owner" and data.get("delivery") != "turn_only":
                self._sent[data["id"]] = self._unread[data["id"]] = data["target"]
        elif kind == "input.queued":
            self._queued[data["id"]] = data["target"]
            self.waited.add(data["id"])
            self._unread.pop(data["id"], None)
            if turn in self._paused:
                self.put_back.add(turn)
                # The engine's own notices to Core go back too. Any other is the owner's, also when its arrival was not read.
                if not data["id"].startswith(_NOTICE):
                    self.put_back_inputs.add(data["id"])
                    self._sent.setdefault(data["id"], data["target"])
                    self.taken_at.setdefault(data["id"], 0)
        elif kind in _TAKEN:
            self._queued.pop(data.get("id"), None)
            self._unread.pop(data.get("id"), None)
            if kind == "input.withdrawn" and data["id"] in self.waited and data["id"] in self._sent:
                self.withdrawn[data["id"]] = event["seq"]
            elif kind in _GIVEN:
                self.taken_at.setdefault(data["id"], event["seq"])
        elif kind == "turn.reserved":
            self._unread = {identity: target for identity, target in self._unread.items() if target != data.get("role")}

    def counts(self) -> dict[str, int]:
        return dict(Counter(target for identity, target in self._sent.items() if identity in self._queued))

    def waiting(self, target: str) -> frozenset[str]:
        """The owner's messages to TARGET that stand in the queue now."""
        return frozenset(identity for identity, agent in self._sent.items() if agent == target and identity in self._queued)

    def starting(self) -> frozenset[str]:
        """The agents that have a message of the owner and no turn for it yet."""
        return frozenset(self._unread.values()) | frozenset(self.counts())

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
    paused = resumable_providers(pauses)
    held = {recipient: targets.get(recipient, {}).get("provider") for recipient in waiting}
    return {recipient: provider for recipient, provider in held.items() if provider in paused}


def held_back(recipients: Iterable[str], targets: Mapping[str, Mapping[str, Any]],
              pauses: Collection[Mapping[str, Any]]) -> frozenset[str]:
    """The agents that a pause of their own provider holds, or any pause where the provider is not known."""
    paused = {pause["provider"] for pause in pauses}
    providers = {recipient: targets.get(recipient, {}).get("provider") for recipient in recipients}
    return frozenset(recipient for recipient, provider in providers.items()
                     if paused and (provider is None or provider in paused))


def held_by(waiting: Collection[str], targets: Mapping[str, Mapping[str, Any]],
            pauses: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, str]]:
    """What holds the messages of each agent, in the words and with the recovery of a side agent's row."""
    paused = {row["provider"]: pause_incident(row["provider"], row["seq"], row.get("reason")) for row in pauses}
    held = {recipient: targets.get(recipient, {}).get("provider") for recipient in waiting}
    return {recipient: paused[provider].wire(provider) for recipient, provider in held.items() if provider in paused}


def name_holds(agents: Iterable[dict[str, Any]], held: Mapping[str, Mapping[str, str]]) -> None:
    """The row of an agent whose message waits names what holds it, also when the agent never ran or is switched off."""
    for row in agents:
        if row["id"] in held and "incident" not in row.get("progress", {}):
            row["progress"] = {**row.get("progress", {}), **held[row["id"]]}
