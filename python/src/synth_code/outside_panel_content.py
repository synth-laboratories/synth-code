"""What an agent's panel says, as text for the terminal and as a page for the Mac app.

`text`, `rows` and `html` of the panel's `spec` and `payload` are the documented names; a `payload` value wins.
Any other plain value becomes a row under its own name. A program without a picture shows what it prints.
The Mac app draws `html` without scripts and without network.
"""
from __future__ import annotations

import os
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Final

from .cells import cell_width, sanitize_text
from .limits import LIMITS
from .panel_mux_runner import PanelRecord
from .redact import redact as redact_secrets

__all__ = ("Content", "content")

_TEXT: Final = "text"
_ROWS: Final = "rows"
_HTML: Final = ("html", "inline_html")
_STYLE: Final = (
    "<style>p{margin:0 0 12px;white-space:pre-wrap}table{border-collapse:collapse;width:100%}"
    "td{padding:6px 0;border-top:1px solid #7f8a8640;vertical-align:top}tr:first-child td{border-top:0}"
    "td+td{text-align:right;font-variant-numeric:tabular-nums;padding-left:16px}"
    "pre{margin:0;font:12px ui-monospace,Menlo,monospace;white-space:pre-wrap}</style>"
)


@dataclass(frozen=True, slots=True)
class Content:
    text: str
    notes: tuple[str, ...] = ()
    payload: Mapping[str, str] = field(default_factory=dict)


def content(record: PanelRecord) -> Content:
    given = {**record.spec, **record.payload}
    text, rows = _words(given.get(_TEXT)), _rows(given)
    printed = _printed(record.output) if record.kind in ("terminal", "glyph") else ""
    parts = (text, "\n".join(_aligned(rows)), printed)
    address = f"{record.endpoint}" if record.kind == "local_app" and record.endpoint and record.status == "active" else ""
    shown = "\n".join(part for part in (*parts, address) if part)
    match record.kind:
        case "terminal":
            extra = {"terminal_text": shown}
        case "rune_app":
            extra = {} if record.shm_path is None else {"shm_path": record.shm_path}
        case _:
            page = next((str(given[name]) for name in _HTML if isinstance(given.get(name), str)), None)
            extra = {"inline_html": page or _page(text, rows, "\n".join(part for part in (printed, address) if part))}
    return Content(shown, _ended(record), extra)


def _ended(record: PanelRecord) -> tuple[str, ...]:
    if record.status != "crashed":
        return ()
    code = None if record.launch is None else record.launch["code"]
    return ("Program ended",) if record.exit_code == 0 else (f"Program failed · {code or 'no exit status'}",)


def _words(raw: object) -> str:
    match raw:
        case str():
            return sanitize_text(redact_secrets(raw)[0]).strip()
        case bool():
            return "yes" if raw else "no"
        case int() | float():
            return f"{raw:g}" if isinstance(raw, float) else str(raw)
        case _:
            return ""


def _rows(given: Mapping[str, object]) -> tuple[tuple[str, str], ...]:
    rows: list[tuple[str, str]] = []
    listed = given.get(_ROWS)
    if isinstance(listed, Sequence) and not isinstance(listed, str):
        for item in listed:
            match item:
                case {"label": label, "value": value} | [label, value]:
                    rows.append((_words(label), _words(value)))
    for name, value in given.items():
        if name not in (_TEXT, _ROWS, *_HTML) and isinstance(value, str | int | float):
            rows.append((_words(name).replace("_", " ").capitalize(), _words(value)))
    return tuple(row for row in rows if any(row))[:LIMITS.outside_panel_rows_max]


def _aligned(rows: Sequence[tuple[str, str]]) -> tuple[str, ...]:
    width = max((cell_width(label) for label, _ in rows), default=0)
    return tuple(f"{label}{' ' * (width - cell_width(label))}  {value}".rstrip() for label, value in rows)


def _page(text: str, rows: Sequence[tuple[str, str]], printed: str) -> str:
    parts = [_STYLE]
    if text:
        parts.append(f"<p>{escape(text)}</p>")
    if rows:
        cells = "".join(f"<tr><td>{escape(label)}</td><td>{escape(value)}</td></tr>" for label, value in rows)
        parts.append(f"<table>{cells}</table>")
    if printed:
        parts.append(f"<pre>{escape(printed)}</pre>")
    return "".join(parts)


def _printed(output: str | None) -> str:
    """The end of what an approved program printed. The runtime writes the file; the program cannot replace it."""
    if output is None:
        return ""
    try:
        descriptor = os.open(Path(output), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return ""
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            return ""
        stream.seek(max(0, info.st_size - LIMITS.feedback_message_bytes_max))
        tail = stream.read(LIMITS.feedback_message_bytes_max).decode("utf-8", "replace")
    return "\n".join(_words(tail).splitlines()[-LIMITS.outside_panel_printed_rows_max:])
