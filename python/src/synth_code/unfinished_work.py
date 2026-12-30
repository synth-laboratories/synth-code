"""What the owner does about an agent's unfinished work: the terminal and the Mac app do the same.

Resume its paused provider and its blocked checks, or send a message again that was lost, or whose answer was.
"""

from __future__ import annotations

from collections.abc import Iterable

from .client import Rejected

__all__ = ["resend", "resume_work", "send_again"]


def resume_work(client, providers: Iterable[str]) -> int:
    """End these pauses, then put back every check that was not run: one press does both. How many checks came back."""
    for provider in providers:
        client.send("resume_provider", provider=provider)
    # None may be held; then this changes nothing.
    return client.send("resume")["resumed"]


def _answer_lost(client, asked: str) -> bool:
    """The turn of this input failed on the way to an answer. The runtime has used up its own repeats."""
    match client.send("get_input_result", id=asked):
        case {"result": {"fault": {"code": str(code)}}}:
            from .turn_failure import fault_may_pass

            return fault_may_pass(code)
    return False


def send_again(client, lost: str, operation: str) -> None:
    """Send a lost message again, to the agent it was for."""
    resend(client, client.send("get_input", id=lost)["target"], lost, operation)


def resend(client, role: str, lost: str, operation: str) -> None:
    """Send the same parts as a new input. `operation` keeps a repeated request from sending twice."""
    try:
        receipt = client.send("get_input", id=lost)
        received = client.event(receipt["message_seq"])
    except (Rejected, ValueError) as error:
        raise ValueError("message_unavailable") from error
    if receipt["target"] != role or not (receipt["status"] == "not_delivered" or _answer_lost(client, lost)):
        raise ValueError("message_changed")
    match received:
        case {"kind": "input.received", "payload": {"id": str(found), "from": "owner", "parts": list(parts)}} if (
                found == lost):
            sent = client.send("submit_input", id=operation, target=role, parts=parts)
        case {"kind": "input.received", "payload": {"id": str(found)}} if found == lost:
            raise ValueError("message_not_yours")
        case _:
            raise ValueError("message_unavailable")
    if sent["id"] != operation or sent["target"] != role:
        raise ValueError("delivery_unconfirmed")
