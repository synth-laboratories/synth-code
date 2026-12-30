"""One task for a Codex app server: JSON lines in and out (SUB-1537).

Shapes: `codex app-server generate-ts`, 0.177.4. What comes back was written in a box and is not trusted.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import BinaryIO, Final

from .limits import LIMITS

__all__ = ("Said", "TalkFailed", "talk")

_NOT_HERE: Final = -32601  # JSON-RPC: no such method


class TalkFailed(Exception):
    """Codex did not do the task. The message is for the person."""


@dataclass(frozen=True, slots=True)
class Said:
    """The last answer. FAULT is why Codex stopped before its end."""

    text: str
    fault: str | None = None


def talk(send: Callable[[bytes], None], lines: BinaryIO, folder: str, task: str) -> Said:
    """Give Codex TASK in FOLDER and wait for its end. Raises TalkFailed."""

    def ask(number: int, method: str, **params: object) -> dict:
        _send(send, id=number, method=method, params=params)
        while True:
            message = _next(send, lines)
            if message.get("id") == number and "method" not in message:
                if not isinstance(result := message.get("result"), dict):
                    raise TalkFailed(f"Codex refused {method} · it said: {_words(message.get('error'))}")
                return result

    ask(1, "initialize", clientInfo={"name": "synth-code", "version": "1"})
    _send(send, method="initialized")
    thread = ask(2, "thread/start", cwd=folder).get("thread")
    if not isinstance(thread, dict):
        raise TalkFailed("Codex started no thread")
    ask(3, "turn/start", threadId=thread.get("id"), input=[{"type": "text", "text": task, "text_elements": []}])
    said = ""
    while True:
        message = _next(send, lines)
        params = message.get("params")
        if not isinstance(params, dict) or params.get("threadId") != thread.get("id"):
            continue
        item, turn = params.get("item"), params.get("turn")
        if message.get("method") == "item/completed" and isinstance(item, dict) and item.get("type") == "agentMessage":
            said = str(item.get("text"))[: LIMITS.outside_agent_said_chars]
        if message.get("method") == "turn/completed" and isinstance(turn, dict):
            return Said(said, None if turn.get("status") == "completed" else f"it said: {_words(turn.get('error'))}")


def _send(send: Callable[[bytes], None], **message: object) -> None:
    send(json.dumps(message).encode() + b"\n")


def _next(send: Callable[[bytes], None], lines: BinaryIO) -> dict:
    """The next message. What Codex asks of its client is refused: nothing here can give more than the box has."""
    while True:
        line = lines.readline(LIMITS.outside_agent_line_bytes_max + 1)
        if not line.endswith(b"\n"):
            raise TalkFailed("Codex said too much at once" if len(line) > LIMITS.outside_agent_line_bytes_max else "Codex ended early")
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            continue  # Codex can print a warning between messages.
        if not isinstance(message, dict):
            continue
        if "method" in message and "id" in message:
            _send(send, id=message["id"], error={"code": _NOT_HERE, "message": "not available in this box"})
            continue
        return message


def _words(error: object) -> str:
    text = error.get("message") if isinstance(error, dict) else None
    return " ".join(str(text or "it gave no reason").split())[: LIMITS.box_cause_chars]
