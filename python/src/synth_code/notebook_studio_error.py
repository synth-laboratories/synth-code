"""The studio gateway's typed refusal, shared by the modules behind it."""

from __future__ import annotations

__all__ = ["StudioError"]


class StudioError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)
