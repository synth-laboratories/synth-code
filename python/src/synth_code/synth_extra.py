"""The typed refusal for a surface that needs the optional ``synth`` extra on a base install."""

from __future__ import annotations

from typing import TypedDict

__all__ = ["SynthExtraMissing", "SynthExtraPayload"]


class SynthExtraPayload(TypedDict):
    code: str
    command: str
    extra: str
    detail: str


class SynthExtraMissing(ImportError):
    """``synth_ai`` (the ``synth`` extra) is not installed.

    An ``ImportError`` so callers that already treat an absent SDK as unavailable keep
    doing so; the CLI renders :meth:`payload` as ``{"error": {...}}`` with exit 2.
    """

    code = "synth_extra_missing"
    extra = "synth"

    def __init__(self, command: str) -> None:
        self.command = command
        super().__init__(f"{command}: Install synth-code[synth] to use this command.", name="synth_ai")

    def payload(self) -> SynthExtraPayload:
        return {"code": self.code, "command": self.command, "extra": self.extra, "detail": self.msg}
