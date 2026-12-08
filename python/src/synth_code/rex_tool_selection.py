"""Use the scoped Rex listener to select an OSC 8 tool row."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import time
from pathlib import Path
from typing import TextIO
from uuid import uuid4

from .limits import LIMITS
from .rex_lua import RexLuaRefused
from .tool_follow import ToolKey
from .view import fit_cells, sanitize_text

__all__ = ["RexToolSelection", "stage_tool_click"]

_SCHEME = "synth://tool/"
_TOKEN = re.compile(r"[0-9a-f]{32}")
_BLOCK = re.compile(r"block:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_EXPIRY_SECONDS = LIMITS.rex_tool_selection_expiry_seconds
_POLL_SECONDS = LIMITS.rex_tool_selection_poll_seconds


def _mailbox(root: Path, block: str) -> Path:
    return root / (hashlib.sha256(block.encode()).hexdigest() + ".tool-click")


def stage_tool_click(path: Path, block: str, binding: dict, request: dict) -> dict:
    if (
        request.keys() != {"action", "token", "url"}
        or request["token"] != binding["token"]
    ):
        raise RexLuaRefused(
            "stale_listener", "tool_click", "Invalid scoped Rex listener request"
        )
    url = request["url"]
    token = (
        url.removeprefix(_SCHEME)
        if isinstance(url, str) and url.startswith(_SCHEME)
        else ""
    )
    if not _TOKEN.fullmatch(token):
        raise RexLuaRefused("malformed_tool_uri", "tool_click", "Invalid tool row link")
    mailbox = _mailbox(path.parent, block)
    with tempfile.NamedTemporaryFile(dir=mailbox.parent, delete=False) as stage:
        try:
            stage.write(f"{token} {uuid4().hex} {time.time()}".encode("ascii"))
            stage.flush()
            os.replace(stage.name, mailbox)
        finally:
            Path(stage.name).unlink(missing_ok=True)
    return {"selected": "pending"}


class RexToolSelection:
    def __init__(self, stream: TextIO, directory: Path, block: str) -> None:
        self.stream = stream
        self.block = block
        self.mailbox = _mailbox(directory, block)
        self.tokens: dict[str, ToolKey] = {}
        self._nonce = uuid4().hex
        self._last_click = ""
        self._last_rows: dict[int, tuple[int, str, str, bool]] = {}
        self._poll_at = 0.0

    @classmethod
    def connect(cls, stream: TextIO) -> RexToolSelection | None:
        from .rex_lua import _bindings

        block = os.environ.get("REX_BLOCK", "")
        if not _BLOCK.fullmatch(block):
            return None
        return cls(stream, _bindings(), block)

    def timeout_ms(self, now: float) -> int | None:
        if not self.tokens:
            return None
        return max(0, round((self._poll_at - now) * 1000))

    def selection(self, now: float) -> ToolKey | None:
        if not self.tokens or now < self._poll_at:
            return None
        self._poll_at = now + _POLL_SECONDS
        try:
            descriptor = os.open(
                self.mailbox, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
            )
        except FileNotFoundError:
            return None
        with os.fdopen(descriptor, "rb") as mailbox:
            values = mailbox.read(128).split()
        if len(values) != 3:
            return None
        token, serial, when = (value.decode("ascii", "replace") for value in values)
        if (
            not (_TOKEN.fullmatch(token) and _TOKEN.fullmatch(serial))
            or serial == self._last_click
        ):
            return None
        self._last_click = serial
        try:
            age = time.time() - float(when)
        except ValueError:
            return None
        return self.tokens.get(token) if 0 <= age <= _EXPIRY_SECONDS else None

    def paint(self, body, visible, *, skipped, top, left, width, force, repainted=()) -> None:
        current = {}
        self.tokens = {}
        for key, index in visible.items():
            index -= skipped
            if not 0 <= index < len(body):
                continue
            token = hashlib.blake2s(
                repr(key).encode(), key=self._nonce.encode(), digest_size=16
            ).hexdigest()
            self.tokens[token] = key
            text = body[index][1]
            plain = (
                text
                if isinstance(text, str)
                else "".join(segment.text for segment in text)
            )
            current[top + index] = (
                left,
                fit_cells(sanitize_text(plain), width),
                token,
                body[index][0] == "selection",
            )
        changes = []
        for row, record in current.items():
            if force or row in repainted or self._last_rows.get(row) != record:
                column, text, token, selected = record
                highlight = "\x1b[7m" if selected else ""
                reset = "\x1b[27m" if selected else ""
                changes.append(
                    f"\x1b[{row + 1};{column + 1}H{highlight}\x1b]8;;{_SCHEME}{token}\x1b\\"
                    f"{text}\x1b]8;;\x1b\\{reset}"
                )
        if changes:
            self.stream.write("\x1b7" + "".join(changes) + "\x1b8")
            self.stream.flush()
        self._last_rows = current
