"""Pressure: scoped, typed, agent-writable feedback records in the memory folder."""

from synth_code.views import Pill

from synth_code_plugins._sdk.pack import load_pack
from synth_code_plugins._sdk.records import COUNT, record, text

__all__ = ["PACK"]

_STATE = record(current=COUNT, superseded=COUNT, status=text(64))


def present(view, fact, frame, selected):
    data = fact | frame
    return Pill("Pressure", f"{data.get('current', 0)} current")


def follow(source, endpoint):
    # Pressure has no live feed: its records are files in the memory repo.
    return None


PACK = load_pack(
    __name__,
    {
        "pressure-state": _STATE,
        "pressure-list-input": record(kind=text(16), state=text(16)),
    },
    present,
    follow,
)
