"""Opt-in structured qualification observations from terminal state boundaries."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

TRACE_PATH = "SYNTH_CODE_UI_TRACE"
_observations: ContextVar[list[dict] | None] = ContextVar("ui_observations", default=None)


def enabled() -> bool:
    return _observations.get() is not None or bool(os.environ.get(TRACE_PATH))


@contextmanager
def capture() -> Iterator[list[dict]]:
    events: list[dict] = []
    token = _observations.set(events)
    try:
        yield events
    finally:
        _observations.reset(token)


def emit(domain: str, action: str, **observation: object) -> None:
    """Record only closed state names, counters and boolean witnesses. No user text."""
    events = _observations.get()
    path = os.environ.get(TRACE_PATH)
    if events is None and not path:
        return
    row = {"domain": domain, "action": action, **observation}
    if events is not None:
        events.append(row)
    if path:
        wire = (json.dumps(row, separators=(",", ":")) + "\n").encode()
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            if os.write(fd, wire) != len(wire):
                raise OSError("incomplete UI trace observation")
        finally:
            os.close(fd)
