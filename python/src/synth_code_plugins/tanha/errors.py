"""Typed Tanha refusals (service ``tanha``)."""

from __future__ import annotations

from enum import StrEnum
from typing import TypedDict

__all__ = ["TanhaRefusal", "TanhaRefusalCode", "TanhaStage"]


class TanhaRefusalCode(StrEnum):
    APPROVAL_REQUIRED = "tanha_approval_required"
    APPROVAL_MISMATCH = "tanha_approval_mismatch"
    ENTRY_INVALID = "tanha_entry_invalid"
    NOT_ADOPTED = "tanha_not_adopted"


class TanhaStage(StrEnum):
    PROPOSE = "propose"
    VERIFY = "verify"
    DECODE = "decode"
    APPLY = "apply"


class TanhaRefusalPayload(TypedDict):
    code: str
    service: str
    stage: str
    cause: str


class TanhaRefusal(RuntimeError):
    service = "tanha"

    def __init__(self, code: TanhaRefusalCode, stage: TanhaStage, cause: str) -> None:
        super().__init__(f"{code.value} at {stage.value}: {cause}")
        self.code = code
        self.stage = stage
        self.cause = cause

    def payload(self) -> TanhaRefusalPayload:
        return {"code": self.code.value, "service": self.service,
                "stage": self.stage.value, "cause": self.cause}
