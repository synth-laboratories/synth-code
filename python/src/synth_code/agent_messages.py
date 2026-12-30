"""Messages a person sends to an agent while it works, and how far each one got.

The runtime owns the queue: a message is one owner steer of the agent's own turn. The terminal's
agent view and the Mac bridge read its journal events here, so both show the same words.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace

from .history_wire import OwnerSteerStatus, input_text, owner_steer_record
from .turn_phase import owner_steering

__all__ = ["MESSAGE_LABELS", "AgentMessage", "AgentMessages", "receipt_status", "steering_line"]

MESSAGE_LABELS = {
    OwnerSteerStatus.PENDING: "Waiting",
    # In a request the provider has not answered yet: nothing shows that the agent read it.
    OwnerSteerStatus.CLAIMED: "Waiting",
    OwnerSteerStatus.DELIVERED: "Read",
    OwnerSteerStatus.NOT_DELIVERED: "Not delivered · it had finished",
    OwnerSteerStatus.REJECTED: "Rejected",
    OwnerSteerStatus.WITHDRAWN: "Not delivered · it was stopped",
    OwnerSteerStatus.UNKNOWN: "Delivery unknown",
}


def steering_line(status: OwnerSteerStatus) -> str:
    """How far a `/steer` message got: `Steering · Read`."""
    return f"Steering · {MESSAGE_LABELS[status]}"


def receipt_status(outcome: object) -> OwnerSteerStatus:
    """The end an older runtime names in its receipt; one this version does not know is no delivery."""
    known = {status.value: status for status in OwnerSteerStatus}
    return known.get(outcome, OwnerSteerStatus.UNKNOWN) if isinstance(outcome, str) else OwnerSteerStatus.UNKNOWN


@dataclass(frozen=True, slots=True)
class AgentMessage:
    agent: str
    turn: str
    operation: str
    text: str
    status: OwnerSteerStatus = OwnerSteerStatus.PENDING

    @property
    def label(self) -> str:
        return MESSAGE_LABELS[self.status]


class AgentMessages:
    """Every agent but Core, whose messages are rows of the conversation.

    The runtime bounds the messages of one turn. A new turn of an agent drops the ones before it.
    """

    def __init__(self) -> None:
        self._readers: set[str] = set()
        self._messages: dict[tuple[str, str], AgentMessage] = {}

    def observe(self, event: Mapping) -> None:
        kind, data, turn = event["kind"], event["payload"], event.get("turn")
        if kind == "turn.reserved":
            self._reserved(turn or data["id"], data)
        elif kind in {"turn.finished", "turn.cancel_requested"}:
            self._readers.discard(turn)
        elif (record := owner_steer_record(event)) is not None:
            key = record.turn, record.operation
            if kind == "input.received" and data.get("target", "core") != "core":
                # A history page keeps the words in the display block of its row.
                change = event.get("history_change")
                block = change["upsert"] if change and change["upsert"] else data
                self._messages[key] = AgentMessage(data["target"], *key, input_text(block["parts"]))
            elif (held := self._messages.get(key)) is not None:
                self._messages[key] = replace(held, status=record.status)

    def _reserved(self, turn: str, data: Mapping) -> None:
        role = data["role"]
        self._messages = {key: held for key, held in self._messages.items() if held.agent != role or key[0] == turn}
        if owner_steering(data) is not None:
            self._readers.add(turn)

    def reads(self, turn: str | None) -> bool:
        """Whether a message sent now reaches this turn: it runs and the runtime offered it."""
        return turn in self._readers

    def of(self, agent: str) -> tuple[AgentMessage, ...]:
        """The agent's messages in the order the runtime took them."""
        return tuple(held for held in self._messages.values() if held.agent == agent)
