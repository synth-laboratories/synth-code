"""Typed independent receipt-backed lifecycle states for retained Harbor observations."""

from __future__ import annotations

import math
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

__all__ = [
    "BillingState",
    "BillingStatus",
    "ExecutionState",
    "ExecutionStatus",
    "GradingState",
    "GradingStatus",
    "ObservationHealth",
    "ObservationState",
    "TrialBinding",
    "TrialStates",
    "build_trial_states",
    "canonical_float",
    "classify_job_status",
    "classify_trial_status",
    "read_directory_stop_marker",
]

_FLOAT_FORMAT = ".15g"
_STOP_MARKER_FILES: tuple[tuple[str, str], ...] = (
    ("interrupted", "interrupted"),
    ("INTERRUPTED", "interrupted"),
    ("interrupted.json", "interrupted"),
    ("cancelled", "cancelled"),
    ("CANCELLED", "cancelled"),
    ("cancelled.json", "cancelled"),
    ("canceled", "cancelled"),
    ("CANCELED", "cancelled"),
    ("canceled.json", "cancelled"),
    ("stopped", "stopped"),
    ("STOPPED", "stopped"),
    ("stopped.json", "stopped"),
)
_EXPLICIT_STATUS_MAP: dict[str, str] = {
    "pending": "pending",
    "queued": "pending",
    "running": "running",
    "completed": "completed",
    "succeeded": "completed",
    "finished": "completed",
    "failed": "failed",
    "error": "failed",
    "errored": "failed",
    "interrupted": "interrupted",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "stopped": "stopped",
    "aborted": "stopped",
    "terminated": "stopped",
}
_CANCEL_TOKENS = ("cancel", "cancelled", "canceled")
_INTERRUPT_TOKENS = ("interrupt", "sigint", "sigterm", "keyboardinterrupt")
_STOPPED_STATUSES = frozenset({"interrupted", "cancelled", "stopped"})


class ExecutionStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    CANCELLED = "cancelled"
    STOPPED = "stopped"


class GradingStatus(StrEnum):
    PENDING = "pending"
    MEASURED = "measured"
    MULTI_SCORE = "multi_score"
    NOT_GRADED = "not_graded"
    INVALID_POLICY = "invalid_policy"
    IN_DOUBT = "in_doubt"


class BillingStatus(StrEnum):
    REPORTED = "reported"
    ESTIMATED = "estimated"
    UNAVAILABLE = "unavailable"


class ObservationHealth(StrEnum):
    CONNECTED = "connected"
    STALE = "stale"
    IN_DOUBT = "in_doubt"
    UNAVAILABLE = "unavailable"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class TrialBinding:
    attempt_id: str
    job_id: str | None = None

    def to_dict(self) -> dict[str, str]:
        data = {"attempt_id": self.attempt_id}
        if self.job_id is not None:
            data["job_id"] = self.job_id
        return data


@dataclass(frozen=True, slots=True)
class ExecutionState:
    status: ExecutionStatus
    reason: str | None = None

    def to_dict(self) -> dict[str, str]:
        data = {"status": self.status.value}
        if self.reason:
            data["reason"] = self.reason
        return data


@dataclass(frozen=True, slots=True)
class GradingState:
    status: GradingStatus
    reason: str | None = None

    def to_dict(self) -> dict[str, str]:
        data = {"status": self.status.value}
        if self.reason:
            data["reason"] = self.reason
        return data


@dataclass(frozen=True, slots=True)
class BillingState:
    status: BillingStatus
    amount_usd: int | float | None = None
    reason: str | None = None
    basis: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"status": self.status.value}
        if self.amount_usd is not None:
            data["amount_usd"] = self.amount_usd
        if self.reason:
            data["reason"] = self.reason
        if self.basis:
            data["basis"] = self.basis
        return data


@dataclass(frozen=True, slots=True)
class ObservationState:
    health: ObservationHealth

    def to_dict(self) -> dict[str, str]:
        return {"health": self.health.value}


@dataclass(frozen=True, slots=True)
class TrialStates:
    binding: TrialBinding
    execution: ExecutionState
    grading: GradingState
    billing: BillingState
    observation: ObservationState

    def to_dict(self) -> dict[str, Any]:
        return {
            "binding": self.binding.to_dict(),
            "execution": self.execution.to_dict(),
            "grading": self.grading.to_dict(),
            "billing": self.billing.to_dict(),
            "observation": self.observation.to_dict(),
        }


def canonical_float(value: float) -> float:
    """Format finite binary floats across JSON/SQLite precision boundaries deterministically."""
    if not math.isfinite(value):
        raise ValueError("Harbor float value must be finite")
    normalized = float(format(value, _FLOAT_FORMAT))
    return 0.0 if normalized == 0.0 else normalized


def read_directory_stop_marker(directory_fd: int) -> str | None:
    """Detect an explicit regular-file stop/cancel/interrupt marker without following symlinks."""
    for filename, status in _STOP_MARKER_FILES:
        try:
            info = os.lstat(filename, dir_fd=directory_fd)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            raise OSError(f"Harbor stop marker {filename!r} must not be a symlink")
        if stat.S_ISREG(info.st_mode):
            return status
    return None


def _exception_text(exc: object) -> str:
    if isinstance(exc, Mapping):
        parts = (
            exc.get("exception_type"),
            exc.get("type"),
            exc.get("exception_message"),
            exc.get("message"),
        )
        return " ".join(str(part) for part in parts if part).lower()
    return str(exc).lower()


def _marker_status(record: Mapping[str, Any], *, finished: bool, is_job: bool) -> str | None:
    for key in ("status", "state"):
        raw = record.get(key)
        if isinstance(raw, str) and raw.strip():
            mapped = _EXPLICIT_STATUS_MAP.get(raw.strip().lower())
            if mapped is not None and mapped not in {"running", "pending"}:
                return mapped
    if record.get("interrupted") is True or bool(record.get("interrupted_at")):
        return "interrupted"
    if (
        record.get("cancelled") is True
        or record.get("canceled") is True
        or bool(record.get("cancelled_at"))
        or bool(record.get("canceled_at"))
    ):
        return "cancelled"
    if record.get("stopped") is True or bool(record.get("stopped_at")) or bool(record.get("stop_reason")):
        return "stopped"
    exc = record.get("exception_info")
    if exc is not None:
        text = _exception_text(exc)
        if any(token in text for token in _CANCEL_TOKENS):
            return "cancelled"
        if any(token in text for token in _INTERRUPT_TOKENS):
            return "interrupted"
        if not finished and is_job:
            return "interrupted"
    return None


def classify_trial_status(
    result: Mapping[str, Any],
    *,
    stop_marker: str | None = None,
) -> ExecutionStatus:
    """Classify one trial's execution state without conflating interrupted trials with running."""
    finished = bool(result.get("finished_at"))
    marked = _marker_status(result, finished=finished, is_job=False)
    if marked is not None:
        return ExecutionStatus(marked)
    if stop_marker is not None:
        return ExecutionStatus(stop_marker)
    if result.get("exception_info") is not None:
        return ExecutionStatus.FAILED
    if finished:
        return ExecutionStatus.COMPLETED
    raw = result.get("status") or result.get("state")
    if isinstance(raw, str) and raw.strip().lower() in {"pending", "queued"}:
        return ExecutionStatus.PENDING
    return ExecutionStatus.RUNNING


def classify_job_status(
    job: Mapping[str, Any],
    *,
    stop_marker: str | None = None,
    trial_statuses: tuple[str, ...] = (),
    planned_trials: int | None = None,
) -> str:
    """Classify a retained Harbor job status so interrupted/cancelled/stopped jobs never read running."""
    finished = bool(job.get("finished_at"))
    marked = _marker_status(job, finished=finished, is_job=True)
    if marked is not None:
        return marked
    if stop_marker is not None:
        return stop_marker
    if finished:
        return "completed"
    if trial_statuses and (planned_trials is None or len(trial_statuses) >= planned_trials):
        unique = set(trial_statuses)
        if unique <= _STOPPED_STATUSES:
            return next(iter(unique)) if len(unique) == 1 else "interrupted"
        if "interrupted" in unique and not (unique & {"running", "pending", "unknown"}):
            return "interrupted"
        if "cancelled" in unique and not (unique & {"running", "pending", "unknown"}):
            return "cancelled"
        if "stopped" in unique and not (unique & {"running", "pending", "unknown"}):
            return "stopped"
    return "running"


def build_trial_states(
    attempt_id: str,
    *,
    execution_status: ExecutionStatus,
    outcome: Mapping[str, Any],
    sealed: Mapping[str, Any] | None,
    cost: Mapping[str, Any],
    job_id: str | None = None,
    observation: ObservationHealth = ObservationHealth.CONNECTED,
) -> dict[str, Any]:
    """Assemble independent receipt-backed execution, grading, billing, and observation states."""
    exec_reason = outcome.get("exception_type")
    execution = ExecutionState(
        status=execution_status,
        reason=str(exec_reason) if isinstance(exec_reason, str) and exec_reason else None,
    )
    sealed_disp = sealed.get("grade_disposition") if isinstance(sealed, Mapping) else None
    reward = outcome.get("reward") if isinstance(outcome.get("reward"), Mapping) else {}
    if sealed_disp == "measured":
        grading = GradingState(GradingStatus.MEASURED)
    elif sealed_disp == "multi_score" or reward.get("kind") == "multi_score":
        grading = GradingState(GradingStatus.MULTI_SCORE)
    elif sealed_disp == "invalid_policy":
        grading = GradingState(GradingStatus.INVALID_POLICY, sealed.get("grade_error"))
    elif sealed_disp == "not_graded":
        grading = GradingState(GradingStatus.NOT_GRADED, sealed.get("grade_error"))
    elif reward.get("kind") == "measured":
        grading = GradingState(GradingStatus.MEASURED)
    elif reward.get("kind") == "unavailable" and reward.get("reason") in {"trial_failed", "reward_invalid"}:
        grading = GradingState(GradingStatus.NOT_GRADED, str(reward["reason"]))
    else:
        reason = reward.get("reason") if isinstance(reward.get("reason"), str) else "not_measured"
        grading = GradingState(GradingStatus.PENDING, reason)

    reported = cost.get("reported_usd") if isinstance(cost.get("reported_usd"), Mapping) else {}
    estimated = cost.get("estimated_usd") if isinstance(cost.get("estimated_usd"), Mapping) else {}
    if reported.get("kind") == "measured":
        billing = BillingState(BillingStatus.REPORTED, amount_usd=reported.get("value"))
    elif estimated.get("kind") == "estimated":
        basis = estimated.get("basis") if isinstance(estimated.get("basis"), str) else None
        billing = BillingState(BillingStatus.ESTIMATED, amount_usd=estimated.get("value"), basis=basis)
    elif reported.get("kind") == "estimated":
        basis = reported.get("basis") if isinstance(reported.get("basis"), str) else None
        billing = BillingState(BillingStatus.ESTIMATED, amount_usd=reported.get("value"), basis=basis)
    else:
        reason = reported.get("reason") if isinstance(reported.get("reason"), str) else "not_reported_by_harbor"
        billing = BillingState(BillingStatus.UNAVAILABLE, reason=reason)

    return TrialStates(
        binding=TrialBinding(attempt_id=attempt_id, job_id=job_id),
        execution=execution,
        grading=grading,
        billing=billing,
        observation=ObservationState(observation),
    ).to_dict()
