"""Advisor speaks up by itself when a turn of the bound Codex thread starts or ends.

The person pairs a thread and switches this on. Then one process at a time reads the newest turn of
that thread and hands its start or its end to `advisor_checkpoint`, the call that Codex could make
itself, so the agreement, the role switch, the limits and the pause all decide as before.

A turn is known by its identity. What is about to be sent is saved first and sent again unchanged
after a lost answer, and the runtime knows a repeat, so each end is reviewed once.
"""
from __future__ import annotations

import fcntl
import logging
import os
import stat
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Final, Literal

from pydantic import Field

from ..codex_turn_notes import ReviewPoint, TurnMoment
from ..credential_files import credential_directory, credential_file, process_homes
from ..limits import LIMITS
from . import bridge, pairing
from .codex_app_server import BoundThread, CodexFault, CodexThread, CodexUnavailable, Turn
from .codex_turn_evidence import gather
from .state import Session
from .storage import Closed, Local, canonical, key

__all__ = ("Change", "Follower", "Halt", "Shown", "Switch", "apply", "due", "following", "is_read", "shown", "switch")

_LOG = logging.getLogger(__name__)
_FIELD: Final = "codex_turns"
_CONFLICT, _BEHIND = "advisor_event_conflict", "advisor_stale_event"


class Switch(Closed):
    """The person's choice, kept in the pairing, so it ends with the pairing."""

    port: int = Field(ge=1, le=65535)
    token_file: str | None = Field(default=None, max_length=1024)


class Change(Closed):
    action: Literal["on", "off", "status"] = "status"
    port: int | None = None
    token_file: str | None = None


class Halt(Closed):
    """What stops the reading or the review now. No `Halt` means that turns are read."""

    code: str = Field(min_length=1, max_length=96)
    review: bool = False
    """True: Codex is read, and the runtime refused the review."""


class Seen(Closed):
    """The last turn that was dealt with, and how far it had come."""

    turn: pairing.Id
    moment: TurnMoment
    started_at: int | None

    @classmethod
    def of(cls, turn: Turn) -> Seen:
        return cls(turn=turn.identity, moment=turn.moment, started_at=turn.started_at)


class Pending(Closed):
    """A checkpoint that may already have been sent. It is only ever sent again as it is."""

    event: pairing.Event
    tries: int = 0


class _Ledger(Closed):
    generation: str
    seen: Seen | None = None
    pending: Pending | None = None


class Shown(Closed):
    """What every surface reads. It lives in the runtime's view of the run, so each one hears of a change."""

    turn: pairing.Id | None = None
    moment: TurnMoment | None = None
    at: str | None = None
    halt: Halt | None = None


def due(seen: Seen | None, turn: Turn, agreed: frozenset[ReviewPoint]) -> ReviewPoint | None:
    """What TURN calls for now. A failed or interrupted turn left nothing to review."""
    if seen is None:
        # Switched on just now: a turn that already ended is history, a running one is not.
        fresh = turn.moment is TurnMoment.STARTED
    elif seen.turn == turn.identity:
        fresh = seen.moment is TurnMoment.STARTED and turn.moment is not TurnMoment.STARTED
    else:
        # Codex can take turns back, and then an older one is the newest again.
        fresh = seen.started_at is None or turn.started_at is None or turn.started_at >= seen.started_at
    point = {TurnMoment.STARTED: ReviewPoint.KICKOFF, TurnMoment.COMPLETED: ReviewPoint.DRAFT_READY}.get(turn.moment)
    return point if fresh and point in agreed else None


def paired(local: Local) -> bool:
    """A Codex thread, and not Manager, is bound to this session now."""
    record = local.get(local.binding_name)
    return bool(record.get("generation")) and not record.get("revoked") and record.get("host") != "manager"


def switch(local: Local) -> Switch | None:
    """None: nobody paired a Codex thread, the pairing ended, or this is off."""
    record = local.get(local.binding_name)
    return Switch.model_validate(record[_FIELD]) if paired(local) and _FIELD in record else None


def _token_path(raw: str) -> Path:
    """The person's own token file. Codex's folder and every other sign-in stay closed."""
    path = Path(raw)
    if (not path.is_absolute() or path.resolve() != path or credential_file(raw) is not None
            or credential_directory(path, process_homes())):
        raise ValueError("codex_token_file_refused")
    return path


def _token(raw: str | None) -> str | None:
    """Read at each connection and kept nowhere. Other people must not be able to read the file."""
    if raw is None:
        return None
    try:
        with os.fdopen(os.open(_token_path(raw), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
            info = os.fstat(handle.fileno())
            token = handle.read(LIMITS.codex_token_bytes + 1)
        text = token.decode("ascii").strip()
    except (OSError, ValueError) as error:
        raise CodexUnavailable(CodexFault.TOKEN_FILE, "token file") from error
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or len(token) > LIMITS.codex_token_bytes or not text or not text.isprintable() or " " in text):
        raise CodexUnavailable(CodexFault.TOKEN_FILE, "token file")
    return text


def apply(local: Local, change: Change) -> None:
    """The person's own action, on or off. It starts no Codex and opens no connection itself."""
    if local.client.viewer is not None:
        raise ValueError("owner_required")
    if change.action == "on" and (change.port is None or not 0 < change.port <= 65535):
        raise ValueError("codex_port_required")
    if change.token_file is not None:
        _token_path(change.token_file)
    with local.edit(local.binding_name) as record:
        if not record.get("generation") or record.get("host") == "manager":
            raise ValueError("codex_session_required")
        if record.get("revoked"):
            raise ValueError("binding_revoked")
        if change.action == "off":
            record.pop(_FIELD, None)
        else:
            record[_FIELD] = Switch(port=change.port, token_file=change.token_file).model_dump()


def _names(local: Local) -> tuple[str, Path]:
    name = "codex-turns-" + key(local.client.run)
    return name, local.root / (name + ".reader")


@contextmanager
def _reading(local: Local) -> Iterator[bool]:
    """Codex starts one server per thread, and only one may read. The lock ends with its process."""
    _, path = _names(local)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(descriptor)


def is_read(local: Local) -> bool:
    """Whether a process reads the turns now."""
    _, path = _names(local)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False


def shown(data: dict) -> Shown:
    return Shown.model_validate_json(canonical(data.get(_FIELD, {})))


class Follower:
    """Reads the turns of one pairing until it is stopped, switched off or disconnected."""

    def __init__(self, local: Local, stop: threading.Event, *, clock: Callable[[], float] = time.monotonic,
                 wait: Callable[[float], object] | None = None) -> None:
        self._local = local
        self._stop = stop
        self._clock = clock
        self._wait = stop.wait if wait is None else wait
        self._name, _ = _names(local)

    def run(self) -> None:
        while not self._stop.is_set():
            if (chosen := self._switch()) is not None:
                with _reading(self._local) as mine:
                    if mine:
                        self.follow(chosen)
            self._wait(LIMITS.codex_look_seconds)

    def _switch(self) -> Switch | None:
        try:
            return switch(self._local)
        except (OSError, ValueError) as error:
            _LOG.warning("codex turns: pairing not readable: error=%s: %s", type(error).__name__, error)
            return None

    def _going(self, chosen: Switch) -> bool:
        return not self._stop.is_set() and self._switch() == chosen

    def follow(self, chosen: Switch) -> None:
        """Connect again and again, with a longer pause each time, until the person's choice changes."""
        pause = LIMITS.codex_retry_first_seconds
        while self._going(chosen):
            began = self._clock()
            try:
                self._read(chosen)
            except CodexUnavailable as gone:
                _LOG.info("codex turns: %s", gone)
                self._halt(Halt(code=gone.fault.value))
            except (OSError, EOFError, RuntimeError, ValueError, KeyError, TypeError) as error:
                code = bridge.refusal(error)
                _LOG.warning("codex turns: runtime: code=%s error=%s", code, type(error).__name__)
                self._halt(Halt(code=code, review=True))
            # A connection that held for a while earns a short pause again; one that drops at once does not.
            if self._clock() - began > LIMITS.codex_retry_most_seconds:
                pause = LIMITS.codex_retry_first_seconds
            until = self._clock() + pause
            while self._going(chosen) and (left := until - self._clock()) > 0:
                self._wait(min(left, LIMITS.codex_retry_first_seconds))
            pause = min(pause * 2, LIMITS.codex_retry_most_seconds)

    def _halt(self, halt: Halt) -> None:
        """Say why. A runtime that is away cannot take it, and then the surfaces have no session either."""
        try:
            self._show(lambda before: before.model_copy(update={"halt": halt}))
        except (OSError, EOFError, RuntimeError, ValueError, KeyError, TypeError) as error:
            _LOG.warning("codex turns: state not saved: code=%s error=%s", bridge.refusal(error), type(error).__name__)

    def _read(self, chosen: Switch) -> None:
        record = self._local.get(self._local.binding_name)
        bound = BoundThread(record["thread"], record["host_session"], self._local.workspace)
        with CodexThread.open(chosen.port, _token(chosen.token_file), bound) as codex:
            while self._going(chosen):
                self._look(codex, record["generation"])
                self._until_news(codex, chosen)

    def _until_news(self, codex: CodexThread, chosen: Switch) -> None:
        """The next look: when Codex says something about the thread, at most once a second, else in a while."""
        step, left = LIMITS.codex_retry_first_seconds, LIMITS.codex_look_seconds
        while left > 0 and self._going(chosen):
            began = self._clock()
            if codex.news(step):
                self._wait(max(0.0, step - (self._clock() - began)))
                return
            left -= step

    def _look(self, codex: CodexThread, generation: str) -> None:
        turn = codex.newest_turn()
        head = self._local.client.companion("status")
        if head.get("generation") != generation:
            raise ValueError("advisor_disconnected")
        ledger = self._ledger(generation)
        if head.get("status") != "active":
            # Nothing is asked while Advisor is paused, and nothing is kept to be asked later.
            if turn is not None:
                self._save(ledger, _Ledger(generation=generation, seen=Seen.of(turn)))
            return
        if turn is None:
            self._show(lambda _: Shown())
            return
        # The turn is shown first: from now on a note about an older one is stale.
        self._show(lambda before: _with_turn(before, turn))
        moved, pending = Seen.of(turn), ledger.pending
        if ledger.seen != moved:
            pending = None  # Codex went on. A review of what was there before would come too late.
            point = due(ledger.seen, turn, frozenset(map(ReviewPoint, head["checkpoints"])))
            if point is not None and not self._reviewed(head, turn, point):
                if (event := self._event(codex, turn, point, head["position"])) is None:
                    return  # A newer turn is there: the next look finds it.
                pending = Pending(event=event)
            ledger = self._save(ledger, _Ledger(generation=generation, seen=moved, pending=pending))
        if pending is not None:
            self._send(ledger, pending)

    def _reviewed(self, head: dict, turn: Turn, point: ReviewPoint) -> bool:
        """Whether Codex itself already asked for this review through its own Advisor tool."""
        if head.get("host_turn") != turn.identity or not head.get("checkpoint_seq"):
            return False
        return self._local.client.event(head["checkpoint_seq"])["payload"].get("kind") == point.value

    def _event(self, codex: CodexThread, turn: Turn, point: ReviewPoint, position: int) -> pairing.Event | None:
        found = gather(codex, turn, point, pairing.granted_roots(self._local))
        if found is None:
            return None
        identity = key([codex.bound.thread, turn.identity, point.value])
        return pairing.Event(event_id=f"codex-{identity}", position=position + 1, kind=point.value, turn=turn.identity,
                             revision=f"{point.value}-{turn.identity}", emitted_at=turn.at(time.time()),
                             brief=found.brief, files=list(found.files))

    def _send(self, ledger: _Ledger, pending: Pending) -> None:
        """Through the host's own call, as the host. A lost answer leaves the saved event to be sent again."""
        record = self._local.get(self._local.binding_name)
        request = SimpleNamespace(meta={"threadId": record["thread"], "sessionId": record["host_session"]})
        done = ledger.model_copy(update={"pending": None})
        try:
            bridge.call(self._local, request, "advisor_checkpoint", pending.event.model_dump())
        except (OSError, EOFError):
            raise
        except (RuntimeError, ValueError, KeyError, TypeError) as error:
            if (code := bridge.refusal(error)) == _CONFLICT:
                self._save(ledger, done)  # This moment of this turn was reviewed before; our own notes of it are gone.
                return
            event, tries = pending.event, pending.tries + 1
            if code == _BEHIND:
                # Another checkpoint came first, so this one was not taken and may move behind it.
                event = event.model_copy(update={"position": self._local.client.companion("status")["position"] + 1})
            again = done.model_copy(update={"pending": Pending(event=event, tries=tries)})
            self._save(ledger, again if tries < LIMITS.codex_review_tries else done)
            raise
        self._save(ledger, done)
        self._show(lambda before: before.model_copy(update={"halt": None}))

    def _ledger(self, generation: str) -> _Ledger:
        saved = self._local.get(self._name)
        if saved.get("generation") != generation:
            return _Ledger(generation=generation)
        return _Ledger.model_validate_json(canonical({name: saved[name] for name in _Ledger.model_fields}))

    def _save(self, before: _Ledger, after: _Ledger) -> _Ledger:
        if after != before:
            with self._local.edit(self._name) as saved:
                saved.update(after.model_dump(mode="json"))
        return after

    def _show(self, change: Callable[[Shown], Shown]) -> None:
        def reduce(data: dict, _head: object, _now: int) -> None:
            data[_FIELD] = change(shown(data)).model_dump(mode="json")

        Session(self._local).apply(reduce)


def _with_turn(before: Shown, turn: Turn) -> Shown:
    """A turn that was read ends what stopped the reading. A refused review stays until the turn moves on."""
    same = (before.turn, before.moment) == (turn.identity, turn.moment)
    return Shown(turn=turn.identity, moment=turn.moment, at=before.at if same else turn.at(time.time()),
                 halt=before.halt if same and before.halt is not None and before.halt.review else None)


@contextmanager
def following(local: Local) -> Iterator[None]:
    """Follow the turns while the block runs. LOCAL has a connection that nothing else uses."""
    stop = threading.Event()
    thread = threading.Thread(target=Follower(local, stop).run, name="codex-turns", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(LIMITS.codex_look_seconds)
