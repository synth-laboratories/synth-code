"""One prompt's turn as the runtime publishes it: its events, its text and its approvals (SUB-603)."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Mapping
from queue import SimpleQueue
from typing import Any

from ..client import Client
from ..history_wire import message_text
from ..structured_approvals import ApprovalPreview
from .host_questions import DecidedElsewhere
from .protocol import AcpErrorCode, AcpProtocolError

__all__ = ["PromptStream", "SentText", "with_text"]

_TEXT_EVENTS = frozenset({"message.completed", "reasoning.summary"})
_DECIDING_EVENTS = frozenset({"effect.approved", "effect.denied", "effect.deferred", "effect.superseded", "effect.invalidated"})
_UNDELIVERED = frozenset({"input.withdrawn", "input.not_delivered", "input.quarantined"})


def with_text(client: Client, event: Mapping[str, Any]) -> Mapping[str, Any]:
    """EVENT with its text inline; the journal keeps long text by reference."""
    payload = event["payload"]
    if event["kind"] not in _TEXT_EVENTS or payload.get("text_ref") is None:
        return event
    return {**event, "payload": {**payload, "text": message_text(client, payload)}}


class SentText:
    """What the host already has of each message, so live chunks and the durable text never repeat."""

    def __init__(self) -> None:
        self._sent: dict[str, str] = {}

    def live(self, stream: str, offset: int, text: str) -> bool:
        """Whether this chunk continues what was sent. One after a gap waits for the durable text."""
        sent = self._sent.get(stream, "")
        if offset != len(sent.encode()):
            return False
        self._sent[stream] = sent + text
        return True

    def missing(self, stream: str, text: str) -> str:
        """The part of the finished text the host has not been sent."""
        sent = self._sent.get(stream, "")
        self._sent[stream] = text
        return text.removeprefix(sent)


class PromptStream:
    """Follow one submitted prompt from its receipt to the end of its turn.

    The journal is read from the prompt's own message, so a second connection sees the same turn.
    Other agents' turns, and turns other clients started, stay out of the host's conversation.
    """

    def __init__(
        self, client: Client, operation: str, *, card: Callable[[str], ApprovalPreview | None]
    ) -> None:
        self._client = client
        self._operation = operation
        self._card = card
        self._frames: SimpleQueue[Mapping[str, Any] | None] = SimpleQueue()
        self._lock = threading.Lock()
        self._waiting: dict[str, DecidedElsewhere] = {}
        self._text = SentText()
        self._turn: str | None = None
        self._nodes: set[str] = set()
        self._shown: set[str] = set()

    def close(self) -> None:
        self._client.close()
        self._frames.put(None)

    def __iter__(self) -> Iterator[Mapping[str, Any]]:
        receipt = self._client.send("get_input", id=self._operation)
        ready = threading.Event()

        def collect() -> None:
            ready.wait()
            for frame in subscription.drain():
                self._notice_decision(frame)
                self._frames.put(frame)

        subscription = self._client.subscribe(after=receipt["message_seq"] - 1, wake=collect)
        ready.set()
        answering = receipt.get("turn")
        reserved: Mapping[str, Any] | None = None
        while (frame := self._frames.get()) is not None:
            match frame["type"]:
                case "refused":
                    raise frame["error"]
                case "disconnected" if isinstance(frame["error"], (FileNotFoundError, ConnectionRefusedError)):
                    raise AcpProtocolError(
                        AcpErrorCode.DELIVERY_IN_DOUBT,
                        "runtime_stopped",
                        "The workspace runtime stopped during this prompt; resume the session to read its outcome",
                        data={"operation": self._operation, "turnId": self._turn, "cause": str(frame["error"])},
                    )
                case "live":
                    yield from self._live(frame["frame"])
                case "event":
                    event = frame["event"]
                    if self._turn is None and event["kind"] == "turn.reserved":
                        # Reserved one row before the admission that says whose turn it is.
                        reserved = event
                        continue
                    if not self._belongs(event):
                        continue
                    if event["kind"] in {"input.admitted", "input.steered"}:
                        self._turn = event["payload"]["turn"]
                        if reserved is not None and reserved["turn"] == self._turn:
                            yield {"type": "event", "event": reserved}
                    if event["kind"] == "turn.finished" and answering not in (None, self._turn):
                        # A provider pause ended this turn; the runtime names the later one that has the prompt.
                        self._turn = None
                        continue
                    yield from self._event(with_text(self._client, event))
                    if event["kind"] in _UNDELIVERED or event["kind"] == "turn.finished":
                        return

    def _belongs(self, event: Mapping[str, Any]) -> bool:
        kind, payload = event["kind"], event["payload"]
        if kind.startswith("input."):
            return payload.get("id") == self._operation
        ours = self._turn is not None and event.get("turn") == self._turn
        if kind in _DECIDING_EVENTS:
            return payload["effect"] in self._shown
        if kind == "node.opened" and ours:
            self._nodes.add(payload["node"])
        return ours or (kind.startswith("node.") and payload.get("node") in self._nodes)

    def _live(self, frame: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
        if self._turn is None or frame.get("turn") != self._turn:
            return
        stream = {"message.delta": "message_id", "reasoning.delta": "item"}.get(frame["kind"])
        if stream is None or self._text.live(frame[stream], frame["offset"], frame["text"]):
            yield {"type": "live", "frame": frame}

    def _event(self, event: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
        kind, payload = event["kind"], event["payload"]
        if kind in _TEXT_EVENTS:
            message = kind == "message.completed"
            key = payload["message_id" if message else "item"]
            if tail := self._text.missing(key, payload["text"]):
                yield {
                    "type": "live",
                    "frame": {
                        "kind": "message.delta" if message else "reasoning.delta",
                        "message_id" if message else "item": key,
                        "turn": self._turn,
                        "offset": len(payload["text"].encode()) - len(tail.encode()),
                        "text": tail,
                    },
                }
        if kind in _DECIDING_EVENTS:
            self._shown.discard(payload["effect"])
            yield {"type": "decision", "effect": payload["effect"], "approved": kind == "effect.approved"}
            return
        yield {"type": "event", "event": event}
        if kind == "tool.approval_pending":
            effect = payload["effect_id"]
            self._shown.add(effect)
            with self._lock:
                decided = self._waiting[effect] = DecidedElsewhere()
            preview = self._card(effect)
            if preview is not None:
                yield {"type": "approval", "preview": preview, "decided": decided}
            with self._lock:
                self._waiting.pop(effect, None)

    def _notice_decision(self, frame: Mapping[str, Any]) -> None:
        if frame["type"] != "event" or frame["event"]["kind"] not in _DECIDING_EVENTS:
            return
        with self._lock:
            decided = self._waiting.get(frame["event"]["payload"]["effect"])
        if decided is not None:
            decided.settle()
