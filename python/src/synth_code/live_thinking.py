"""The last words of what Core's model thinks now, for the app while it runs.

The step's process writes one small private file beside the journal and takes it away when the step ends. The words are
cleaned of keys first. They are never journaled, sent on or kept: a file older than STALE_SECONDS is not shown.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Final
from uuid import uuid4

from .limits import LIMITS

__all__ = ("LiveActivity", "LiveThinking", "read_live_activity", "read_live_thinking")

STALE_SECONDS: Final = LIMITS.live_thinking_stale_seconds
_FLUSH_SECONDS: Final = LIMITS.live_thinking_flush_seconds
_KEPT_CHARS: Final = LIMITS.live_thinking_kept_chars_max
_PREVIEW_CHARS: Final = LIMITS.live_thinking_preview_chars_max
_FILE_BYTES: Final = LIMITS.live_thinking_file_bytes_max
_PLAIN: Final = re.compile(r"[A-Za-z0-9_-]{1,96}")


def _path(state: Path, turn: str) -> Path:
    name = turn if _PLAIN.fullmatch(turn) else hashlib.sha256(turn.encode()).hexdigest()
    return state / f"live-thinking-{name}.json"


def _state_here() -> Path | None:
    """The state folder of the run that asks: the one named, or the one that a run in this folder has by itself."""
    from .session import state_for

    named = os.environ.get("SYNTH_CODE_STATE_DIR")
    try:
        # A desktop profile may set both variables to its state home. Keep a
        # direct journal override authoritative and never search other runs.
        found = Path(named) if named else state_for(Path.cwd())
        if named and named == os.environ.get("XDG_STATE_HOME") and not (found / "journal.sqlite").exists():
            found = state_for(Path.cwd())
        kind = os.lstat(found).st_mode
    except OSError:
        return None
    return found if stat.S_ISDIR(kind) and (found / "journal.sqlite").is_file() else None


def _turn_of(request: Mapping[str, object]) -> str | None:
    """The last part of a step's `identity`: `StepKey::identity` in `src/turn_steps.rs`."""
    identity = request.get("identity")
    if request.get("role") != "core" or not isinstance(identity, str):
        return None
    return identity.rpartition("/")[2] or None


_DELTAS: Final = {
    "response.reasoning_text.delta": "reasoning",
    "response.reasoning_summary_text.delta": "reasoning",
    "response.output_text.delta": "writing",
    "response.refusal.delta": "writing",
    "response.function_call_arguments.delta": "tool",
}
_PHASES: Final = {"connected": "Connected", "reasoning": "Reasoning", "tool": "Preparing tool", "writing": "Writing"}


def _activity_path(state: Path, run: str, turn: str) -> Path:
    # Two different runs can both have a node-3 in one journal.
    name = hashlib.sha256(f"{run}\0{turn}".encode()).hexdigest()
    return state / f"live-stream-{name}.json"


class LiveActivity:
    """Latest provider activity for one Core step. No provider content goes to disk or to the journal."""

    def __init__(self, request: Mapping[str, object], clock: Callable[[], float]) -> None:
        self._clock = clock
        self._path: Path | None = None
        self._phase: str | None = None
        self._at = 0.0
        self._events = 0
        turn = _turn_of(request)
        identity = request.get("identity")
        if turn and isinstance(identity, str) and "/" in identity:
            run = identity.rsplit("/", 2)[-2]
            state = _state_here()
            if run and state is not None:
                self._path = _activity_path(state, run, turn)

    def note(self, event: Mapping[str, object]) -> str | None:
        """Announce each published snapshot, even during an otherwise silent reasoning stream."""
        if self._path is None:
            return None
        kind = event.get("type")
        if kind == "response.created":
            phase = "connected"
        elif kind == "synth_code.chat_tool_delta":
            phase = "tool"
        elif isinstance(kind, str) and kind in _DELTAS and isinstance(event.get("delta"), str) and event["delta"]:
            phase = _DELTAS[kind]
        else:
            return None
        self._events += 1
        now = self._clock()
        if phase == self._phase and now - self._at < _FLUSH_SECONDS:
            return None
        self._phase, self._at = phase, now
        fresh = self._path.with_name(f".{self._path.name}.{uuid4().hex}")
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with open(os.open(fresh, flags, 0o600), "w", encoding="utf-8") as file:
                json.dump({"phase": phase, "events": self._events, "updated_at": time.time()}, file)
            os.replace(fresh, self._path)
            return f"{_PHASES[phase]} · {self._events} " + ("event" if self._events == 1 else "events")
        except OSError:
            # Telemetry cannot turn a successful answer into a failed step.
            with suppress(OSError):
                fresh.unlink(missing_ok=True)
            return None

    def clear(self) -> None:
        self._events, self._phase = 0, None
        if self._path is not None:
            with suppress(OSError):
                self._path.unlink(missing_ok=True)


def read_live_activity(state: Path, run: str, turn: str | None, now: float | None = None) -> dict[str, object] | None:
    """A bounded, allowlisted snapshot for the active turn only, even if a provider crashed."""
    if not turn or not run:
        return None
    try:
        path = _activity_path(Path(state), run, turn)
        with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), encoding="utf-8") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _FILE_BYTES or info.st_mode & 0o077:
                return None
            row = json.loads(file.read(_FILE_BYTES))
        phase, events, written = row["phase"], row["events"], row["updated_at"]
        if phase not in _PHASES or type(events) is not int or not 0 < events < 2**63:
            return None
        if type(written) is not float or not math.isfinite(written):
            return None
        age = (time.time() if now is None else now) - written
        if not 0 <= age <= LIMITS.provider_stream_progress_timeout_seconds:
            return None
        return {"turn": turn, "phase": phase, "events": events, "updated_at": written}
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None


def _preview(text: str) -> str:
    from .cells import sanitize_text
    from .redact import redact

    words = " ".join(redact(sanitize_text(text, expand_tabs=False))[0].split())
    return words if len(words) <= _PREVIEW_CHARS else "…" + words[1 - _PREVIEW_CHARS:]


class LiveThinking:
    """Written by the process of one step. A file that cannot be written costs the preview and nothing else."""

    def __init__(self, path: Path | None, clock: Callable[[], float] = time.monotonic) -> None:
        self._path, self._clock = path, clock
        self._chars, self._tail = 0, ""
        self._told: float | None = None

    @classmethod
    def of(cls, request: Mapping[str, object], clock: Callable[[], float]) -> LiveThinking:
        state, turn = _state_here(), _turn_of(request)
        return cls(None if state is None or turn is None else _path(state, turn), clock)

    def add(self, delta: object) -> None:
        if self._path is None or not isinstance(delta, str) or not delta:
            return
        self._chars += len(delta)
        self._tail = (self._tail + delta)[-_KEPT_CHARS:]
        now = self._clock()
        if self._told is None or now - self._told >= _FLUSH_SECONDS:
            self._told = now
            self._write(self._path)

    def _write(self, path: Path) -> None:
        row = {"estimated_tokens": max(1, self._chars // 4), "preview": _preview(self._tail), "updated_at": time.time()}
        fresh = path.with_name(f".{path.name}.{uuid4().hex}")
        try:
            with open(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "w", encoding="utf-8") as file:
                json.dump(row, file, ensure_ascii=False)
            os.replace(fresh, path)
        except OSError:
            fresh.unlink(missing_ok=True)

    def clear(self) -> None:
        self._chars, self._tail, self._told = 0, "", None
        if self._path is not None:
            self._path.unlink(missing_ok=True)


def read_live_thinking(state: Path, turn: str | None, now: float | None = None) -> str | None:
    """`~1.2k tokens · …the last words` of what TURN thinks. None when it thinks nothing now."""
    if turn is None:
        return None
    try:
        with open(os.open(_path(Path(state), turn), os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8") as file:
            row = json.loads(file.read(_FILE_BYTES))
        tokens = row.get("estimated_tokens", row.get("tokens"))
        words, written = row["preview"], row["updated_at"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if type(tokens) is not int or not isinstance(words, str) or not isinstance(written, float):
        return None
    if (time.time() if now is None else now) - written > STALE_SECONDS:
        return None
    count = str(tokens) if tokens < 1000 else f"{tokens / 1000:.1f}k"
    return f"~{count} tokens · {words}"
