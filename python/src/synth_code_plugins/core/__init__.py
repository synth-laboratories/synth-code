"""Core run identity and status surfaces."""

from synth_code.views import Card, Pill

from synth_code_plugins._sdk.pack import load_pack
from synth_code_plugins._sdk.records import record, text

from .source import follow


def present(view, fact, frame, selected):
    status = frame.get("status", fact.get("status", "Unknown"))
    label = fact.get("label", "Core")
    if view == "core-pill":
        return Pill(label, status)
    return Card(label, (status,))


PACK = load_pack(
    __name__, {"core-state": record(label=text(), status=text(64))}, present, follow
)
