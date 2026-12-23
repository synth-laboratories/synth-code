"""What the surfaces show about the turns of the bound Codex thread: one frame, the same for all."""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from enum import StrEnum
from typing import Any

from ..client import Client
from ..codex_turn_notes import STALE, TurnMoment, TurnNotes, moment_words
from ..labels import refusal_words
from ..limits import LIMITS
from . import codex_turns
from .cards import safe
from .state import Session
from .storage import Local

__all__ = ("command", "frame", "lines", "stale_line", "typed")


class ReaderState(StrEnum):
    OFF = "off"
    WAITING = "waiting"
    """Switched on, and Codex has not started the advisor's server, which does the reading."""
    READING = "reading"
    STOPPED = "stopped"
    REVIEW_REFUSED = "review_refused"


_WORDS: Mapping[ReaderState, str] = {
    ReaderState.OFF: "Off", ReaderState.WAITING: "Waiting for Codex", ReaderState.READING: "Reading",
    ReaderState.STOPPED: "Unavailable", ReaderState.REVIEW_REFUSED: "Review failed",
}


def _state(local: Local, seen: codex_turns.Shown) -> ReaderState:
    if not codex_turns.is_read(local):
        return ReaderState.WAITING
    if seen.halt is None:
        return ReaderState.READING
    return ReaderState.REVIEW_REFUSED if seen.halt.review else ReaderState.STOPPED


def _events(client: Client, cursor: int, checkpoint: int) -> Iterator[Mapping[str, Any]]:
    """The newest review from its start, and what the journal holds of the ones before it."""
    after = max(0, cursor - LIMITS.codex_turn_events_read)
    if 0 < checkpoint <= after:
        yield client.event(checkpoint)
    while after < cursor and (page := client.page(after)):
        if page[-1]["seq"] <= after:
            raise ValueError("event_cursor_stalled")
        after = page[-1]["seq"]
        yield from page


def _notes(session: Session, cursor: int, checkpoint: int, newest: str | None) -> list[dict[str, object]]:
    notes = TurnNotes().read(_events(session.client, cursor, checkpoint))
    return [{"seq": note.sequence, "text": note.text, "turn": note.about.words, "stale": notes.stale(note, newest)}
            for note in notes.newest_first]


def _off() -> dict[str, object]:
    return {"state": ReaderState.OFF.value, "label": _WORDS[ReaderState.OFF], "turn": None, "notes": []}


def frame(session: Session, data: dict, *, cursor: int, checkpoint: int) -> dict[str, object] | None:
    """None: no Codex thread is paired with this session."""
    if codex_turns.switch(session.local) is None:
        return _off() if codex_turns.paired(session.local) else None
    seen = codex_turns.shown(data)
    state = _state(session.local, seen)
    label = _WORDS[state]
    if state in (ReaderState.STOPPED, ReaderState.REVIEW_REFUSED):
        label += f" · {refusal_words(seen.halt.code)}"
    turn = moment_words(seen.moment, seen.at) if seen.moment and seen.at else None
    return {"state": state.value, "label": label, "turn": turn,
            "notes": _notes(session, cursor, checkpoint, seen.turn)}


def lines(shown: Mapping[str, Any]) -> list[str]:
    """The same frame as rows of `/angel`."""
    rows = [" · ".join(filter(None, ("Codex turns", shown["label"], shown["turn"])))]
    for note in shown["notes"]:
        rows += [" · ".join(("Advisor", note["turn"], *([STALE] if note["stale"] else ()))), note["text"]]
    return rows


def stale_line(session: Session) -> str | None:
    """One status line when a new Codex turn made the last note stale. Such a turn may bring no review of its own."""
    if codex_turns.switch(session.local) is None:
        return None
    _, data = session.snapshot()
    seen = codex_turns.shown(data)
    if seen.moment is not TurnMoment.STARTED:
        return None
    bound = session.client.companion("status")
    cursor = session.client.send("owner_view")["cursor"]
    notes = _notes(session, cursor, bound.get("checkpoint_seq") or 0, seen.turn)
    return safe(f"Advisor · {notes[0]['turn']} · {STALE}") if notes and notes[0]["stale"] else None


def typed(raw: str) -> codex_turns.Change:
    """What follows `/angel codex-turns`: nothing, `off`, or `on PORT [TOKEN_FILE]`."""
    action, _, rest = raw.strip().partition(" ")
    port, _, token_file = rest.strip().partition(" ")
    if action == "on" and port.isdecimal():
        return codex_turns.Change(action="on", port=int(port), token_file=token_file.strip() or None)
    if action not in ("", "off") or rest:
        raise ValueError("invalid_command")
    return codex_turns.Change(action="off" if action else "status")


def command(local: Local, change: codex_turns.Change) -> dict[str, object]:
    """`codex-turns`: switch on or off, and say how it stands."""
    if change.action != "status":
        codex_turns.apply(local, change)
    if codex_turns.switch(local) is None:
        return _off()
    session = Session(local)
    _, data = session.snapshot()
    bound = local.client.companion("status")
    cursor = local.client.send("owner_view")["cursor"]
    return frame(session, data, cursor=cursor, checkpoint=bound.get("checkpoint_seq") or 0)
