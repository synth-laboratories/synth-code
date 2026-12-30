"""Session retrieval: the applicable adopted standards, contracts and taste, journaled."""

from __future__ import annotations

from synth_code.memory import MemoryHome, open_store
from synth_code.memory.journal import ReadSink

from .model import STORE, Family, Resolved, Status, decode

__all__ = ["applicable"]

SESSION_FAMILIES = (Family.STANDARD, Family.TASTE)


def applicable(home: MemoryHome, sink: ReadSink,
               families: tuple[Family, ...] = SESSION_FAMILIES) -> tuple[Resolved, ...]:
    """Adopted winners (project > checked-in > user), each read through the journaled path.

    An entry is out when its own status says superseded or an adopted winner supersedes it.
    """
    found: list[Resolved] = []
    for family in families:
        store = open_store(home, STORE, owner="reader", sink=sink, folder=family.folder)
        winners = [decode(resolved) for resolved in store.list()]
        retired = {w.entry.supersedes for w in winners
                   if w.entry.status is Status.ADOPTED and w.entry.supersedes is not None}
        shown = {resolved.entry.id for resolved in store.readable()}
        for winner in winners:
            if winner.entry.id not in shown:
                continue
            if winner.entry.status is Status.ADOPTED and winner.entry.id not in retired:
                found.append(decode(store.read(winner.entry.id)))
    return tuple(found)
