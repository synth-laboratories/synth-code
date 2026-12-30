"""Follow the hooks of an open session from its own pane, and keep why a pane could not.

Each open terminal owns one row in ``hook-panes.json``. ``synth-code rex hooks`` runs elsewhere and reads it.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from . import rex_action_file as action_file
from . import rex_hooks
from .companion.storage import canonical, decode, exclusive, read, replace
from .limits import LIMITS
from .rex_actions import RexActionRefused
from .rex_layers import RexLayerError
from .rex_scope import Place, Scope

__all__ = ["Blocked", "Pane", "PaneState", "blocked", "follow", "launcher", "panes", "start", "watch"]

_SCHEMA = 1


class PaneState(StrEnum):
    FOLLOWING = "following"
    STOPPED = "stopped"


@dataclass(frozen=True, slots=True)
class Blocked:
    """Why no hook runs. The code is the refusal's own."""

    code: str
    stage: str
    detail: str

    def to_json(self) -> dict[str, str]:
        return {"code": self.code, "stage": self.stage, "detail": self.detail}


@dataclass(frozen=True, slots=True)
class Pane:
    """One open terminal that follows its session's hooks, or says why it cannot."""

    block: str
    process: int
    why: Blocked | None

    @property
    def state(self) -> PaneState:
        return PaneState.FOLLOWING if self.why is None else PaneState.STOPPED

    def to_json(self) -> dict[str, object]:
        return {"block": self.block, "process": self.process, "why": None if self.why is None else self.why.to_json()}


NO_SESSION = Blocked("no_open_session", "follow", "No Synth Code session is open in a Rex pane")


def _file() -> Path:
    return action_file.home() / "hook-panes.json"


def _damaged(cause: Exception | None = None) -> RexActionRefused:
    return RexActionRefused("damaged_pane_record", "hooks", "The record of panes that follow hooks is damaged",
                            cause=None if cause is None else str(cause))


def _pane(row: object) -> Pane:
    match row:
        case {"block": str(block), "process": int(process), "why": None, **rest} if not rest:
            return Pane(block, process, None)
        case {"block": str(block), "process": int(process),
              "why": {"code": str(code), "stage": str(stage), "detail": str(detail), **more}, **rest} if not rest and not more:
            return Pane(block, process, Blocked(code, stage, detail))
        case _:
            raise _damaged()


def _load() -> tuple[bytes | None, list[Pane]]:
    try:
        raw = read(_file(), limit=LIMITS.rex_action_file_bytes)
        data = {"schema": _SCHEMA, "panes": []} if raw is None else decode(raw)
    except (OSError, ValueError) as error:
        raise _damaged(error) from error
    if set(data) != {"schema", "panes"} or data["schema"] != _SCHEMA or not isinstance(data["panes"], list):
        raise _damaged()
    return raw, [_pane(row) for row in data["panes"]]


def _alive(process: int) -> bool:
    try:
        os.kill(process, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def panes() -> tuple[Pane, ...]:
    """The terminals that are still open. A killed one leaves a row, and its process is gone."""
    return tuple(pane for pane in _load()[1] if _alive(pane.process))


def blocked() -> Blocked | None:
    """Why a hook that is on cannot run now, or None when a pane follows."""
    found = panes()
    if any(pane.state is PaneState.FOLLOWING for pane in found):
        return None
    return found[-1].why if found else NO_SESSION


def _record(block: str, pane: Pane | None) -> None:
    """Replace this process's row for this pane, or take it out."""
    with exclusive(action_file.home(), "hook-panes"):
        raw, rows = _load()
        kept = [row for row in rows if (row.block, row.process) != (block, os.getpid()) and _alive(row.process)]
        kept = [*kept, *(() if pane is None else (pane,))][-LIMITS.rex_hook_sessions_listed:]
        replace(_file(), raw, canonical({"schema": _SCHEMA, "panes": [row.to_json() for row in kept]}))


def launcher() -> list[str]:
    return [str(Path(sys.argv[0]).absolute())]


def follow(place: Place, config: Path, command: Sequence[str], stop: threading.Event,
           began: Callable[[], None] = lambda: None) -> None:
    from . import rex_hook_watch
    from .client import Client

    owner = Scope.at(place).owner()
    with Client(owner.state, owner.run) as client:
        began()
        rex_hook_watch.Watcher(place, owner, rex_hook_watch.child(command), config=config).watch(client, stop)


def watch(place: Place, config: Path) -> None:
    """Follow from this command until it is interrupted."""
    stop = threading.Event()
    try:
        follow(place, config, launcher(), stop, lambda: _record(place.block, Pane(place.block, os.getpid(), None)))
    except KeyboardInterrupt:
        stop.set()
    finally:
        _record(place.block, None)


def _why(error: Exception) -> Blocked:
    from . import rex_hook_watch

    if isinstance(error, (RexActionRefused, RexLayerError)):
        return Blocked(error.code, error.stage, rex_hook_watch.shown(str(error)))
    return Blocked(type(error).__name__, "follow", rex_hook_watch.shown(str(error)))


def start(block: str, place: Callable[[], Place], config: Path) -> threading.Event:
    """Follow beside an open session. It waits, reading only one file, until a hook is on."""
    stop, command, log = threading.Event(), launcher(), logging.getLogger(__name__)

    def note(pane: Pane | None) -> None:
        # The hooks go on without this record. `rex hooks` refuses a damaged one by its own code.
        try:
            _record(block, pane)
        except (RexActionRefused, OSError, ValueError) as error:
            log.warning("rex_hook_pane_unrecorded code=%s stage=record", _why(error).code)

    def run() -> None:
        while not stop.wait(LIMITS.rex_hook_poll_seconds):
            try:
                if any(state.status is rex_hooks.HookStatus.ON for state in rex_hooks.load()):
                    follow(place(), config, command, stop, lambda: note(Pane(block, os.getpid(), None)))
            except (RexActionRefused, RexLayerError, OSError, ValueError, RuntimeError) as error:
                why = _why(error)
                log.warning("rex_hooks_stopped code=%s stage=%s", why.code, why.stage)
                note(Pane(block, os.getpid(), why))
                if stop.wait(LIMITS.rex_hook_poll_seconds * 15):
                    break
        note(None)

    threading.Thread(target=run, daemon=True, name="synth-rex-hooks").start()
    return stop
