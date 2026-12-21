"""Durable one-question / one-answer router and manager interruption coordinator.

Provides two composable primitives with strict state-machine and concurrency
guarantees:

1. ``QuestionStore``: durable, ``0o600`` atomic-JSON, lock-guarded state machine
   for operator questions. Enforces strict coalescing on
   ``(workspace_id, run_id, generation, decision_key, evidence_revision)`` with
   compatible authority (preserving the original caller and deadline), strict
   compare-and-swap answer commits with ``submit_id`` idempotency, independent
   durable deliveries to ``task:<task_id>`` and ``host:<originating_host>``,
   mirror/placement closure, and explicit defer/dismiss/supersede/revoke
   transitions.
2. ``InterruptionScheduler``: manager interruption coordinator supporting
   ``QUIET``, ``BATCH``, and ``ASK_NOW`` policies, active focus suppression,
   cross-agent deduplication (e.g. simultaneous Advisor + Visualizer prompts
   for one ``decision_key``), deadline preservation on grouped retries, and
   structured ``RecapSummary`` generation.
"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import stat
import threading
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from .limits import LIMITS

__all__ = [
    "ACTIVE_QUESTION_STATUSES",
    "STORE_VERSION",
    "TERMINAL_QUESTION_STATUSES",
    "AnswerConflictError",
    "AnswerReceipt",
    "BlockedReason",
    "DeliveryNotFoundError",
    "DeliveryRecord",
    "DeliveryStatus",
    "InterruptionAction",
    "InterruptionDecision",
    "InterruptionPolicy",
    "InterruptionScheduler",
    "InvalidResponseError",
    "ProposalResult",
    "QuestionAuthorityError",
    "QuestionClosedError",
    "QuestionExpiredError",
    "QuestionNotFoundError",
    "QuestionRecord",
    "QuestionRevokedError",
    "QuestionRouterError",
    "QuestionStaleError",
    "QuestionStatus",
    "RecapItem",
    "RecapSummary",
    "TrackedTaskStatus",
]

STORE_VERSION = 1

RecipientRole = Literal["task", "host"]


class QuestionStatus(StrEnum):
    """Lifecycle states for a durable routed question."""

    PENDING = "pending"
    DEFERRED = "deferred"
    ANSWERED = "answered"
    STALE = "stale"
    SUPERSEDED = "superseded"
    EXPIRED = "expired"
    REVOKED = "revoked"


ACTIVE_QUESTION_STATUSES: frozenset[QuestionStatus] = frozenset(
    {QuestionStatus.PENDING, QuestionStatus.DEFERRED}
)
TERMINAL_QUESTION_STATUSES: frozenset[QuestionStatus] = frozenset(
    {
        QuestionStatus.ANSWERED,
        QuestionStatus.STALE,
        QuestionStatus.SUPERSEDED,
        QuestionStatus.EXPIRED,
        QuestionStatus.REVOKED,
    }
)


class DeliveryStatus(StrEnum):
    """Independent per-recipient delivery acknowledgement state."""

    PENDING = "pending"
    ACKNOWLEDGED = "acknowledged"


class InterruptionPolicy(StrEnum):
    """Manager interruption cadence policy."""

    QUIET = "quiet"
    BATCH = "batch"
    ASK_NOW = "ask_now"


class InterruptionAction(StrEnum):
    """Outcome emitted by ``InterruptionScheduler.submit_prompt``."""

    INTERRUPT_NOW = "interrupt_now"
    BATCHED = "batched"
    DEFERRED_FOCUS = "deferred_focus"
    DEFERRED_QUIET = "deferred_quiet"
    SUPPRESSED_DUPLICATE = "suppressed_duplicate"


# ---------------------------------------------------------------- exceptions


class QuestionRouterError(ValueError):
    """Base typed refusal for durable question routing operations."""

    code: str = "question_router_error"

    def __init__(self, detail: str, *, code: str | None = None) -> None:
        super().__init__(detail)
        if code is not None:
            self.code = code


class QuestionNotFoundError(QuestionRouterError):
    """Raised when referencing an unknown ``question_id``."""

    code = "question_not_found"

    def __init__(self, question_id: str) -> None:
        self.question_id = question_id
        super().__init__(f"Question {question_id!r} was not found.")


class AnswerConflictError(QuestionRouterError):
    """Raised when replaying a ``submit_id`` with a conflicting response or scope."""

    code = "answer_conflict"

    def __init__(self, question_id: str, submit_id: str, detail: str) -> None:
        self.question_id = question_id
        self.submit_id = submit_id
        super().__init__(detail)


class QuestionExpiredError(QuestionRouterError):
    """Raised when answering a question whose deadline has passed."""

    code = "question_expired"

    def __init__(
        self,
        question_id: str,
        *,
        deadline_ts: float,
        now_ts: float,
    ) -> None:
        self.question_id = question_id
        self.deadline_ts = deadline_ts
        self.now_ts = now_ts
        super().__init__(
            f"Question {question_id!r} expired at {deadline_ts} (current time {now_ts})."
        )


class QuestionRevokedError(QuestionRouterError):
    """Raised when a question belongs to a revoked or mismatched generation."""

    code = "question_revoked"

    def __init__(
        self,
        question_id: str,
        *,
        expected_generation: int,
        current_generation: int,
    ) -> None:
        self.question_id = question_id
        self.expected_generation = expected_generation
        self.current_generation = current_generation
        super().__init__(
            f"Question {question_id!r} was revoked (expected generation "
            f"{expected_generation}, current generation {current_generation})."
        )


class QuestionStaleError(QuestionRouterError):
    """Raised when live evidence moved past the question's revision.

    Reports the new evidence head without leaking the superseded question payload.
    """

    code = "question_stale"

    def __init__(
        self,
        question_id: str,
        *,
        expected_revision: str,
        live_evidence_revision: str,
    ) -> None:
        self.question_id = question_id
        self.expected_revision = expected_revision
        self.live_evidence_revision = live_evidence_revision
        super().__init__(
            f"Question {question_id!r} is stale: expected revision "
            f"{expected_revision!r}, live head is {live_evidence_revision!r}."
        )


class InvalidResponseError(QuestionRouterError):
    """Raised when an answer response is not in ``permitted_responses``."""

    code = "invalid_response"

    def __init__(
        self,
        question_id: str,
        *,
        response: str,
        permitted_responses: tuple[str, ...],
    ) -> None:
        self.question_id = question_id
        self.response = response
        self.permitted_responses = permitted_responses
        super().__init__(
            f"Response {response!r} is not permitted for question {question_id!r}; "
            f"permitted: {list(permitted_responses)}."
        )


class QuestionClosedError(QuestionRouterError):
    """Raised when replying to or mutating an already-closed question."""

    code = "question_closed"

    def __init__(
        self,
        question_id: str,
        *,
        status: QuestionStatus,
        superseded_by: str | None = None,
    ) -> None:
        self.question_id = question_id
        self.status = status
        self.superseded_by = superseded_by
        suffix = f" (superseded by {superseded_by!r})" if superseded_by else ""
        super().__init__(f"Question {question_id!r} is already {status.value}{suffix}.")


class QuestionAuthorityError(QuestionRouterError):
    """Raised when a caller's authority scope does not match the question."""

    code = "question_authority_mismatch"

    def __init__(
        self,
        question_id: str,
        *,
        expected_scope: str,
        caller_scope: str,
    ) -> None:
        self.question_id = question_id
        self.expected_scope = expected_scope
        self.caller_scope = caller_scope
        super().__init__(
            f"Caller scope {caller_scope!r} is not authorized for question "
            f"{question_id!r} (expected {expected_scope!r})."
        )


class DeliveryNotFoundError(QuestionRouterError):
    """Raised when acknowledging a delivery that does not exist."""

    code = "delivery_not_found"

    def __init__(self, question_id: str, recipient: str) -> None:
        self.question_id = question_id
        self.recipient = recipient
        super().__init__(
            f"No delivery entry for recipient {recipient!r} on question {question_id!r}."
        )


# ---------------------------------------------------------------- validation


def _require_nonempty_str(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise QuestionRouterError(f"{field} must be a non-empty string.")
    return value.strip()


def _normalize_optional_str(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or "\x00" in value:
        raise QuestionRouterError(f"{field} must be a string or None.")
    stripped = value.strip()
    return stripped or None


def _require_nonneg_int(value: int, field: str) -> int:
    if type(value) is not int or value < 0:
        raise QuestionRouterError(f"{field} must be a non-negative integer.")
    return value


def _require_finite_ts(value: float, field: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise QuestionRouterError(f"{field} must be a finite timestamp.")
    return float(value)


def _resolve_now_ts(now_ts: float | None) -> float:
    if now_ts is None:
        return time.time()
    return _require_finite_ts(now_ts, "now_ts")


def _normalize_permitted_responses(responses: Sequence[str]) -> tuple[str, ...]:
    if isinstance(responses, (str, bytes)) or not isinstance(responses, Sequence):
        raise QuestionRouterError("permitted_responses must be a sequence of strings.")
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in responses:
        item = _require_nonempty_str(raw, "permitted_responses item")
        if item not in seen:
            seen.add(item)
            cleaned.append(item)
    if not cleaned:
        raise QuestionRouterError("permitted_responses must contain at least one choice.")
    return tuple(cleaned)


def _normalize_id_set(values: Iterable[str] | None, field: str) -> frozenset[str]:
    if values is None:
        return frozenset()
    if isinstance(values, (str, bytes)):
        raise QuestionRouterError(f"{field} must be an iterable of string IDs.")
    return frozenset(_require_nonempty_str(item, field) for item in values)


def _deterministic_answer_id(question_id: str, submit_id: str) -> str:
    digest = hashlib.sha256(f"{question_id}\x1f{submit_id}".encode()).hexdigest()[:24]
    return f"ans-{digest}"


def _deterministic_delivery_id(answer_id: str, recipient_key: str) -> str:
    digest = hashlib.sha256(f"{answer_id}\x1f{recipient_key}".encode()).hexdigest()[:24]
    return f"dlv-{digest}"


def _task_recipient_key(task_id: str) -> str:
    return f"task:{task_id}"


def _host_recipient_key(originating_host: str) -> str:
    return f"host:{originating_host}"


def _reject_json_constant(token: str) -> Any:
    raise QuestionRouterError(f"Disallowed JSON constant {token!r} in question store.")


def _validate_store_parent(parent: Path, *, create: bool) -> None:
    try:
        info = os.lstat(parent)
    except FileNotFoundError:
        if not create:
            raise
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = os.lstat(parent)
    except OSError as exc:
        raise QuestionRouterError(f"Unable to inspect question store directory {parent}: {exc}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise QuestionRouterError(f"Question store parent must be a real directory, not a symlink: {parent}")


def _atomic_write_json_0600(path: Path, payload: Mapping[str, Any]) -> None:
    """Persist ``payload`` as UTF-8 JSON atomically with ``0o600`` permissions."""
    _validate_store_parent(path.parent, create=True)
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    except OSError as exc:
        raise QuestionRouterError(f"Unable to inspect question store path {path}: {exc}") from exc
    if existing is not None:
        if stat.S_ISLNK(existing.st_mode):
            raise QuestionRouterError(f"Question store path must not be a symlink: {path}")
        if not stat.S_ISREG(existing.st_mode):
            raise QuestionRouterError(f"Question store path must be a regular file: {path}")
    raw = (json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(tmp_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(raw)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    except Exception:
        os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    else:
        os.close(fd)
    try:
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------- store models


@dataclass(frozen=True, slots=True)
class AnswerReceipt:
    """Durable commit receipt for one answered question."""

    answer_id: str
    submit_id: str
    question_id: str
    decision_key: str
    response: str
    caller_scope: str
    evidence_revision: str
    generation: int
    answered_ts: float
    view_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "answer_id": self.answer_id,
            "submit_id": self.submit_id,
            "question_id": self.question_id,
            "decision_key": self.decision_key,
            "response": self.response,
            "caller_scope": self.caller_scope,
            "evidence_revision": self.evidence_revision,
            "generation": self.generation,
            "answered_ts": self.answered_ts,
            "view_id": self.view_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AnswerReceipt:
        return cls(
            answer_id=_require_nonempty_str(data["answer_id"], "answer_id"),
            submit_id=_require_nonempty_str(data["submit_id"], "submit_id"),
            question_id=_require_nonempty_str(data["question_id"], "question_id"),
            decision_key=_require_nonempty_str(data["decision_key"], "decision_key"),
            response=_require_nonempty_str(data["response"], "response"),
            caller_scope=_require_nonempty_str(data["caller_scope"], "caller_scope"),
            evidence_revision=_require_nonempty_str(
                data["evidence_revision"], "evidence_revision"
            ),
            generation=_require_nonneg_int(data["generation"], "generation"),
            answered_ts=_require_finite_ts(data["answered_ts"], "answered_ts"),
            view_id=_normalize_optional_str(data.get("view_id"), "view_id"),
        )


@dataclass(frozen=True, slots=True)
class DeliveryRecord:
    """One durable consumer delivery record deduplicated by ``answer_id``."""

    delivery_id: str
    answer_id: str
    question_id: str
    recipient: RecipientRole
    recipient_key: str
    response: str
    status: DeliveryStatus = DeliveryStatus.PENDING
    created_ts: float = 0.0
    acked_ts: float | None = None
    acked_by: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "delivery_id": self.delivery_id,
            "answer_id": self.answer_id,
            "question_id": self.question_id,
            "recipient": self.recipient,
            "recipient_key": self.recipient_key,
            "response": self.response,
            "status": self.status.value,
            "created_ts": self.created_ts,
            "acked_ts": self.acked_ts,
            "acked_by": self.acked_by,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DeliveryRecord:
        recipient = data["recipient"]
        if recipient not in ("task", "host"):
            raise QuestionRouterError(f"Unsupported delivery recipient {recipient!r}.")
        acked_ts_raw = data.get("acked_ts")
        acked_ts = None if acked_ts_raw is None else _require_finite_ts(acked_ts_raw, "acked_ts")
        return cls(
            delivery_id=_require_nonempty_str(data["delivery_id"], "delivery_id"),
            answer_id=_require_nonempty_str(data["answer_id"], "answer_id"),
            question_id=_require_nonempty_str(data["question_id"], "question_id"),
            recipient=recipient,
            recipient_key=_require_nonempty_str(data["recipient_key"], "recipient_key"),
            response=_require_nonempty_str(data["response"], "response"),
            status=DeliveryStatus(data["status"]),
            created_ts=_require_finite_ts(data["created_ts"], "created_ts"),
            acked_ts=acked_ts,
            acked_by=_normalize_optional_str(data.get("acked_by"), "acked_by"),
        )


@dataclass(frozen=True, slots=True)
class QuestionRecord:
    """Durable state record for one operator question."""

    question_id: str
    decision_key: str
    workspace_id: str
    run_id: str
    generation: int
    task_id: str
    calling_agent: str
    originating_host: str
    turn_id: str
    evidence_revision: str
    prompt: str
    consequence: str
    permitted_responses: tuple[str, ...]
    deadline_ts: float
    status: QuestionStatus
    mirrors: frozenset[str]
    answer_receipt: AnswerReceipt | None
    deliveries: dict[str, DeliveryRecord]
    authority_scope: str | None = None
    dismissed_placements: frozenset[str] = frozenset()
    created_ts: float = 0.0
    updated_ts: float = 0.0
    coalesced_count: int = 0
    stale_head_revision: str | None = None
    superseded_by: str | None = None
    defer_reason: str | None = None

    @property
    def is_active(self) -> bool:
        return self.status in ACTIVE_QUESTION_STATUSES

    def snapshot(self) -> QuestionRecord:
        """Return a shallow-safe copy with an isolated ``deliveries`` mapping."""
        return replace(self, deliveries=dict(self.deliveries))

    def to_dict(self) -> dict[str, Any]:
        return {
            "question_id": self.question_id,
            "decision_key": self.decision_key,
            "workspace_id": self.workspace_id,
            "run_id": self.run_id,
            "generation": self.generation,
            "task_id": self.task_id,
            "calling_agent": self.calling_agent,
            "originating_host": self.originating_host,
            "turn_id": self.turn_id,
            "evidence_revision": self.evidence_revision,
            "prompt": self.prompt,
            "consequence": self.consequence,
            "permitted_responses": list(self.permitted_responses),
            "deadline_ts": self.deadline_ts,
            "status": self.status.value,
            "mirrors": sorted(self.mirrors),
            "answer_receipt": (
                None if self.answer_receipt is None else self.answer_receipt.to_dict()
            ),
            "deliveries": {
                key: record.to_dict() for key, record in sorted(self.deliveries.items())
            },
            "authority_scope": self.authority_scope,
            "dismissed_placements": sorted(self.dismissed_placements),
            "created_ts": self.created_ts,
            "updated_ts": self.updated_ts,
            "coalesced_count": self.coalesced_count,
            "stale_head_revision": self.stale_head_revision,
            "superseded_by": self.superseded_by,
            "defer_reason": self.defer_reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> QuestionRecord:
        receipt_raw = data.get("answer_receipt")
        receipt = None if receipt_raw is None else AnswerReceipt.from_dict(receipt_raw)
        deliveries_raw = data.get("deliveries", {})
        if not isinstance(deliveries_raw, Mapping):
            raise QuestionRouterError("deliveries must be a mapping.")
        deliveries = {
            _require_nonempty_str(key, "delivery key"): DeliveryRecord.from_dict(val)
            for key, val in deliveries_raw.items()
        }
        return cls(
            question_id=_require_nonempty_str(data["question_id"], "question_id"),
            decision_key=_require_nonempty_str(data["decision_key"], "decision_key"),
            workspace_id=_require_nonempty_str(data["workspace_id"], "workspace_id"),
            run_id=_require_nonempty_str(data["run_id"], "run_id"),
            generation=_require_nonneg_int(data["generation"], "generation"),
            task_id=_require_nonempty_str(data["task_id"], "task_id"),
            calling_agent=_require_nonempty_str(data["calling_agent"], "calling_agent"),
            originating_host=_require_nonempty_str(
                data["originating_host"], "originating_host"
            ),
            turn_id=_require_nonempty_str(data["turn_id"], "turn_id"),
            evidence_revision=_require_nonempty_str(
                data["evidence_revision"], "evidence_revision"
            ),
            prompt=_require_nonempty_str(data["prompt"], "prompt"),
            consequence=_require_nonempty_str(data["consequence"], "consequence"),
            permitted_responses=_normalize_permitted_responses(data["permitted_responses"]),
            deadline_ts=_require_finite_ts(data["deadline_ts"], "deadline_ts"),
            status=QuestionStatus(data["status"]),
            mirrors=_normalize_id_set(data.get("mirrors", ()), "mirrors"),
            answer_receipt=receipt,
            deliveries=deliveries,
            authority_scope=_normalize_optional_str(
                data.get("authority_scope"), "authority_scope"
            ),
            dismissed_placements=_normalize_id_set(
                data.get("dismissed_placements", ()), "dismissed_placements"
            ),
            created_ts=_require_finite_ts(data.get("created_ts", 0.0), "created_ts"),
            updated_ts=_require_finite_ts(data.get("updated_ts", 0.0), "updated_ts"),
            coalesced_count=_require_nonneg_int(
                data.get("coalesced_count", 0), "coalesced_count"
            ),
            stale_head_revision=_normalize_optional_str(
                data.get("stale_head_revision"), "stale_head_revision"
            ),
            superseded_by=_normalize_optional_str(
                data.get("superseded_by"), "superseded_by"
            ),
            defer_reason=_normalize_optional_str(
                data.get("defer_reason"), "defer_reason"
            ),
        )


@dataclass(frozen=True, slots=True)
class ProposalResult:
    """Result returned by ``QuestionStore.propose_question``."""

    question: QuestionRecord
    coalesced: bool
    notify: bool


# ---------------------------------------------------------------- QuestionStore


class QuestionStore:
    """Lock-guarded durable state machine for one-question / one-answer routing."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._questions: dict[str, QuestionRecord] = {}
        self._submit_index: dict[str, str] = {}
        self._load_unlocked()

    @property
    def path(self) -> Path:
        return self._path

    def _load_unlocked(self) -> None:
        if self._path.parent.exists() or self._path.parent.is_symlink():
            _validate_store_parent(self._path.parent, create=False)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(self._path, flags)
        except FileNotFoundError:
            return
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise QuestionRouterError(
                    f"Question store path must not be a symlink: {self._path}"
                ) from exc
            raise QuestionRouterError(
                f"Unable to open question store at {self._path}: {exc}"
            ) from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise QuestionRouterError(
                    f"Question store path must be a regular file: {self._path}"
                )
            with os.fdopen(fd, "rb") as stream:
                fd = -1
                raw_bytes = stream.read(LIMITS.image_attachment_bytes_max + 1)
        finally:
            if fd >= 0:
                os.close(fd)
        if len(raw_bytes) > LIMITS.image_attachment_bytes_max:
            raise QuestionRouterError(
                f"Question store at {self._path} exceeds maximum allowed byte size."
            )
        try:
            payload = json.loads(
                raw_bytes.decode("utf-8"), parse_constant=_reject_json_constant
            )
        except QuestionRouterError:
            raise
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise QuestionRouterError(f"Corrupt question store JSON at {self._path}: {exc}") from exc
        if not isinstance(payload, Mapping) or payload.get("version") != STORE_VERSION:
            raise QuestionRouterError(
                f"Unsupported question store version at {self._path}: {payload!r}"
            )
        raw_questions = payload.get("questions", [])
        if not isinstance(raw_questions, list):
            raise QuestionRouterError("Question store 'questions' field must be a list.")
        self._questions.clear()
        self._submit_index.clear()
        for entry in raw_questions:
            try:
                record = QuestionRecord.from_dict(entry)
            except QuestionRouterError:
                raise
            except (KeyError, TypeError, ValueError) as exc:
                raise QuestionRouterError(
                    f"Corrupt question entry in store {self._path}: {exc}"
                ) from exc
            self._questions[record.question_id] = record
            if record.answer_receipt is not None:
                self._submit_index[record.answer_receipt.submit_id] = record.question_id

    def _persist_unlocked(self) -> None:
        payload = {
            "version": STORE_VERSION,
            "questions": [
                record.to_dict()
                for _, record in sorted(
                    self._questions.items(),
                    key=lambda item: (item[1].created_ts, item[0]),
                )
            ],
        }
        _atomic_write_json_0600(self._path, payload)

    def _coalesce_match_unlocked(
        self,
        *,
        workspace_id: str,
        run_id: str,
        generation: int,
        decision_key: str,
        evidence_revision: str,
        authority_scope: str | None,
        now_ts: float,
    ) -> tuple[QuestionRecord | None, bool]:
        """Find an active matching question, expiring any overdue match along the way."""
        expired_any = False
        for qid, record in self._questions.items():
            if not record.is_active:
                continue
            if (
                record.workspace_id != workspace_id
                or record.run_id != run_id
                or record.generation != generation
                or record.decision_key != decision_key
                or record.evidence_revision != evidence_revision
                or record.authority_scope != authority_scope
            ):
                continue
            if now_ts > record.deadline_ts:
                self._questions[qid] = replace(
                    record,
                    status=QuestionStatus.EXPIRED,
                    mirrors=frozenset(),
                    updated_ts=now_ts,
                )
                expired_any = True
                continue
            return record, expired_any
        return None, expired_any

    def propose_question(
        self,
        *,
        decision_key: str,
        workspace_id: str,
        run_id: str,
        generation: int,
        task_id: str,
        calling_agent: str,
        originating_host: str,
        turn_id: str,
        evidence_revision: str,
        prompt: str,
        consequence: str,
        permitted_responses: Sequence[str],
        deadline_ts: float,
        mirrors: Iterable[str] = (),
        authority_scope: str | None = None,
        now_ts: float | None = None,
        question_id: str | None = None,
    ) -> ProposalResult:
        """Propose a question or coalesce with an active identical decision/revision."""
        decision_key_clean = _require_nonempty_str(decision_key, "decision_key")
        workspace_clean = _require_nonempty_str(workspace_id, "workspace_id")
        run_clean = _require_nonempty_str(run_id, "run_id")
        gen_clean = _require_nonneg_int(generation, "generation")
        task_clean = _require_nonempty_str(task_id, "task_id")
        caller_clean = _require_nonempty_str(calling_agent, "calling_agent")
        host_clean = _require_nonempty_str(originating_host, "originating_host")
        turn_clean = _require_nonempty_str(turn_id, "turn_id")
        rev_clean = _require_nonempty_str(evidence_revision, "evidence_revision")
        prompt_clean = _require_nonempty_str(prompt, "prompt")
        consequence_clean = _require_nonempty_str(consequence, "consequence")
        responses_clean = _normalize_permitted_responses(permitted_responses)
        deadline_clean = _require_finite_ts(deadline_ts, "deadline_ts")
        mirrors_clean = _normalize_id_set(mirrors, "mirrors")
        scope_clean = _normalize_optional_str(authority_scope, "authority_scope")
        ts = _resolve_now_ts(now_ts)
        explicit_qid = _normalize_optional_str(question_id, "question_id")

        with self._lock:
            existing, expired_any = self._coalesce_match_unlocked(
                workspace_id=workspace_clean,
                run_id=run_clean,
                generation=gen_clean,
                decision_key=decision_key_clean,
                evidence_revision=rev_clean,
                authority_scope=scope_clean,
                now_ts=ts,
            )
            if existing is not None:
                # Preserve original calling_agent and original deadline_ts (never extend!).
                merged_mirrors = existing.mirrors | (
                    mirrors_clean - existing.dismissed_placements
                )
                updated = replace(
                    existing,
                    mirrors=merged_mirrors,
                    coalesced_count=existing.coalesced_count + 1,
                    updated_ts=ts,
                )
                self._questions[existing.question_id] = updated
                self._persist_unlocked()
                return ProposalResult(
                    question=updated.snapshot(),
                    coalesced=True,
                    notify=False,
                )

            qid = explicit_qid or f"q-{uuid.uuid4().hex[:16]}"
            if qid in self._questions:
                if expired_any:
                    self._persist_unlocked()
                raise QuestionRouterError(f"Question ID {qid!r} already exists.")

            record = QuestionRecord(
                question_id=qid,
                decision_key=decision_key_clean,
                workspace_id=workspace_clean,
                run_id=run_clean,
                generation=gen_clean,
                task_id=task_clean,
                calling_agent=caller_clean,
                originating_host=host_clean,
                turn_id=turn_clean,
                evidence_revision=rev_clean,
                prompt=prompt_clean,
                consequence=consequence_clean,
                permitted_responses=responses_clean,
                deadline_ts=deadline_clean,
                status=QuestionStatus.PENDING,
                mirrors=mirrors_clean,
                answer_receipt=None,
                deliveries={},
                authority_scope=scope_clean,
                dismissed_placements=frozenset(),
                created_ts=ts,
                updated_ts=ts,
                coalesced_count=0,
            )
            self._questions[qid] = record
            self._persist_unlocked()
            return ProposalResult(question=record.snapshot(), coalesced=False, notify=True)

    def answer_question(
        self,
        question_id: str,
        *,
        submit_id: str,
        response: str,
        caller_scope: str,
        live_evidence_revision: str,
        current_generation: int,
        now_ts: float | None = None,
        view_id: str | None = None,
    ) -> AnswerReceipt:
        """Atomically commit an answer under strict CAS and idempotency checks."""
        qid = _require_nonempty_str(question_id, "question_id")
        sub_id = _require_nonempty_str(submit_id, "submit_id")
        resp = _require_nonempty_str(response, "response")
        scope = _require_nonempty_str(caller_scope, "caller_scope")
        live_rev = _require_nonempty_str(live_evidence_revision, "live_evidence_revision")
        cur_gen = _require_nonneg_int(current_generation, "current_generation")
        ts = _resolve_now_ts(now_ts)
        view_clean = _normalize_optional_str(view_id, "view_id")

        with self._lock:
            record = self._questions.get(qid)
            if record is None:
                raise QuestionNotFoundError(qid)

            # 1. Exact submit_id replay / conflict check before closed-state checks.
            prior_qid = self._submit_index.get(sub_id)
            if prior_qid is not None:
                if prior_qid != qid:
                    raise AnswerConflictError(
                        qid,
                        sub_id,
                        f"submit_id {sub_id!r} was already committed to question {prior_qid!r}.",
                    )
                existing_receipt = record.answer_receipt
                assert existing_receipt is not None
                if (
                    existing_receipt.response == resp
                    and existing_receipt.caller_scope == scope
                ):
                    return existing_receipt
                raise AnswerConflictError(
                    qid,
                    sub_id,
                    f"submit_id {sub_id!r} conflicts with committed response for question {qid!r}.",
                )

            # 2. Reject already-terminal questions with typed status errors.
            if record.status is QuestionStatus.ANSWERED:
                raise QuestionClosedError(qid, status=record.status)
            if record.status is QuestionStatus.SUPERSEDED:
                raise QuestionClosedError(
                    qid, status=record.status, superseded_by=record.superseded_by
                )
            if record.status is QuestionStatus.EXPIRED:
                raise QuestionExpiredError(qid, deadline_ts=record.deadline_ts, now_ts=ts)
            if record.status is QuestionStatus.REVOKED:
                raise QuestionRevokedError(
                    qid,
                    expected_generation=record.generation,
                    current_generation=cur_gen,
                )
            if record.status is QuestionStatus.STALE:
                raise QuestionStaleError(
                    qid,
                    expected_revision=record.evidence_revision,
                    live_evidence_revision=record.stale_head_revision or live_rev,
                )

            # 3. Enforce explicit authority scope if declared on the question.
            if record.authority_scope is not None and scope != record.authority_scope:
                raise QuestionAuthorityError(
                    qid,
                    expected_scope=record.authority_scope,
                    caller_scope=scope,
                )

            # 4. Strict CAS preconditions: deadline, generation, evidence revision, permitted response.
            if ts > record.deadline_ts:
                self._questions[qid] = replace(
                    record,
                    status=QuestionStatus.EXPIRED,
                    mirrors=frozenset(),
                    updated_ts=ts,
                )
                self._persist_unlocked()
                raise QuestionExpiredError(qid, deadline_ts=record.deadline_ts, now_ts=ts)

            if cur_gen != record.generation:
                self._questions[qid] = replace(
                    record,
                    status=QuestionStatus.REVOKED,
                    mirrors=frozenset(),
                    updated_ts=ts,
                )
                self._persist_unlocked()
                raise QuestionRevokedError(
                    qid,
                    expected_generation=record.generation,
                    current_generation=cur_gen,
                )

            if live_rev != record.evidence_revision:
                self._questions[qid] = replace(
                    record,
                    status=QuestionStatus.STALE,
                    stale_head_revision=live_rev,
                    mirrors=frozenset(),
                    updated_ts=ts,
                )
                self._persist_unlocked()
                raise QuestionStaleError(
                    qid,
                    expected_revision=record.evidence_revision,
                    live_evidence_revision=live_rev,
                )

            if resp not in record.permitted_responses:
                raise InvalidResponseError(
                    qid,
                    response=resp,
                    permitted_responses=record.permitted_responses,
                )

            # 5. Atomic commit: receipt + two independent durable deliveries + close all mirrors.
            answer_id = _deterministic_answer_id(qid, sub_id)
            receipt = AnswerReceipt(
                answer_id=answer_id,
                submit_id=sub_id,
                question_id=qid,
                decision_key=record.decision_key,
                response=resp,
                caller_scope=scope,
                evidence_revision=record.evidence_revision,
                generation=record.generation,
                answered_ts=ts,
                view_id=view_clean,
            )

            task_key = _task_recipient_key(record.task_id)
            host_key = _host_recipient_key(record.originating_host)
            deliveries = dict(record.deliveries)
            for role, recipient_key in (("task", task_key), ("host", host_key)):
                existing_delivery = deliveries.get(recipient_key)
                if existing_delivery is not None and existing_delivery.answer_id == answer_id:
                    continue
                deliveries[recipient_key] = DeliveryRecord(
                    delivery_id=_deterministic_delivery_id(answer_id, recipient_key),
                    answer_id=answer_id,
                    question_id=qid,
                    recipient=role,
                    recipient_key=recipient_key,
                    response=resp,
                    status=DeliveryStatus.PENDING,
                    created_ts=ts,
                )

            committed = replace(
                record,
                status=QuestionStatus.ANSWERED,
                mirrors=frozenset(),
                answer_receipt=receipt,
                deliveries=deliveries,
                updated_ts=ts,
            )
            self._questions[qid] = committed
            self._submit_index[sub_id] = qid
            self._persist_unlocked()
            return receipt

    def _resolve_recipient_key_unlocked(
        self, record: QuestionRecord, recipient: str
    ) -> str:
        clean = _require_nonempty_str(recipient, "recipient")
        if clean == "task":
            return _task_recipient_key(record.task_id)
        if clean == "host":
            return _host_recipient_key(record.originating_host)
        return clean

    def ack_delivery(
        self,
        question_id: str,
        recipient: str,
        *,
        acked_by: str | None = None,
        now_ts: float | None = None,
    ) -> DeliveryRecord:
        """Acknowledge a durable delivery independently and idempotently."""
        qid = _require_nonempty_str(question_id, "question_id")
        acked_by_clean = _normalize_optional_str(acked_by, "acked_by")
        ts = _resolve_now_ts(now_ts)

        with self._lock:
            record = self._questions.get(qid)
            if record is None:
                raise QuestionNotFoundError(qid)
            key = self._resolve_recipient_key_unlocked(record, recipient)
            delivery = record.deliveries.get(key)
            if delivery is None:
                raise DeliveryNotFoundError(qid, recipient)
            if delivery.status is DeliveryStatus.ACKNOWLEDGED:
                return delivery

            acked = replace(
                delivery,
                status=DeliveryStatus.ACKNOWLEDGED,
                acked_ts=ts,
                acked_by=acked_by_clean,
            )
            new_deliveries = dict(record.deliveries)
            new_deliveries[key] = acked
            self._questions[qid] = replace(
                record,
                deliveries=new_deliveries,
                updated_ts=ts,
            )
            self._persist_unlocked()
            return acked

    def register_mirror(
        self,
        question_id: str,
        view_id: str,
        *,
        now_ts: float | None = None,
    ) -> QuestionRecord:
        """Attach an open view mirror to an active question."""
        qid = _require_nonempty_str(question_id, "question_id")
        vid = _require_nonempty_str(view_id, "view_id")
        ts = _resolve_now_ts(now_ts)

        with self._lock:
            record = self._questions.get(qid)
            if record is None:
                raise QuestionNotFoundError(qid)
            if not record.is_active:
                raise QuestionClosedError(
                    qid, status=record.status, superseded_by=record.superseded_by
                )
            updated = replace(
                record,
                mirrors=record.mirrors | {vid},
                dismissed_placements=record.dismissed_placements - {vid},
                updated_ts=ts,
            )
            self._questions[qid] = updated
            self._persist_unlocked()
            return updated.snapshot()

    def defer_question(
        self,
        question_id: str,
        *,
        reason: str | None = None,
        now_ts: float | None = None,
    ) -> QuestionRecord:
        """Mark an active question ``DEFERRED`` while preserving its original deadline."""
        qid = _require_nonempty_str(question_id, "question_id")
        reason_clean = _normalize_optional_str(reason, "reason")
        ts = _resolve_now_ts(now_ts)

        with self._lock:
            record = self._questions.get(qid)
            if record is None:
                raise QuestionNotFoundError(qid)
            if not record.is_active:
                raise QuestionClosedError(
                    qid, status=record.status, superseded_by=record.superseded_by
                )
            updated = replace(
                record,
                status=QuestionStatus.DEFERRED,
                defer_reason=reason_clean if reason_clean is not None else record.defer_reason,
                updated_ts=ts,
            )
            self._questions[qid] = updated
            self._persist_unlocked()
            return updated.snapshot()

    def dismiss_placement(
        self,
        question_id: str,
        placement_id: str,
        *,
        now_ts: float | None = None,
    ) -> QuestionRecord:
        """Hide one view placement without answering or closing the question."""
        qid = _require_nonempty_str(question_id, "question_id")
        pid = _require_nonempty_str(placement_id, "placement_id")
        ts = _resolve_now_ts(now_ts)

        with self._lock:
            record = self._questions.get(qid)
            if record is None:
                raise QuestionNotFoundError(qid)
            if not record.is_active:
                raise QuestionClosedError(
                    qid, status=record.status, superseded_by=record.superseded_by
                )
            updated = replace(
                record,
                mirrors=record.mirrors - {pid},
                dismissed_placements=record.dismissed_placements | {pid},
                updated_ts=ts,
            )
            self._questions[qid] = updated
            self._persist_unlocked()
            return updated.snapshot()

    def supersede_question(
        self,
        question_id: str,
        *,
        superseded_by: str | None = None,
        now_ts: float | None = None,
    ) -> QuestionRecord:
        """Mark an active question ``SUPERSEDED`` and close all open mirrors."""
        qid = _require_nonempty_str(question_id, "question_id")
        replacement = _normalize_optional_str(superseded_by, "superseded_by")
        ts = _resolve_now_ts(now_ts)

        with self._lock:
            record = self._questions.get(qid)
            if record is None:
                raise QuestionNotFoundError(qid)
            if record.status is QuestionStatus.SUPERSEDED and record.superseded_by == replacement:
                return record.snapshot()
            if not record.is_active:
                raise QuestionClosedError(
                    qid, status=record.status, superseded_by=record.superseded_by
                )
            updated = replace(
                record,
                status=QuestionStatus.SUPERSEDED,
                superseded_by=replacement,
                mirrors=frozenset(),
                updated_ts=ts,
            )
            self._questions[qid] = updated
            self._persist_unlocked()
            return updated.snapshot()

    def revoke_generation(
        self,
        run_id: str,
        generation: int,
        *,
        workspace_id: str | None = None,
        now_ts: float | None = None,
    ) -> tuple[QuestionRecord, ...]:
        """Revoke all active questions for ``(run_id, generation)``."""
        run_clean = _require_nonempty_str(run_id, "run_id")
        gen_clean = _require_nonneg_int(generation, "generation")
        ws_clean = _normalize_optional_str(workspace_id, "workspace_id")
        ts = _resolve_now_ts(now_ts)

        with self._lock:
            revoked: list[QuestionRecord] = []
            for qid, record in self._questions.items():
                if not record.is_active:
                    continue
                if record.run_id != run_clean or record.generation != gen_clean:
                    continue
                if ws_clean is not None and record.workspace_id != ws_clean:
                    continue
                updated = replace(
                    record,
                    status=QuestionStatus.REVOKED,
                    mirrors=frozenset(),
                    updated_ts=ts,
                )
                self._questions[qid] = updated
                revoked.append(updated.snapshot())
            if revoked:
                self._persist_unlocked()
            return tuple(revoked)

    def expire_overdue(self, *, now_ts: float | None = None) -> tuple[QuestionRecord, ...]:
        """Expire all active questions whose deadline has passed."""
        ts = _resolve_now_ts(now_ts)
        with self._lock:
            expired: list[QuestionRecord] = []
            for qid, record in self._questions.items():
                if record.is_active and ts > record.deadline_ts:
                    updated = replace(
                        record,
                        status=QuestionStatus.EXPIRED,
                        mirrors=frozenset(),
                        updated_ts=ts,
                    )
                    self._questions[qid] = updated
                    expired.append(updated.snapshot())
            if expired:
                self._persist_unlocked()
            return tuple(expired)

    def get_question(self, question_id: str) -> QuestionRecord | None:
        qid = _require_nonempty_str(question_id, "question_id")
        with self._lock:
            record = self._questions.get(qid)
            return None if record is None else record.snapshot()

    def list_questions(
        self,
        *,
        status: QuestionStatus | Iterable[QuestionStatus] | None = None,
        workspace_id: str | None = None,
        run_id: str | None = None,
        active_only: bool = False,
    ) -> tuple[QuestionRecord, ...]:
        status_filter: frozenset[QuestionStatus] | None
        if status is None:
            status_filter = None
        elif isinstance(status, QuestionStatus):
            status_filter = frozenset({status})
        else:
            status_filter = frozenset(status)

        with self._lock:
            result: list[QuestionRecord] = []
            for record in sorted(
                self._questions.values(),
                key=lambda item: (item.created_ts, item.question_id),
            ):
                if active_only and not record.is_active:
                    continue
                if status_filter is not None and record.status not in status_filter:
                    continue
                if workspace_id is not None and record.workspace_id != workspace_id:
                    continue
                if run_id is not None and record.run_id != run_id:
                    continue
                result.append(record.snapshot())
            return tuple(result)

    def pending_deliveries(
        self,
        *,
        recipient: str | None = None,
        question_id: str | None = None,
    ) -> tuple[DeliveryRecord, ...]:
        """List unacknowledged durable deliveries, optionally filtered by recipient."""
        recipient_filter = _normalize_optional_str(recipient, "recipient")
        qid_filter = _normalize_optional_str(question_id, "question_id")
        with self._lock:
            items: list[DeliveryRecord] = []
            for record in sorted(
                self._questions.values(),
                key=lambda item: (item.created_ts, item.question_id),
            ):
                if qid_filter is not None and record.question_id != qid_filter:
                    continue
                for delivery in sorted(
                    record.deliveries.values(),
                    key=lambda item: (item.created_ts, item.recipient_key),
                ):
                    if delivery.status is not DeliveryStatus.PENDING:
                        continue
                    if recipient_filter is not None and recipient_filter not in (
                        delivery.recipient,
                        delivery.recipient_key,
                    ):
                        continue
                    items.append(delivery)
            return tuple(items)


# ---------------------------------------------------------------- InterruptionScheduler


@dataclass(frozen=True, slots=True)
class TrackedTaskStatus:
    """Status of a task tracked alongside manager interruptions."""

    task_id: str
    description: str
    status: Literal["continuing", "blocked"] = "continuing"
    blocked_by_decision_key: str | None = None
    blocked_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "description": self.description,
            "status": self.status,
            "blocked_by_decision_key": self.blocked_by_decision_key,
            "blocked_reason": self.blocked_reason,
        }


@dataclass(frozen=True, slots=True)
class BlockedReason:
    """Structured explanation for why a task or decision is blocked."""

    decision_key: str
    reason: str
    task_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_key": self.decision_key,
            "reason": self.reason,
            "task_id": self.task_id,
        }


@dataclass(frozen=True, slots=True)
class RecapItem:
    """One pending or deferred question surfaced in a manager recap."""

    decision_key: str
    question_id: str | None
    status: QuestionStatus
    prompt: str
    consequence: str
    sources: tuple[str, ...]
    deadline_ts: float
    urgent: bool
    blocked_task_ids: tuple[str, ...] = ()
    blocked_reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_key": self.decision_key,
            "question_id": self.question_id,
            "status": self.status.value,
            "prompt": self.prompt,
            "consequence": self.consequence,
            "sources": list(self.sources),
            "deadline_ts": self.deadline_ts,
            "urgent": self.urgent,
            "blocked_task_ids": list(self.blocked_task_ids),
            "blocked_reasons": list(self.blocked_reasons),
        }


@dataclass(frozen=True, slots=True)
class RecapSummary:
    """Structured manager recap of open questions, continuing tasks, and blockers."""

    policy: InterruptionPolicy
    generated_ts: float
    pending_questions: tuple[RecapItem, ...]
    deferred_questions: tuple[RecapItem, ...]
    continuing_tasks: tuple[TrackedTaskStatus, ...]
    blocked_reasons: tuple[BlockedReason, ...]
    emitted_alert_count: int
    suppressed_alert_count: int

    @property
    def all_open_questions(self) -> tuple[RecapItem, ...]:
        return self.pending_questions + self.deferred_questions

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy.value,
            "generated_ts": self.generated_ts,
            "pending_questions": [item.to_dict() for item in self.pending_questions],
            "deferred_questions": [item.to_dict() for item in self.deferred_questions],
            "continuing_tasks": [task.to_dict() for task in self.continuing_tasks],
            "blocked_reasons": [item.to_dict() for item in self.blocked_reasons],
            "emitted_alert_count": self.emitted_alert_count,
            "suppressed_alert_count": self.suppressed_alert_count,
        }


@dataclass(frozen=True, slots=True)
class InterruptionDecision:
    """Decision returned when a side agent triggers a manager interruption prompt."""

    decision_key: str
    question_id: str | None
    action: InterruptionAction
    emitted_alert: bool
    deduplicated: bool
    effective_deadline_ts: float
    sources: tuple[str, ...]
    reason: str


@dataclass(slots=True)
class _ScheduledEntry:
    decision_key: str
    question_id: str | None
    prompt: str
    consequence: str
    deadline_ts: float
    status: QuestionStatus
    urgent: bool
    sources: list[str]
    blocked_task_ids: list[str]
    blocked_reasons: list[str]
    alerted: bool
    created_ts: float


class InterruptionScheduler:
    """Manager interruption coordinator supporting QUIET, BATCH, and ASK_NOW."""

    def __init__(
        self,
        policy: InterruptionPolicy = InterruptionPolicy.ASK_NOW,
        *,
        in_focus: bool = False,
        store: QuestionStore | None = None,
    ) -> None:
        if not isinstance(policy, InterruptionPolicy):
            raise QuestionRouterError(f"Unsupported interruption policy {policy!r}.")
        self._lock = threading.Lock()
        self._policy = policy
        self._in_focus = bool(in_focus)
        self._store = store
        self._entries: dict[str, _ScheduledEntry] = {}
        self._tasks: dict[str, TrackedTaskStatus] = {}
        self._emitted_alert_count = 0
        self._suppressed_alert_count = 0

    @property
    def policy(self) -> InterruptionPolicy:
        with self._lock:
            return self._policy

    def set_policy(self, policy: InterruptionPolicy) -> None:
        if not isinstance(policy, InterruptionPolicy):
            raise QuestionRouterError(f"Unsupported interruption policy {policy!r}.")
        with self._lock:
            self._policy = policy

    @property
    def in_focus(self) -> bool:
        with self._lock:
            return self._in_focus

    def set_focus(self, in_focus: bool) -> None:
        with self._lock:
            self._in_focus = bool(in_focus)

    @property
    def emitted_alert_count(self) -> int:
        with self._lock:
            return self._emitted_alert_count

    @property
    def suppressed_alert_count(self) -> int:
        with self._lock:
            return self._suppressed_alert_count

    def register_task(
        self,
        task_id: str,
        description: str,
        *,
        blocked_by_decision_key: str | None = None,
        blocked_reason: str | None = None,
    ) -> TrackedTaskStatus:
        """Register or update a tracked task as continuing or blocked."""
        tid = _require_nonempty_str(task_id, "task_id")
        desc = _require_nonempty_str(description, "description")
        blocker_key = _normalize_optional_str(
            blocked_by_decision_key, "blocked_by_decision_key"
        )
        blocker_reason = _normalize_optional_str(blocked_reason, "blocked_reason")
        status: Literal["continuing", "blocked"] = (
            "blocked" if blocker_key is not None else "continuing"
        )
        tracked = TrackedTaskStatus(
            task_id=tid,
            description=desc,
            status=status,
            blocked_by_decision_key=blocker_key,
            blocked_reason=blocker_reason,
        )
        with self._lock:
            self._tasks[tid] = tracked
        return tracked

    def resolve_decision(self, decision_key: str) -> None:
        """Clear a resolved decision and mark tasks blocked solely on it as continuing."""
        key = _require_nonempty_str(decision_key, "decision_key")
        with self._lock:
            self._entries.pop(key, None)
            for tid, task in list(self._tasks.items()):
                if task.blocked_by_decision_key == key:
                    self._tasks[tid] = TrackedTaskStatus(
                        task_id=task.task_id,
                        description=task.description,
                        status="continuing",
                        blocked_by_decision_key=None,
                        blocked_reason=None,
                    )

    def submit_prompt(
        self,
        *,
        decision_key: str,
        source_agent: str,
        prompt: str,
        consequence: str,
        deadline_ts: float,
        question_id: str | None = None,
        urgent: bool = False,
        in_focus: bool | None = None,
        blocked_task_id: str | None = None,
        blocked_reason: str | None = None,
        now_ts: float | None = None,
    ) -> InterruptionDecision:
        """Evaluate a prompt trigger under the active policy and deduplication rules."""
        key = _require_nonempty_str(decision_key, "decision_key")
        agent = _require_nonempty_str(source_agent, "source_agent")
        prompt_clean = _require_nonempty_str(prompt, "prompt")
        consequence_clean = _require_nonempty_str(consequence, "consequence")
        deadline_clean = _require_finite_ts(deadline_ts, "deadline_ts")
        qid = _normalize_optional_str(question_id, "question_id")
        btask = _normalize_optional_str(blocked_task_id, "blocked_task_id")
        breason = _normalize_optional_str(blocked_reason, "blocked_reason")
        ts = _resolve_now_ts(now_ts)

        defer_in_store: tuple[str, str] | None = None

        with self._lock:
            existing = self._entries.get(key)
            if existing is not None:
                # Deduplicate simultaneous / grouped retries; NEVER interrupt twice or extend deadline!
                if agent not in existing.sources:
                    existing.sources.append(agent)
                if qid is not None and existing.question_id is None:
                    existing.question_id = qid
                if btask is not None and btask not in existing.blocked_task_ids:
                    existing.blocked_task_ids.append(btask)
                if breason is not None and breason not in existing.blocked_reasons:
                    existing.blocked_reasons.append(breason)
                self._suppressed_alert_count += 1
                return InterruptionDecision(
                    decision_key=key,
                    question_id=existing.question_id,
                    action=InterruptionAction.SUPPRESSED_DUPLICATE,
                    emitted_alert=False,
                    deduplicated=True,
                    effective_deadline_ts=existing.deadline_ts,
                    sources=tuple(existing.sources),
                    reason=(
                        f"Deduplicated trigger from {agent!r} for active decision {key!r}; "
                        f"original deadline {existing.deadline_ts} preserved."
                    ),
                )

            effective_focus = self._in_focus if in_focus is None else bool(in_focus)
            policy = self._policy

            if policy is InterruptionPolicy.QUIET:
                action = InterruptionAction.DEFERRED_QUIET
                emitted = False
                entry_status = QuestionStatus.DEFERRED
                reason = "Quiet policy defers all interruptions to recap."
            elif policy is InterruptionPolicy.BATCH:
                if effective_focus:
                    action = InterruptionAction.DEFERRED_FOCUS
                    emitted = False
                    entry_status = QuestionStatus.DEFERRED
                    reason = "Active focus suppressed prompt into recap batch."
                elif urgent:
                    action = InterruptionAction.INTERRUPT_NOW
                    emitted = True
                    entry_status = QuestionStatus.PENDING
                    reason = "Urgent prompt interrupted immediately outside active focus."
                else:
                    action = InterruptionAction.BATCHED
                    emitted = False
                    entry_status = QuestionStatus.DEFERRED
                    reason = "Batch policy queued non-urgent prompt for grouped recap."
            else:
                # InterruptionPolicy.ASK_NOW
                if effective_focus and not urgent:
                    action = InterruptionAction.DEFERRED_FOCUS
                    emitted = False
                    entry_status = QuestionStatus.DEFERRED
                    reason = "Active focus deferred non-urgent prompt to recap."
                else:
                    action = InterruptionAction.INTERRUPT_NOW
                    emitted = True
                    entry_status = QuestionStatus.PENDING
                    reason = "Ask-now policy emitted immediate operator alert."

            entry = _ScheduledEntry(
                decision_key=key,
                question_id=qid,
                prompt=prompt_clean,
                consequence=consequence_clean,
                deadline_ts=deadline_clean,
                status=entry_status,
                urgent=bool(urgent),
                sources=[agent],
                blocked_task_ids=[btask] if btask is not None else [],
                blocked_reasons=[breason] if breason is not None else [],
                alerted=emitted,
                created_ts=ts,
            )
            self._entries[key] = entry
            if emitted:
                self._emitted_alert_count += 1
            else:
                self._suppressed_alert_count += 1
                if self._store is not None and qid is not None:
                    defer_in_store = (qid, reason)

        if defer_in_store is not None and self._store is not None:
            target_qid, defer_reason = defer_in_store
            stored = self._store.get_question(target_qid)
            if stored is not None and stored.is_active:
                self._store.defer_question(target_qid, reason=defer_reason, now_ts=ts)

        return InterruptionDecision(
            decision_key=key,
            question_id=qid,
            action=action,
            emitted_alert=emitted,
            deduplicated=False,
            effective_deadline_ts=deadline_clean,
            sources=(agent,),
            reason=reason,
        )

    def flush_batch(
        self,
        *,
        in_focus: bool | None = None,
        now_ts: float | None = None,
    ) -> tuple[RecapItem, ...]:
        """Emit one grouped alert for un-alerted deferred prompts when allowed by policy."""
        _ = _resolve_now_ts(now_ts)
        with self._lock:
            effective_focus = self._in_focus if in_focus is None else bool(in_focus)
            if self._policy is InterruptionPolicy.QUIET or effective_focus:
                return ()
            items: list[RecapItem] = []
            for entry in sorted(
                self._entries.values(),
                key=lambda item: (item.created_ts, item.decision_key),
            ):
                if entry.alerted:
                    continue
                entry.alerted = True
                items.append(
                    RecapItem(
                        decision_key=entry.decision_key,
                        question_id=entry.question_id,
                        status=entry.status,
                        prompt=entry.prompt,
                        consequence=entry.consequence,
                        sources=tuple(entry.sources),
                        deadline_ts=entry.deadline_ts,
                        urgent=entry.urgent,
                        blocked_task_ids=tuple(entry.blocked_task_ids),
                        blocked_reasons=tuple(entry.blocked_reasons),
                    )
                )
            if items:
                self._emitted_alert_count += 1
            return tuple(items)

    def build_recap(self, *, now_ts: float | None = None) -> RecapSummary:
        """Generate a structured recap of open questions, continuing tasks, and blockers."""
        ts = _resolve_now_ts(now_ts)
        store_questions: dict[str, QuestionRecord] = {}
        if self._store is not None:
            for record in self._store.list_questions():
                store_questions[record.question_id] = record

        with self._lock:
            pending_items: list[RecapItem] = []
            deferred_items: list[RecapItem] = []
            blocked_entries: list[BlockedReason] = []
            active_decision_keys: set[str] = set()
            seen_question_ids: set[str] = set()

            for entry in sorted(
                self._entries.values(),
                key=lambda item: (item.created_ts, item.decision_key),
            ):
                status = entry.status
                if entry.question_id is not None and entry.question_id in store_questions:
                    stored = store_questions[entry.question_id]
                    if not stored.is_active:
                        continue
                    status = stored.status
                    seen_question_ids.add(stored.question_id)

                active_decision_keys.add(entry.decision_key)
                recap_item = RecapItem(
                    decision_key=entry.decision_key,
                    question_id=entry.question_id,
                    status=status,
                    prompt=entry.prompt,
                    consequence=entry.consequence,
                    sources=tuple(entry.sources),
                    deadline_ts=entry.deadline_ts,
                    urgent=entry.urgent,
                    blocked_task_ids=tuple(entry.blocked_task_ids),
                    blocked_reasons=tuple(entry.blocked_reasons),
                )
                if status is QuestionStatus.PENDING:
                    pending_items.append(recap_item)
                else:
                    deferred_items.append(recap_item)

                for idx, breason in enumerate(entry.blocked_reasons):
                    btask = (
                        entry.blocked_task_ids[idx]
                        if idx < len(entry.blocked_task_ids)
                        else None
                    )
                    blocked_entries.append(
                        BlockedReason(
                            decision_key=entry.decision_key,
                            reason=breason,
                            task_id=btask,
                        )
                    )

            # Surface any active store questions not directly submitted through the scheduler.
            for record in sorted(
                store_questions.values(),
                key=lambda item: (item.created_ts, item.question_id),
            ):
                if not record.is_active or record.question_id in seen_question_ids:
                    continue
                if record.decision_key in active_decision_keys:
                    continue
                active_decision_keys.add(record.decision_key)
                recap_item = RecapItem(
                    decision_key=record.decision_key,
                    question_id=record.question_id,
                    status=record.status,
                    prompt=record.prompt,
                    consequence=record.consequence,
                    sources=(record.calling_agent,),
                    deadline_ts=record.deadline_ts,
                    urgent=False,
                    blocked_task_ids=(record.task_id,),
                    blocked_reasons=(record.defer_reason,) if record.defer_reason else (),
                )
                if record.status is QuestionStatus.PENDING:
                    pending_items.append(recap_item)
                else:
                    deferred_items.append(recap_item)

            continuing_tasks: list[TrackedTaskStatus] = []
            existing_block_pairs = {
                (item.decision_key, item.task_id, item.reason) for item in blocked_entries
            }
            for task in sorted(self._tasks.values(), key=lambda item: item.task_id):
                if (
                    task.status == "blocked"
                    and task.blocked_by_decision_key in active_decision_keys
                ):
                    reason = task.blocked_reason or (
                        f"Waiting on decision {task.blocked_by_decision_key!r}."
                    )
                    pair = (task.blocked_by_decision_key, task.task_id, reason)
                    if pair not in existing_block_pairs:
                        existing_block_pairs.add(pair)
                        blocked_entries.append(
                            BlockedReason(
                                decision_key=task.blocked_by_decision_key,
                                reason=reason,
                                task_id=task.task_id,
                            )
                        )
                else:
                    continuing_tasks.append(
                        TrackedTaskStatus(
                            task_id=task.task_id,
                            description=task.description,
                            status="continuing",
                            blocked_by_decision_key=None,
                            blocked_reason=None,
                        )
                    )

            return RecapSummary(
                policy=self._policy,
                generated_ts=ts,
                pending_questions=tuple(pending_items),
                deferred_questions=tuple(deferred_items),
                continuing_tasks=tuple(continuing_tasks),
                blocked_reasons=tuple(blocked_entries),
                emitted_alert_count=self._emitted_alert_count,
                suppressed_alert_count=self._suppressed_alert_count,
            )
