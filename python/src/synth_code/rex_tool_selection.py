"""Use the scoped Rex listener to select an OSC 8 tool row."""

from __future__ import annotations

import curses
import hashlib
import os
import re
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO
from uuid import uuid4

from .limits import LIMITS
from .rex_lua import RexLuaRefused
from .tool_follow import RowKey
from .view import fit_cells, sanitize_text

__all__ = ["RexToolSelection", "stage_tool_click"]

_SCHEME = "synth://tool/"
_TOKEN = re.compile(r"[0-9a-f]{32}")
_BLOCK = re.compile(r"block:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_EXPIRY_SECONDS = LIMITS.rex_tool_selection_expiry_seconds
_POLL_SECONDS = LIMITS.rex_tool_selection_poll_seconds


_WEIGHTS = ((curses.A_BOLD, 1), (curses.A_DIM, 2), (curses.A_ITALIC, 3), (curses.A_UNDERLINE, 4), (curses.A_REVERSE, 7))


def _pen(attributes: int) -> str:
    """What the terminal is told for these curses attributes: weight first, then the two colours of the pair."""
    codes = [str(code) for flag, code in _WEIGHTS if attributes & flag]
    if pair := curses.pair_number(attributes):
        codes += [f"{ground};5;{colour}" for ground, colour in zip((38, 48), curses.pair_content(pair), strict=True) if colour >= 0]
    return f"\x1b[{';'.join(codes)}m" if codes else ""


def _words(content) -> str:
    return content if isinstance(content, str) else "".join(segment.text for segment in content)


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
        self.tokens: dict[str, RowKey] = {}
        self._nonce = uuid4().hex
        self._last_click = ""
        self._last_rows: dict[int, tuple[str, tuple[tuple[int, str, str], ...]]] = {}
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

    def selection(self, now: float) -> RowKey | None:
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

    def paint(self, body, visible, *, skipped, top, left, width, force, repainted=(),
              ops: Sequence[tuple[int, int, str, int]] = ()) -> None:
        """Make a link of each visible tool row. A link is text again, so it takes the pens of the OPS that drew the row."""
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
            row = top + index
            runs = tuple((x, text, _pen(attributes)) for y, x, text, attributes in ops if y == row and left <= x < left + width)
            current[row] = token, runs or ((left, fit_cells(sanitize_text(_words(body[index][1])), width), ""),)
        changes = []
        for row, record in current.items():
            if force or row in repainted or self._last_rows.get(row) != record:
                token, runs = record
                changes += [f"\x1b[{row + 1};{column + 1}H{pen}\x1b]8;;{_SCHEME}{token}\x1b\\{text}\x1b]8;;\x1b\\\x1b[0m"
                            for column, text, pen in runs]
        if changes:
            self.stream.write("\x1b7" + "".join(changes) + "\x1b8")
            self.stream.flush()
        self._last_rows = current
