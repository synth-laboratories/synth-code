"""Tanha: adopted, versioned standards, contracts and taste. Owner-approved writes only."""

from synth_code.views import Pill

from synth_code_plugins._sdk.pack import load_pack
from synth_code_plugins._sdk.records import COUNT, record, text

__all__ = ["PACK"]

_STATE = record(standards=COUNT, contracts=COUNT, taste=COUNT, status=text(64))


def present(view, fact, frame, selected):
    data = fact | frame
    return Pill("Tanha", f"{data.get('standards', 0)} standards · {data.get('taste', 0)} taste")


def follow(source, endpoint):
    # Tanha has no live feed: entries are files in the memory repo.
    return None


PACK = load_pack(
    __name__,
    {
        "tanha-state": _STATE,
        "tanha-retrieve-input": record(family=text(16)),
        "tanha-propose-input": record(
            ("family", "id", "title", "body", "scope"),
            family=text(16), id=text(128), title=text(200), body=text(16384),
            scope=text(16), supersedes=text(128),
        ),
        "tanha-withdrawal-input": record(("family", "id", "scope"), family=text(16), id=text(128), scope=text(16)),
        "tanha-effect-input": record(("effect",), effect=text(64)),
    },
    present,
    follow,
)
