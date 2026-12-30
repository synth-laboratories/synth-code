"""Print text that a model, a file or a file name supplied, without letting it drive the terminal."""

from __future__ import annotations

import json
import sys
from typing import TextIO

from .approval_marks import visible

__all__ = ("json_text", "print_bytes", "print_text", "visible_text")

_ASCII_FALLBACK = str.maketrans({
    "·": "-",
    "—": "--",
    "–": "-",
    "…": "...",
})


def visible_text(text: str) -> str:
    """TEXT with its lines and tabs kept and every other control character replaced by a mark."""
    return "\n".join("\t".join(map(visible, line.split("\t"))) for line in text.split("\n"))


def _for_stream(text: str, stream: TextIO) -> str:
    """Keep TEXT unchanged when STREAM can encode it; otherwise degrade cleanly to STREAM's encoding."""
    encoding = getattr(stream, "encoding", None)
    if not encoding:
        return text
    try:
        text.encode(encoding)
        return text
    except UnicodeEncodeError:
        return text.translate(_ASCII_FALLBACK).encode(encoding, "replace").decode(encoding)


def print_text(text: str, *, end: str = "\n", file: TextIO | None = None) -> None:
    """Write TEXT. A terminal gets marks for control characters; a pipe or file gets the exact text."""
    stream = sys.stdout if file is None else file
    rendered = (visible_text(text) if stream.isatty() else text) + end
    stream.write(_for_stream(rendered, stream))


def print_bytes(content: bytes) -> None:
    """Write a stored file to standard output. A pipe or file gets the exact bytes, a terminal gets marked text."""
    if sys.stdout.isatty():
        print_text(content.decode("utf-8", "replace"), end="")
    else:
        sys.stdout.buffer.write(content)


def json_text(value: object, *, indent: int | None = None) -> str:
    """VALUE as readable JSON: letters stay as written, unprintable characters stay escaped."""
    text = json.dumps(value, ensure_ascii=False, indent=indent)
    return "".join(ch if ch.isprintable() or ch == "\n" else _escape(ch) for ch in text)


def _escape(ch: str) -> str:
    return json.dumps(ch)[1:-1] if ord(ch) != 0x7F else "\\u007f"
