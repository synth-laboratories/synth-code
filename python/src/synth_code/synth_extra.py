"""The typed refusal for a surface that needs an optional extra on a base install."""

from __future__ import annotations

from typing import TypedDict

__all__ = ["SynthExtraMissing", "SynthExtraPayload"]


class SynthExtraPayload(TypedDict):
    code: str
    command: str
    extra: str
    detail: str


class SynthExtraMissing(ImportError):
    """An optional extra is not installed: ``synth`` (``synth_ai``) unless another is named.

    An ``ImportError`` so callers that already treat an absent SDK as unavailable keep
    doing so; the CLI renders :meth:`payload` as ``{"error": {...}}`` with exit 2.
    """

    code = "synth_extra_missing"

    def __init__(self, command: str, *, extra: str = "synth", module: str = "synth_ai") -> None:
        self.command = command
        self.extra = extra
        super().__init__(f"{command}: Install synth-code[{extra}] to use this command.", name=module)

    def payload(self) -> SynthExtraPayload:
        return {"code": self.code, "command": self.command, "extra": self.extra, "detail": self.msg}
