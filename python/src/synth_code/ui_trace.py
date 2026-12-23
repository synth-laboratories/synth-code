"""Opt-in structured qualification observations from terminal state boundaries.

Observations reach a sink only when one is passed in explicitly: the CLI's
``--ui-trace PATH`` option installs a file sink for the process, and tests use
``capture()`` or ``recording()``. Nothing is read from the environment.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class TraceFile:
    """Append each observation as one NDJSON line to ``path``."""

    path: Path


# The hidden top-level CLI option that installs a ``TraceFile`` (cli.py).
FLAG = "--ui-trace"

_observations: ContextVar[list[dict] | None] = ContextVar("ui_observations", default=None)
_sink: TraceFile | None = None


def install(sink: TraceFile) -> None:
    """Route this process's observations to ``sink``. Called once by the CLI."""
    global _sink
    _sink = sink


def installed() -> TraceFile | None:
    """The process's file sink, or ``None`` when no ``--ui-trace`` was given."""
    return _sink


def forwarded_args() -> list[str]:
    """The ``--ui-trace PATH`` words that make a child ``synth-code`` trace into this process's
    sink; no words when this process has none. Every relaunch (reload, Rex listener) uses this."""
    sink = _sink
    return [] if sink is None else [FLAG, str(sink.path)]


@contextmanager
def recording(sink: TraceFile | None) -> Iterator[None]:
    """Install ``sink`` (or no sink) for the block, restoring the previous one."""
    global _sink
    previous, _sink = _sink, sink
    try:
        yield
    finally:
        _sink = previous


def enabled() -> bool:
    return _observations.get() is not None or _sink is not None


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
    sink = _sink
    if events is None and sink is None:
        return
    row = {"domain": domain, "action": action, **observation}
    if events is not None:
        events.append(row)
    if sink is not None:
        wire = (json.dumps(row, separators=(",", ":")) + "\n").encode()
        fd = os.open(sink.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            if os.write(fd, wire) != len(wire):
                raise OSError("incomplete UI trace observation")
        finally:
            os.close(fd)
