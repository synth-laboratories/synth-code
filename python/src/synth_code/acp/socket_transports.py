"""Input delivery and turn control as the workspace runtime's own commands and replies (SUB-603)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..blobs import read_blob
from ..client import Client, Rejected

__all__ = ["SocketControl", "SocketDelivery"]

# The runtime has no code for an input id it never recorded: it answers with its generic failure
# (src/input_queue.rs `require`, src/gateway.rs `response`). Taking any such failure as "not
# recorded" is safe, because the prompt is then submitted under the same id and the runtime
# answers an id it has with its first receipt.
_NOT_RECORDED = "command_failed"


@dataclass(frozen=True, slots=True)
class SocketDelivery:
    client: Client

    def submit_input(
        self,
        request_id: int,
        *,
        operation: str,
        target: str,
        text: str,
        expected_turn_id: str | None = None,
        target_revision: str | None = None,
    ) -> Mapping[str, Any]:
        del request_id, target_revision
        fence = {} if expected_turn_id is None else {"expected_turn_id": expected_turn_id}
        return self.client.send(
            "submit_input", id=operation, target=target, parts=[{"type": "text", "text": text}], **fence
        )

    def get_input(self, request_id: int, *, operation: str) -> Mapping[str, Any] | None:
        """The receipt with the text it was recorded for, or None when there is none."""
        del request_id
        try:
            receipt = self.client.send("get_input", id=operation)
        except Rejected as error:
            if error.fault is None or error.fault["code"] != _NOT_RECORDED:
                raise
            return None
        recorded = self.client.event(receipt["message_seq"])["payload"]["parts"]
        return {**receipt, "text": "\n".join(self._part_text(part) for part in recorded)}

    def _part_text(self, part: Mapping[str, Any]) -> str:
        return part["text"] if part["type"] == "text" else read_blob(self.client, part).decode()

    def get_input_result(self, request_id: int, *, operation: str) -> Mapping[str, Any]:
        """The receipt, with the outcome named: the runtime leaves it out of a completed turn."""
        del request_id
        receipt = self.client.send("get_input_result", id=operation)
        result = receipt["result"]
        if result is None or "outcome" in result:
            return receipt
        return {**receipt, "result": {**result, "outcome": "answered" if result["messages"] else "quiet"}}

    def withdraw_input(self, request_id: int, *, operation: str) -> Mapping[str, Any]:
        del request_id
        return self.client.send("withdraw_input", id=operation)


@dataclass(frozen=True, slots=True)
class SocketControl:
    client: Client

    def cancel_turn(self, *, turn_id: str) -> Mapping[str, Any]:
        return self.client.send("cancel", id=turn_id)

    def steer_turn(
        self, *, turn_id: str, expected_turn_id: str, operation: str, text: str
    ) -> Mapping[str, Any]:
        del expected_turn_id  # `steer` names the turn itself and refuses when it is not running.
        return self.client.send("steer", id=turn_id, operation=operation, message=text)

    def queue_input(
        self, *, target: str, operation: str, text: str, expected_turn_id: str | None = None
    ) -> Mapping[str, Any]:
        return SocketDelivery(self.client).submit_input(
            0, operation=operation, target=target, text=text, expected_turn_id=expected_turn_id
        )
