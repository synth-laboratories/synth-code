"""Copy only owner-selected transcript rows or the latest complete final reply."""

from __future__ import annotations

import base64
import subprocess
import sys
from dataclasses import dataclass

from .history_wire import message_text

__all__ = ["TranscriptSelection", "copy_last_reply", "copy_text"]


@dataclass(slots=True)
class TranscriptSelection:
    """A range within the current painted transcript page."""

    frame: tuple[int, int] | None = None
    anchor: int = 0
    end: int = 0
    rows: tuple[str, ...] = ()

    def clear(self) -> None:
        self.frame = None
        self.rows = ()

    def move(self, body: list, step: int, frame: tuple[int, int]) -> None:
        if not body:
            self.clear()
            return
        if self.frame != frame:
            self.frame = frame
            self.anchor = self.end = len(body) - 1 if step < 0 else 0
        else:
            self.end = min(len(body) - 1, max(0, self.end + step))
        self.rows = self._rows(body)

    def paint(self, body: list, frame: tuple[int, int]) -> None:
        if self.frame != frame or self.rows != self._rows(body):
            self.clear()
            return
        for index in self._indices():
            body[index] = ("selection", body[index][1])

    def _indices(self) -> range:
        return range(min(self.anchor, self.end), max(self.anchor, self.end) + 1)

    def _rows(self, body: list) -> tuple[str, ...]:
        region = self._indices()
        return tuple(
            text if isinstance(text, str) else "".join(segment.text for segment in text)
            for _, text in body[region.start : region.stop]
        )


def copy_text(text: str, *, label: str) -> str:
    """Send one explicit clipboard operation for the active terminal."""
    data = text.encode("utf-8")
    try:
        if sys.platform == "darwin":
            subprocess.run(["/usr/bin/pbcopy"], input=data, timeout=2, check=True)
            return f"{label} copied"
        if not sys.stdout.isatty():
            return "Clipboard unavailable"
        sys.stdout.buffer.write(b"\x1b]52;c;" + base64.b64encode(data) + b"\x07")
        sys.stdout.buffer.flush()
        return "Clipboard requested"
    except (OSError, subprocess.SubprocessError) as error:
        return f"Clipboard unavailable · {error}"


def copy_last_reply(timeline, client) -> str:
    for event in reversed(timeline):
        if event["kind"] != "message.completed":
            continue
        change = event.get("history_change")
        payload = change["upsert"] if change and change["upsert"] is not None else event["payload"]
        if payload.get("phase") != "final" or payload.get("stream_final") is False:
            continue
        if not payload.get("text") and payload.get("text_ref") is None:
            continue
        try:
            text = message_text(client, payload)
        except (OSError, ValueError) as error:
            return f"Reply unavailable · {error}"
        return copy_text(text, label="Reply")
    return "No completed reply"
