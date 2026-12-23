"""How this terminal came to the run it shows, for the header's one mark."""

from __future__ import annotations

from enum import Enum

__all__ = ["Arrival"]


class Arrival(Enum):
    """The value is the header's text."""

    # `synth-code` opened the run's own main view: nothing to mark.
    OPENED = ""
    # `synth-code attach` joined a run already open elsewhere, with no view of its own to restore.
    ATTACHED = "Attached"
    # A saved view of this run was restored.
    RECONNECTED = "Reconnected"

    @classmethod
    def of(cls, *, attached: bool, restored: bool) -> Arrival:
        if restored:
            return cls.RECONNECTED
        return cls.ATTACHED if attached else cls.OPENED
