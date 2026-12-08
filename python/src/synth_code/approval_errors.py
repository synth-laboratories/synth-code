"""Typed failures of an owner's approval decision."""

from __future__ import annotations

from enum import Enum

from .client import Rejected


class DecisionStage(Enum):
    """Which daemon step of a decision failed."""

    CHECK = "check"  # re-reading the preview before deciding
    APPROVE = "approve"
    EXECUTE = "execute"
    DENY = "deny"


class ApprovalFailed(RuntimeError):
    """A decision the daemon refused or could not receive; the card stays queued."""

    def __init__(self, stage: DecisionStage, code: str, path: str, detail: str, *, retryable: bool = True):
        lead = {
            DecisionStage.CHECK: "Could not re-check",
            DecisionStage.APPROVE: "Approve refused",
            DecisionStage.EXECUTE: "Approved but not applied",
            DecisionStage.DENY: "Deny refused",
        }[stage]
        retry = " · press a to retry the write" if stage is DecisionStage.EXECUTE and retryable else ""
        super().__init__(f"{lead} · {path} · {code} · {detail}{retry}")
        self.stage = stage
        self.code = code

    @classmethod
    def from_error(cls, stage: DecisionStage, path: str, error: Rejected | OSError) -> ApprovalFailed:
        if isinstance(error, OSError):
            code = "daemon_unreachable"
        elif isinstance(error.refusal, dict) and isinstance(error.refusal.get("code"), str):
            code = error.refusal["code"]
        else:
            code = "rejected"
        # A refusal marked not retryable (a research effect the adapter refused) is final.
        retryable = not (isinstance(error, Rejected) and isinstance(error.refusal, dict)
                         and error.refusal.get("retryable") is False)
        return cls(stage, code, path, str(error) or type(error).__name__, retryable=retryable)
