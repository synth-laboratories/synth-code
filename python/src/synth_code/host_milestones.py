"""Typed host milestone ingest and degraded/blocked/late agent recovery projection.

Implements:
- Strict typed ingest for host-originated milestones (``kickoff`` and ``draft_ready``)
  with owner-policy validation, monotonic host-position tracking, explicit resync
  checkpoints, transport-independent deduplication, atomic durable wake intents, and
  declined-checkpoint receipts.
- Closed recovery-state projection and deterministic cross-surface rendering for
  degraded, blocked, late, unresolved-settlement, and revoked agent work.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

__all__ = [
    "CLOSED_STATE_LABELS",
    "SAFE_ACTIONS_BY_STATE",
    "AgentWorkStatus",
    "BindingStatus",
    "CommittedMilestone",
    "DeclinedCheckpointReceipt",
    "DegradedState",
    "HeadCheckpoint",
    "HostMilestoneError",
    "HostMilestonePacket",
    "IngestOutcome",
    "InvalidMilestonePacketError",
    "MilestoneBinding",
    "MilestoneBindingError",
    "MilestoneConflictError",
    "MilestoneIngestStore",
    "MilestoneKind",
    "MilestoneStoreCorruptError",
    "RecoveryAction",
    "ResyncCheckpoint",
    "SelfOriginatedEventError",
    "StaleHeadDetail",
    "StaleHostPositionError",
    "UnsupportedMilestoneKindError",
    "WakeIntent",
    "parse_milestone_kind",
    "project_declined_checkpoint",
    "project_recovery_status",
    "render_recovery_summary",
    "step_identity_for",
]

_STORE_SCHEMA = "synth.host-milestones.v1"
_store_version = 1
_DEFAULT_FILENAME = "host_milestones.json"
_HOST_ORIGIN = "host"
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_VALID_WAKE_STATES = frozenset({"pending", "dispatched", "completed", "declined", "superseded"})
_VALID_HEAD_SOURCES = frozenset({"milestone", "resync"})


class MilestoneKind(StrEnum):
    """Closed set of typed host milestone kinds accepted for wake scheduling."""

    KICKOFF = "kickoff"
    DRAFT_READY = "draft_ready"


class BindingStatus(StrEnum):
    """Lifecycle state of an owner-approved host milestone binding."""

    ACTIVE = "active"
    REVOKED = "revoked"


class DegradedState(StrEnum):
    """Closed set of operational states for side-agent and host-coupled work."""

    HEALTHY = "healthy"
    ROUTE_UNAVAILABLE = "route_unavailable"
    BLOCKED_ON_HUMAN = "blocked_on_human"
    WAKE_DECLINED = "wake_declined"
    LATE_RESULT = "late_result"
    UNRESOLVED_SETTLEMENT = "unresolved_settlement"
    REVOKED = "revoked"


class RecoveryAction(StrEnum):
    """Closed set of safe recovery actions surfaced to operators and hosts."""

    NONE = "none"
    RETRY_WITH_NEW_ID = "retry_with_new_id"
    RECONCILE_SETTLEMENT = "reconcile_settlement"
    ANSWER_QUESTION = "answer_question"
    SWITCH_ROUTE = "switch_route"
    DISMISS_STALE = "dismiss_stale"
    EXPLICIT_RESYNC = "explicit_resync"
    REBIND_OWNER = "rebind_owner"


CLOSED_STATE_LABELS: dict[DegradedState, str] = {
    DegradedState.HEALTHY: "healthy",
    DegradedState.ROUTE_UNAVAILABLE: "route unavailable",
    DegradedState.BLOCKED_ON_HUMAN: "blocked on human",
    DegradedState.WAKE_DECLINED: "wake declined",
    DegradedState.LATE_RESULT: "late result",
    DegradedState.UNRESOLVED_SETTLEMENT: "unresolved settlement",
    DegradedState.REVOKED: "revoked",
}

SAFE_ACTIONS_BY_STATE: dict[DegradedState, tuple[RecoveryAction, ...]] = {
    DegradedState.HEALTHY: (RecoveryAction.NONE,),
    DegradedState.ROUTE_UNAVAILABLE: (
        RecoveryAction.SWITCH_ROUTE,
        RecoveryAction.RETRY_WITH_NEW_ID,
    ),
    DegradedState.BLOCKED_ON_HUMAN: (RecoveryAction.ANSWER_QUESTION,),
    DegradedState.WAKE_DECLINED: (
        RecoveryAction.RETRY_WITH_NEW_ID,
        RecoveryAction.EXPLICIT_RESYNC,
    ),
    DegradedState.LATE_RESULT: (
        RecoveryAction.DISMISS_STALE,
        RecoveryAction.EXPLICIT_RESYNC,
    ),
    DegradedState.UNRESOLVED_SETTLEMENT: (RecoveryAction.RECONCILE_SETTLEMENT,),
    DegradedState.REVOKED: (RecoveryAction.REBIND_OWNER,),
}

_DEFAULT_REASON_BY_STATE: dict[DegradedState, str] = {
    DegradedState.HEALTHY: "healthy",
    DegradedState.ROUTE_UNAVAILABLE: "route_unavailable",
    DegradedState.BLOCKED_ON_HUMAN: "blocked_on_human",
    DegradedState.WAKE_DECLINED: "wake_declined",
    DegradedState.LATE_RESULT: "late_result_superseded",
    DegradedState.UNRESOLVED_SETTLEMENT: "unresolved_settlement",
    DegradedState.REVOKED: "binding_revoked",
}

_DEFAULT_SUMMARY_BY_STATE: dict[DegradedState, str] = {
    DegradedState.HEALTHY: "Work is active and on the current head.",
    DegradedState.ROUTE_UNAVAILABLE: "Assigned model route is unavailable; other work continues.",
    DegradedState.BLOCKED_ON_HUMAN: "Waiting on a human answer before continuing this task.",
    DegradedState.WAKE_DECLINED: "Host milestone wake was declined and recorded with a receipt.",
    DegradedState.LATE_RESULT: "Result arrived after the head advanced and was not applied.",
    DegradedState.UNRESOLVED_SETTLEMENT: "Settlement is unresolved; reconcile before scheduling new work.",
    DegradedState.REVOKED: "Host binding was revoked; owner rebind is required.",
}


# ---------------------------------------------------------------- errors


class HostMilestoneError(ValueError):
    """Base typed refusal for host milestone ingest and recovery projection."""

    code: str = "host_milestone_error"

    def __init__(
        self,
        detail: str,
        *,
        code: str | None = None,
        receipt_id: str | None = None,
    ) -> None:
        if code is not None:
            self.code = code
        self.detail = detail
        self.receipt_id = receipt_id
        super().__init__(f"{self.code}: {detail}")

    def to_payload(self) -> dict[str, Any]:
        data: dict[str, Any] = {"code": self.code, "detail": self.detail}
        if self.receipt_id is not None:
            data["receipt_id"] = self.receipt_id
        return data


class UnsupportedMilestoneKindError(HostMilestoneError):
    """Raised when a host packet carries a non-milestone or generic progress kind."""

    code = "unsupported_milestone_kind"


class SelfOriginatedEventError(HostMilestoneError):
    """Raised when a milestone packet originates from an advisor/synth/non-host actor."""

    code = "self_originated_event"


class InvalidMilestonePacketError(HostMilestoneError):
    """Raised when a milestone packet fails schema or field validation."""

    code = "invalid_milestone_packet"


class MilestoneBindingError(HostMilestoneError):
    """Raised when binding state, generation, thread, or owner policy rejects ingest."""

    code = "milestone_binding_invalid"


class StaleHostPositionError(HostMilestoneError):
    """Raised when a new milestone has a regressed or non-monotonic host_position."""

    code = "stale_host_position"


class MilestoneConflictError(HostMilestoneError):
    """Raised when a duplicate host_event_id arrives with conflicting semantic payload."""

    code = "milestone_conflict"


class MilestoneStoreCorruptError(HostMilestoneError):
    """Raised when the on-disk milestone store cannot be safely read or validated."""

    code = "milestone_store_corrupt"


# ---------------------------------------------------------------- helpers


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _require_non_empty_str(value: Any, *, field: str, error_cls: type[HostMilestoneError] = InvalidMilestonePacketError) -> str:
    if not isinstance(value, str) or not value.strip():
        raise error_cls(f"{field} must be a non-empty string")
    return value.strip()


def _optional_non_empty_str(
    value: Any,
    *,
    field: str,
    error_cls: type[HostMilestoneError] = InvalidMilestonePacketError,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise error_cls(f"{field} must be a non-empty string when provided")
    return value.strip()


def _require_int(
    value: Any,
    *,
    field: str,
    minimum: int = 0,
    error_cls: type[HostMilestoneError] = InvalidMilestonePacketError,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise error_cls(f"{field} must be an integer >= {minimum}")
    return value


def _normalize_evidence_refs(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise InvalidMilestonePacketError("approved_evidence_refs must be a sequence of non-empty strings")
    items: list[str] = []
    for entry in raw:
        items.append(_require_non_empty_str(entry, field="approved_evidence_refs item"))
    return tuple(items)


def _normalize_string_sequence(raw: Any, *, field: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise InvalidMilestonePacketError(f"{field} must be a sequence of non-empty strings")
    return tuple(_require_non_empty_str(item, field=f"{field} item") for item in raw)


def parse_milestone_kind(raw: Any) -> MilestoneKind:
    """Parse and strictly validate a typed host milestone kind."""
    if isinstance(raw, MilestoneKind):
        return raw
    if isinstance(raw, str):
        candidate = raw.strip()
        try:
            return MilestoneKind(candidate)
        except ValueError:
            pass
    raise UnsupportedMilestoneKindError(
        f"milestone kind {raw!r} is not supported; expected 'kickoff' or 'draft_ready'"
    )


def step_identity_for(run_id: str, generation: int, host_event_id: str) -> str:
    """Derive a session-scoped internal step identity from (run_id, generation, host_event_id)."""
    clean_run = _require_non_empty_str(run_id, field="run_id")
    clean_gen = _require_int(generation, field="generation", minimum=1)
    clean_event = _require_non_empty_str(host_event_id, field="host_event_id")
    canonical = json.dumps([clean_run, clean_gen, clean_event], ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"step-{digest}"


def _wake_intent_id_for(run_id: str, binding_id: str, generation: int, host_event_id: str) -> str:
    canonical = json.dumps(
        [run_id, binding_id, generation, host_event_id], ensure_ascii=False, separators=(",", ":")
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"wake-{digest}"


def _dedup_storage_key(binding_id: str, generation: int, host_event_id: str) -> str:
    return json.dumps([binding_id, generation, host_event_id], ensure_ascii=False, separators=(",", ":"))


def _head_storage_key(binding_id: str, generation: int) -> str:
    return json.dumps([binding_id, generation], ensure_ascii=False, separators=(",", ":"))


def _reject_json_constant(token: str) -> Any:
    raise MilestoneStoreCorruptError(f"disallowed JSON constant {token!r}")


def _fsync_directory(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    dir_fd = os.open(directory, flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _ensure_parent_dir(parent: Path) -> None:
    try:
        info = os.lstat(parent)
    except FileNotFoundError:
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = os.lstat(parent)
    except OSError as error:
        raise MilestoneStoreCorruptError(f"unable to inspect store directory: {error}") from error
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise MilestoneStoreCorruptError("store parent path must be a real directory")


def _read_regular_json(path: Path) -> dict[str, Any] | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise MilestoneStoreCorruptError("milestone store path must not be a symlink") from error
        raise MilestoneStoreCorruptError(f"unable to open milestone store: {error}") from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise MilestoneStoreCorruptError("milestone store path must be a regular file")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read()
    finally:
        if fd >= 0:
            os.close(fd)
    try:
        parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except MilestoneStoreCorruptError:
        raise
    except (UnicodeDecodeError, ValueError) as error:
        raise MilestoneStoreCorruptError(f"milestone store JSON is corrupt: {error}") from error
    if not isinstance(parsed, dict):
        raise MilestoneStoreCorruptError("milestone store root must be a JSON object")
    return parsed


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    _ensure_parent_dir(path.parent)
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    except OSError as error:
        raise MilestoneStoreCorruptError(f"unable to inspect store file: {error}") from error
    if existing is not None:
        if stat.S_ISLNK(existing.st_mode):
            raise MilestoneStoreCorruptError("milestone store path must not be a symlink")
        if not stat.S_ISREG(existing.st_mode):
            raise MilestoneStoreCorruptError("milestone store path must be a regular file")

    encoded = (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode(
        "utf-8"
    )
    tmp_path = path.parent / f".{path.name}.{uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(tmp_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
        _fsync_directory(path.parent)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_path)
        raise


# ---------------------------------------------------------------- SUB-235 models


@dataclass(frozen=True, slots=True)
class HostMilestonePacket:
    """Strictly typed host-originated milestone packet (``kickoff`` or ``draft_ready``)."""

    host_event_id: str
    binding_id: str
    generation: int
    kind: MilestoneKind
    thread_id: str
    host_position: int
    emitted_at: str
    origin: str = _HOST_ORIGIN
    turn_id: str | None = None
    approved_evidence_refs: tuple[str, ...] = ()
    subscription_id: str | None = None
    draft_revision: str | None = None
    tree_digest: str | None = None
    file_count: int | None = None

    def __post_init__(self) -> None:
        validated_kind = parse_milestone_kind(self.kind)
        object.__setattr__(self, "kind", validated_kind)

        if not isinstance(self.origin, str) or not self.origin.strip():
            raise InvalidMilestonePacketError("origin must be a non-empty string")
        normalized_origin = self.origin.strip().lower()
        if normalized_origin != _HOST_ORIGIN:
            raise SelfOriginatedEventError(
                f"milestone origin {self.origin!r} is rejected; only host-originated milestones are accepted"
            )
        object.__setattr__(self, "origin", _HOST_ORIGIN)

        object.__setattr__(self, "host_event_id", _require_non_empty_str(self.host_event_id, field="host_event_id"))
        object.__setattr__(self, "binding_id", _require_non_empty_str(self.binding_id, field="binding_id"))
        object.__setattr__(self, "generation", _require_int(self.generation, field="generation", minimum=1))
        object.__setattr__(self, "thread_id", _require_non_empty_str(self.thread_id, field="thread_id"))
        object.__setattr__(self, "turn_id", _optional_non_empty_str(self.turn_id, field="turn_id"))
        object.__setattr__(self, "host_position", _require_int(self.host_position, field="host_position", minimum=0))
        object.__setattr__(self, "emitted_at", _require_non_empty_str(self.emitted_at, field="emitted_at"))
        object.__setattr__(self, "approved_evidence_refs", _normalize_evidence_refs(self.approved_evidence_refs))
        object.__setattr__(
            self, "subscription_id", _optional_non_empty_str(self.subscription_id, field="subscription_id")
        )

        if validated_kind is MilestoneKind.DRAFT_READY:
            revision = _require_non_empty_str(self.draft_revision, field="draft_revision")
            digest = _require_non_empty_str(self.tree_digest, field="tree_digest")
            if not _SHA256_HEX_RE.fullmatch(digest):
                raise InvalidMilestonePacketError("tree_digest must be a 64-character lowercase hex sha256 digest")
            count = _require_int(self.file_count, field="file_count", minimum=0)
            object.__setattr__(self, "draft_revision", revision)
            object.__setattr__(self, "tree_digest", digest)
            object.__setattr__(self, "file_count", count)
        else:
            if self.draft_revision is not None or self.tree_digest is not None or self.file_count is not None:
                raise InvalidMilestonePacketError(
                    "kickoff milestones must not carry draft_revision, tree_digest, or file_count"
                )

    @property
    def dedup_key(self) -> tuple[str, int, str]:
        """Transport-independent deduplication identity."""
        return (self.binding_id, self.generation, self.host_event_id)

    def semantic_payload(self) -> dict[str, Any]:
        """Canonical semantic fields excluding transport-only ``subscription_id``."""
        return {
            "host_event_id": self.host_event_id,
            "binding_id": self.binding_id,
            "generation": self.generation,
            "kind": self.kind.value,
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "host_position": self.host_position,
            "emitted_at": self.emitted_at,
            "origin": self.origin,
            "approved_evidence_refs": list(self.approved_evidence_refs),
            "draft_revision": self.draft_revision,
            "tree_digest": self.tree_digest,
            "file_count": self.file_count,
        }

    def semantic_fingerprint(self) -> str:
        """SHA-256 digest of semantic payload, strictly independent of ``subscription_id``."""
        encoded = json.dumps(self.semantic_payload(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def to_payload(self) -> dict[str, Any]:
        payload = self.semantic_payload()
        payload["subscription_id"] = self.subscription_id
        return payload

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> HostMilestonePacket:
        if not isinstance(raw, Mapping):
            raise InvalidMilestonePacketError("milestone packet payload must be a mapping")
        allowed = {
            "host_event_id",
            "binding_id",
            "generation",
            "kind",
            "thread_id",
            "turn_id",
            "host_position",
            "emitted_at",
            "origin",
            "approved_evidence_refs",
            "subscription_id",
            "draft_revision",
            "tree_digest",
            "file_count",
        }
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise InvalidMilestonePacketError(f"unknown milestone packet fields: {', '.join(unknown)}")
        return cls(
            host_event_id=raw.get("host_event_id"),  # type: ignore[arg-type]
            binding_id=raw.get("binding_id"),  # type: ignore[arg-type]
            generation=raw.get("generation"),  # type: ignore[arg-type]
            kind=raw.get("kind"),  # type: ignore[arg-type]
            thread_id=raw.get("thread_id"),  # type: ignore[arg-type]
            turn_id=raw.get("turn_id"),
            host_position=raw.get("host_position"),  # type: ignore[arg-type]
            emitted_at=raw.get("emitted_at"),  # type: ignore[arg-type]
            origin=raw.get("origin", _HOST_ORIGIN),
            approved_evidence_refs=raw.get("approved_evidence_refs", ()),
            subscription_id=raw.get("subscription_id"),
            draft_revision=raw.get("draft_revision"),
            tree_digest=raw.get("tree_digest"),
            file_count=raw.get("file_count"),
        )


@dataclass(frozen=True, slots=True)
class MilestoneBinding:
    """Owner-approved active or revoked host binding for milestone ingestion."""

    run_id: str
    binding_id: str
    generation: int
    thread_id: str
    milestones_enabled: bool = True
    binding_status: BindingStatus = BindingStatus.ACTIVE
    bound_at: str | None = None
    revoked_at: str | None = None
    revoke_reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _require_non_empty_str(self.run_id, field="run_id", error_cls=MilestoneBindingError))
        object.__setattr__(
            self, "binding_id", _require_non_empty_str(self.binding_id, field="binding_id", error_cls=MilestoneBindingError)
        )
        object.__setattr__(
            self, "generation", _require_int(self.generation, field="generation", minimum=1, error_cls=MilestoneBindingError)
        )
        object.__setattr__(
            self, "thread_id", _require_non_empty_str(self.thread_id, field="thread_id", error_cls=MilestoneBindingError)
        )
        if not isinstance(self.milestones_enabled, bool):
            raise MilestoneBindingError("milestones_enabled must be a boolean")
        if isinstance(self.binding_status, str) and not isinstance(self.binding_status, BindingStatus):
            try:
                object.__setattr__(self, "binding_status", BindingStatus(self.binding_status))
            except ValueError as error:
                raise MilestoneBindingError(f"invalid binding_status {self.binding_status!r}") from error
        elif not isinstance(self.binding_status, BindingStatus):
            raise MilestoneBindingError(f"invalid binding_status {self.binding_status!r}")
        object.__setattr__(
            self, "bound_at", _optional_non_empty_str(self.bound_at, field="bound_at", error_cls=MilestoneBindingError)
        )
        object.__setattr__(
            self, "revoked_at", _optional_non_empty_str(self.revoked_at, field="revoked_at", error_cls=MilestoneBindingError)
        )
        object.__setattr__(
            self,
            "revoke_reason",
            _optional_non_empty_str(self.revoke_reason, field="revoke_reason", error_cls=MilestoneBindingError),
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "binding_id": self.binding_id,
            "generation": self.generation,
            "thread_id": self.thread_id,
            "milestones_enabled": self.milestones_enabled,
            "binding_status": self.binding_status.value,
            "bound_at": self.bound_at,
            "revoked_at": self.revoked_at,
            "revoke_reason": self.revoke_reason,
        }

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> MilestoneBinding:
        if not isinstance(raw, Mapping):
            raise MilestoneStoreCorruptError("binding entry must be an object")
        return cls(
            run_id=raw.get("run_id"),  # type: ignore[arg-type]
            binding_id=raw.get("binding_id"),  # type: ignore[arg-type]
            generation=raw.get("generation"),  # type: ignore[arg-type]
            thread_id=raw.get("thread_id"),  # type: ignore[arg-type]
            milestones_enabled=raw.get("milestones_enabled", True),
            binding_status=raw.get("binding_status", BindingStatus.ACTIVE),
            bound_at=raw.get("bound_at"),
            revoked_at=raw.get("revoked_at"),
            revoke_reason=raw.get("revoke_reason"),
        )


@dataclass(frozen=True, slots=True)
class HeadCheckpoint:
    """Latest committed host position for one (binding_id, generation)."""

    binding_id: str
    generation: int
    thread_id: str
    host_position: int
    source: Literal["milestone", "resync"]
    updated_at: str
    last_host_event_id: str | None = None
    last_kind: MilestoneKind | None = None
    last_draft_revision: str | None = None
    checkpoint_ref: str | None = None
    resync_count: int = 0

    def __post_init__(self) -> None:
        if self.source not in _VALID_HEAD_SOURCES:
            raise MilestoneStoreCorruptError(f"invalid head checkpoint source {self.source!r}")
        _require_int(self.host_position, field="host_position", minimum=0, error_cls=MilestoneStoreCorruptError)
        _require_int(self.resync_count, field="resync_count", minimum=0, error_cls=MilestoneStoreCorruptError)

    def to_payload(self) -> dict[str, Any]:
        return {
            "binding_id": self.binding_id,
            "generation": self.generation,
            "thread_id": self.thread_id,
            "host_position": self.host_position,
            "source": self.source,
            "updated_at": self.updated_at,
            "last_host_event_id": self.last_host_event_id,
            "last_kind": self.last_kind.value if self.last_kind is not None else None,
            "last_draft_revision": self.last_draft_revision,
            "checkpoint_ref": self.checkpoint_ref,
            "resync_count": self.resync_count,
        }

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> HeadCheckpoint:
        if not isinstance(raw, Mapping):
            raise MilestoneStoreCorruptError("head checkpoint entry must be an object")
        raw_kind = raw.get("last_kind")
        return cls(
            binding_id=_require_non_empty_str(raw.get("binding_id"), field="binding_id", error_cls=MilestoneStoreCorruptError),
            generation=_require_int(raw.get("generation"), field="generation", minimum=1, error_cls=MilestoneStoreCorruptError),
            thread_id=_require_non_empty_str(raw.get("thread_id"), field="thread_id", error_cls=MilestoneStoreCorruptError),
            host_position=_require_int(raw.get("host_position"), field="host_position", minimum=0, error_cls=MilestoneStoreCorruptError),
            source=raw.get("source"),  # type: ignore[arg-type]
            updated_at=_require_non_empty_str(raw.get("updated_at"), field="updated_at", error_cls=MilestoneStoreCorruptError),
            last_host_event_id=_optional_non_empty_str(
                raw.get("last_host_event_id"), field="last_host_event_id", error_cls=MilestoneStoreCorruptError
            ),
            last_kind=parse_milestone_kind(raw_kind) if raw_kind is not None else None,
            last_draft_revision=_optional_non_empty_str(
                raw.get("last_draft_revision"), field="last_draft_revision", error_cls=MilestoneStoreCorruptError
            ),
            checkpoint_ref=_optional_non_empty_str(
                raw.get("checkpoint_ref"), field="checkpoint_ref", error_cls=MilestoneStoreCorruptError
            ),
            resync_count=_require_int(raw.get("resync_count", 0), field="resync_count", minimum=0, error_cls=MilestoneStoreCorruptError),
        )


@dataclass(frozen=True, slots=True)
class ResyncCheckpoint:
    """Audit receipt for an explicit host head resync."""

    resync_id: str
    binding_id: str
    generation: int
    thread_id: str
    previous_host_position: int | None
    new_host_position: int
    checkpoint_ref: str
    reason: str
    resynced_at: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "resync_id": self.resync_id,
            "binding_id": self.binding_id,
            "generation": self.generation,
            "thread_id": self.thread_id,
            "previous_host_position": self.previous_host_position,
            "new_host_position": self.new_host_position,
            "checkpoint_ref": self.checkpoint_ref,
            "reason": self.reason,
            "resynced_at": self.resynced_at,
        }

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> ResyncCheckpoint:
        if not isinstance(raw, Mapping):
            raise MilestoneStoreCorruptError("resync checkpoint entry must be an object")
        prev = raw.get("previous_host_position")
        return cls(
            resync_id=_require_non_empty_str(raw.get("resync_id"), field="resync_id", error_cls=MilestoneStoreCorruptError),
            binding_id=_require_non_empty_str(raw.get("binding_id"), field="binding_id", error_cls=MilestoneStoreCorruptError),
            generation=_require_int(raw.get("generation"), field="generation", minimum=1, error_cls=MilestoneStoreCorruptError),
            thread_id=_require_non_empty_str(raw.get("thread_id"), field="thread_id", error_cls=MilestoneStoreCorruptError),
            previous_host_position=(
                None
                if prev is None
                else _require_int(prev, field="previous_host_position", minimum=0, error_cls=MilestoneStoreCorruptError)
            ),
            new_host_position=_require_int(
                raw.get("new_host_position"), field="new_host_position", minimum=0, error_cls=MilestoneStoreCorruptError
            ),
            checkpoint_ref=_require_non_empty_str(
                raw.get("checkpoint_ref"), field="checkpoint_ref", error_cls=MilestoneStoreCorruptError
            ),
            reason=_require_non_empty_str(raw.get("reason"), field="reason", error_cls=MilestoneStoreCorruptError),
            resynced_at=_require_non_empty_str(
                raw.get("resynced_at"), field="resynced_at", error_cls=MilestoneStoreCorruptError
            ),
        )


@dataclass(frozen=True, slots=True)
class WakeIntent:
    """Durable wake intent atomically committed with an accepted host milestone."""

    wake_intent_id: str
    step_identity: str
    run_id: str
    binding_id: str
    generation: int
    host_event_id: str
    kind: MilestoneKind
    thread_id: str
    turn_id: str | None
    host_position: int
    approved_evidence_refs: tuple[str, ...]
    created_at: str
    draft_revision: str | None = None
    tree_digest: str | None = None
    file_count: int | None = None
    disposition: Literal["pending", "dispatched", "completed", "declined", "superseded"] = "pending"
    declined_receipt_id: str | None = None

    def __post_init__(self) -> None:
        if self.disposition not in _VALID_WAKE_STATES:
            raise MilestoneStoreCorruptError(f"invalid wake disposition {self.disposition!r}")

    def to_payload(self) -> dict[str, Any]:
        return {
            "wake_intent_id": self.wake_intent_id,
            "step_identity": self.step_identity,
            "run_id": self.run_id,
            "binding_id": self.binding_id,
            "generation": self.generation,
            "host_event_id": self.host_event_id,
            "kind": self.kind.value,
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "host_position": self.host_position,
            "approved_evidence_refs": list(self.approved_evidence_refs),
            "created_at": self.created_at,
            "draft_revision": self.draft_revision,
            "tree_digest": self.tree_digest,
            "file_count": self.file_count,
            "disposition": self.disposition,
            "declined_receipt_id": self.declined_receipt_id,
        }

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> WakeIntent:
        if not isinstance(raw, Mapping):
            raise MilestoneStoreCorruptError("wake intent entry must be an object")
        raw_count = raw.get("file_count")
        return cls(
            wake_intent_id=_require_non_empty_str(
                raw.get("wake_intent_id"), field="wake_intent_id", error_cls=MilestoneStoreCorruptError
            ),
            step_identity=_require_non_empty_str(
                raw.get("step_identity"), field="step_identity", error_cls=MilestoneStoreCorruptError
            ),
            run_id=_require_non_empty_str(raw.get("run_id"), field="run_id", error_cls=MilestoneStoreCorruptError),
            binding_id=_require_non_empty_str(
                raw.get("binding_id"), field="binding_id", error_cls=MilestoneStoreCorruptError
            ),
            generation=_require_int(raw.get("generation"), field="generation", minimum=1, error_cls=MilestoneStoreCorruptError),
            host_event_id=_require_non_empty_str(
                raw.get("host_event_id"), field="host_event_id", error_cls=MilestoneStoreCorruptError
            ),
            kind=parse_milestone_kind(raw.get("kind")),
            thread_id=_require_non_empty_str(
                raw.get("thread_id"), field="thread_id", error_cls=MilestoneStoreCorruptError
            ),
            turn_id=_optional_non_empty_str(raw.get("turn_id"), field="turn_id", error_cls=MilestoneStoreCorruptError),
            host_position=_require_int(
                raw.get("host_position"), field="host_position", minimum=0, error_cls=MilestoneStoreCorruptError
            ),
            approved_evidence_refs=_normalize_evidence_refs(raw.get("approved_evidence_refs", ())),
            created_at=_require_non_empty_str(
                raw.get("created_at"), field="created_at", error_cls=MilestoneStoreCorruptError
            ),
            draft_revision=_optional_non_empty_str(
                raw.get("draft_revision"), field="draft_revision", error_cls=MilestoneStoreCorruptError
            ),
            tree_digest=_optional_non_empty_str(
                raw.get("tree_digest"), field="tree_digest", error_cls=MilestoneStoreCorruptError
            ),
            file_count=(
                None
                if raw_count is None
                else _require_int(raw_count, field="file_count", minimum=0, error_cls=MilestoneStoreCorruptError)
            ),
            disposition=raw.get("disposition", "pending"),
            declined_receipt_id=_optional_non_empty_str(
                raw.get("declined_receipt_id"), field="declined_receipt_id", error_cls=MilestoneStoreCorruptError
            ),
        )


@dataclass(frozen=True, slots=True)
class CommittedMilestone:
    """Durable record of one accepted host milestone."""

    packet: HostMilestonePacket
    semantic_fingerprint: str
    wake_intent_id: str
    step_identity: str
    committed_at: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "packet": self.packet.to_payload(),
            "semantic_fingerprint": self.semantic_fingerprint,
            "wake_intent_id": self.wake_intent_id,
            "step_identity": self.step_identity,
            "committed_at": self.committed_at,
        }

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> CommittedMilestone:
        if not isinstance(raw, Mapping):
            raise MilestoneStoreCorruptError("committed milestone entry must be an object")
        packet = HostMilestonePacket.from_payload(raw.get("packet"))  # type: ignore[arg-type]
        return cls(
            packet=packet,
            semantic_fingerprint=_require_non_empty_str(
                raw.get("semantic_fingerprint"), field="semantic_fingerprint", error_cls=MilestoneStoreCorruptError
            ),
            wake_intent_id=_require_non_empty_str(
                raw.get("wake_intent_id"), field="wake_intent_id", error_cls=MilestoneStoreCorruptError
            ),
            step_identity=_require_non_empty_str(
                raw.get("step_identity"), field="step_identity", error_cls=MilestoneStoreCorruptError
            ),
            committed_at=_require_non_empty_str(
                raw.get("committed_at"), field="committed_at", error_cls=MilestoneStoreCorruptError
            ),
        )


@dataclass(frozen=True, slots=True)
class DeclinedCheckpointReceipt:
    """Durable receipt recorded when a host milestone wake or checkpoint is declined."""

    receipt_id: str
    run_id: str
    binding_id: str
    generation: int
    host_event_id: str
    checkpoint_ref: str
    reason_code: str
    summary: str
    declined_at: str
    wake_intent_id: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "run_id": self.run_id,
            "binding_id": self.binding_id,
            "generation": self.generation,
            "host_event_id": self.host_event_id,
            "checkpoint_ref": self.checkpoint_ref,
            "reason_code": self.reason_code,
            "summary": self.summary,
            "declined_at": self.declined_at,
            "wake_intent_id": self.wake_intent_id,
        }

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> DeclinedCheckpointReceipt:
        if not isinstance(raw, Mapping):
            raise MilestoneStoreCorruptError("declined checkpoint entry must be an object")
        return cls(
            receipt_id=_require_non_empty_str(
                raw.get("receipt_id"), field="receipt_id", error_cls=MilestoneStoreCorruptError
            ),
            run_id=_require_non_empty_str(raw.get("run_id"), field="run_id", error_cls=MilestoneStoreCorruptError),
            binding_id=_require_non_empty_str(
                raw.get("binding_id"), field="binding_id", error_cls=MilestoneStoreCorruptError
            ),
            generation=_require_int(raw.get("generation"), field="generation", minimum=1, error_cls=MilestoneStoreCorruptError),
            host_event_id=_require_non_empty_str(
                raw.get("host_event_id"), field="host_event_id", error_cls=MilestoneStoreCorruptError
            ),
            checkpoint_ref=_require_non_empty_str(
                raw.get("checkpoint_ref"), field="checkpoint_ref", error_cls=MilestoneStoreCorruptError
            ),
            reason_code=_require_non_empty_str(
                raw.get("reason_code"), field="reason_code", error_cls=MilestoneStoreCorruptError
            ),
            summary=_require_non_empty_str(raw.get("summary"), field="summary", error_cls=MilestoneStoreCorruptError),
            declined_at=_require_non_empty_str(
                raw.get("declined_at"), field="declined_at", error_cls=MilestoneStoreCorruptError
            ),
            wake_intent_id=_optional_non_empty_str(
                raw.get("wake_intent_id"), field="wake_intent_id", error_cls=MilestoneStoreCorruptError
            ),
        )


@dataclass(frozen=True, slots=True)
class IngestOutcome:
    """Result of ingesting a typed host milestone packet."""

    status: Literal["accepted", "duplicate"]
    milestone: CommittedMilestone
    wake_intent: WakeIntent
    latest_head: HeadCheckpoint
    dedup_key: tuple[str, int, str]
    observed_subscription_id: str | None = None


@dataclass(slots=True)
class _StoreDocument:
    bindings: dict[str, MilestoneBinding]
    milestones: dict[str, CommittedMilestone]
    heads: dict[str, HeadCheckpoint]
    wake_intents: dict[str, WakeIntent]
    resync_checkpoints: list[ResyncCheckpoint]
    declined_checkpoints: dict[str, DeclinedCheckpointReceipt]

    @classmethod
    def empty(cls) -> _StoreDocument:
        return cls(
            bindings={},
            milestones={},
            heads={},
            wake_intents={},
            resync_checkpoints=[],
            declined_checkpoints={},
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema": _STORE_SCHEMA,
            "version": _store_version,
            "bindings": {key: item.to_payload() for key, item in sorted(self.bindings.items())},
            "milestones": {key: item.to_payload() for key, item in sorted(self.milestones.items())},
            "heads": {key: item.to_payload() for key, item in sorted(self.heads.items())},
            "wake_intents": {key: item.to_payload() for key, item in sorted(self.wake_intents.items())},
            "resync_checkpoints": [item.to_payload() for item in self.resync_checkpoints],
            "declined_checkpoints": {
                key: item.to_payload() for key, item in sorted(self.declined_checkpoints.items())
            },
        }

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> _StoreDocument:
        if raw.get("schema") != _STORE_SCHEMA or raw.get("version") != _store_version:
            raise MilestoneStoreCorruptError(
                f"unexpected milestone store schema/version: {raw.get('schema')!r}/{raw.get('version')!r}"
            )
        bindings_raw = raw.get("bindings", {})
        milestones_raw = raw.get("milestones", {})
        heads_raw = raw.get("heads", {})
        wakes_raw = raw.get("wake_intents", {})
        resyncs_raw = raw.get("resync_checkpoints", [])
        declined_raw = raw.get("declined_checkpoints", {})
        if (
            not isinstance(bindings_raw, Mapping)
            or not isinstance(milestones_raw, Mapping)
            or not isinstance(heads_raw, Mapping)
            or not isinstance(wakes_raw, Mapping)
            or not isinstance(resyncs_raw, list)
            or not isinstance(declined_raw, Mapping)
        ):
            raise MilestoneStoreCorruptError("milestone store sections have invalid types")
        return cls(
            bindings={str(k): MilestoneBinding.from_payload(v) for k, v in bindings_raw.items()},
            milestones={str(k): CommittedMilestone.from_payload(v) for k, v in milestones_raw.items()},
            heads={str(k): HeadCheckpoint.from_payload(v) for k, v in heads_raw.items()},
            wake_intents={str(k): WakeIntent.from_payload(v) for k, v in wakes_raw.items()},
            resync_checkpoints=[ResyncCheckpoint.from_payload(v) for v in resyncs_raw],
            declined_checkpoints={
                str(k): DeclinedCheckpointReceipt.from_payload(v) for k, v in declined_raw.items()
            },
        )


# ---------------------------------------------------------------- SUB-235 store


class MilestoneIngestStore:
    """Atomic 0o600 JSON store for typed host milestone ingest and wake durability."""

    def __init__(self, store_path: Path) -> None:
        resolved = Path(store_path)
        if resolved.exists() and resolved.is_dir():
            self.path = resolved / _DEFAULT_FILENAME
        else:
            self.path = resolved
        self._lock_path = self.path.with_name(f".{self.path.name}.lock")

    @contextmanager
    def _locked(self) -> Iterator[None]:
        _ensure_parent_dir(self.path.parent)
        fd = os.open(
            self._lock_path,
            os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _load_unlocked(self) -> _StoreDocument:
        raw = _read_regular_json(self.path)
        if raw is None:
            return _StoreDocument.empty()
        return _StoreDocument.from_payload(raw)

    def _save_unlocked(self, doc: _StoreDocument) -> None:
        _atomic_write_json(self.path, doc.to_payload())

    def register_binding(
        self,
        binding: MilestoneBinding,
        *,
        bound_at: str | None = None,
    ) -> MilestoneBinding:
        """Persist or update an owner-approved milestone binding."""
        with self._locked():
            doc = self._load_unlocked()
            stored = MilestoneBinding(
                run_id=binding.run_id,
                binding_id=binding.binding_id,
                generation=binding.generation,
                thread_id=binding.thread_id,
                milestones_enabled=binding.milestones_enabled,
                binding_status=binding.binding_status,
                bound_at=binding.bound_at or bound_at or _utc_now(),
                revoked_at=binding.revoked_at,
                revoke_reason=binding.revoke_reason,
            )
            doc.bindings[stored.binding_id] = stored
            self._save_unlocked(doc)
            return stored

    def revoke_binding(
        self,
        binding_id: str,
        *,
        reason: str = "owner_revoked",
        revoked_at: str | None = None,
    ) -> MilestoneBinding:
        """Atomically mark a binding revoked so further milestone ingests are refused."""
        clean_id = _require_non_empty_str(binding_id, field="binding_id", error_cls=MilestoneBindingError)
        clean_reason = _require_non_empty_str(reason, field="reason", error_cls=MilestoneBindingError)
        with self._locked():
            doc = self._load_unlocked()
            existing = doc.bindings.get(clean_id)
            if existing is None:
                raise MilestoneBindingError(f"binding {clean_id!r} does not exist", code="binding_not_found")
            updated = MilestoneBinding(
                run_id=existing.run_id,
                binding_id=existing.binding_id,
                generation=existing.generation,
                thread_id=existing.thread_id,
                milestones_enabled=existing.milestones_enabled,
                binding_status=BindingStatus.REVOKED,
                bound_at=existing.bound_at,
                revoked_at=revoked_at or _utc_now(),
                revoke_reason=clean_reason,
            )
            doc.bindings[clean_id] = updated
            self._save_unlocked(doc)
            return updated

    def set_milestones_enabled(self, binding_id: str, enabled: bool) -> MilestoneBinding:
        """Toggle the owner-enabled milestone flag on a registered binding."""
        clean_id = _require_non_empty_str(binding_id, field="binding_id", error_cls=MilestoneBindingError)
        if not isinstance(enabled, bool):
            raise MilestoneBindingError("enabled must be a boolean")
        with self._locked():
            doc = self._load_unlocked()
            existing = doc.bindings.get(clean_id)
            if existing is None:
                raise MilestoneBindingError(f"binding {clean_id!r} does not exist", code="binding_not_found")
            updated = MilestoneBinding(
                run_id=existing.run_id,
                binding_id=existing.binding_id,
                generation=existing.generation,
                thread_id=existing.thread_id,
                milestones_enabled=enabled,
                binding_status=existing.binding_status,
                bound_at=existing.bound_at,
                revoked_at=existing.revoked_at,
                revoke_reason=existing.revoke_reason,
            )
            doc.bindings[clean_id] = updated
            self._save_unlocked(doc)
            return updated

    def get_binding(self, binding_id: str) -> MilestoneBinding | None:
        with self._locked():
            return self._load_unlocked().bindings.get(binding_id)

    def latest_head(self, binding_id: str, generation: int) -> HeadCheckpoint | None:
        key = _head_storage_key(binding_id, generation)
        with self._locked():
            return self._load_unlocked().heads.get(key)

    def list_milestones(self, *, binding_id: str | None = None, generation: int | None = None) -> tuple[CommittedMilestone, ...]:
        with self._locked():
            doc = self._load_unlocked()
            items = list(doc.milestones.values())
        if binding_id is not None:
            items = [item for item in items if item.packet.binding_id == binding_id]
        if generation is not None:
            items = [item for item in items if item.packet.generation == generation]
        items.sort(key=lambda item: (item.packet.binding_id, item.packet.generation, item.packet.host_position, item.packet.host_event_id))
        return tuple(items)

    def list_wake_intents(self, *, binding_id: str | None = None, generation: int | None = None) -> tuple[WakeIntent, ...]:
        with self._locked():
            doc = self._load_unlocked()
            items = list(doc.wake_intents.values())
        if binding_id is not None:
            items = [item for item in items if item.binding_id == binding_id]
        if generation is not None:
            items = [item for item in items if item.generation == generation]
        items.sort(key=lambda item: (item.binding_id, item.generation, item.host_position, item.host_event_id))
        return tuple(items)

    def get_wake_intent(self, wake_intent_id: str) -> WakeIntent | None:
        with self._locked():
            return self._load_unlocked().wake_intents.get(wake_intent_id)

    def list_resync_checkpoints(self, *, binding_id: str | None = None) -> tuple[ResyncCheckpoint, ...]:
        with self._locked():
            items = list(self._load_unlocked().resync_checkpoints)
        if binding_id is not None:
            items = [item for item in items if item.binding_id == binding_id]
        return tuple(items)

    def list_declined_checkpoints(self, *, binding_id: str | None = None) -> tuple[DeclinedCheckpointReceipt, ...]:
        with self._locked():
            items = list(self._load_unlocked().declined_checkpoints.values())
        if binding_id is not None:
            items = [item for item in items if item.binding_id == binding_id]
        items.sort(key=lambda item: (item.declined_at, item.receipt_id))
        return tuple(items)

    def get_declined_checkpoint(self, receipt_id: str) -> DeclinedCheckpointReceipt | None:
        with self._locked():
            return self._load_unlocked().declined_checkpoints.get(receipt_id)

    def _validate_binding_unlocked(
        self,
        doc: _StoreDocument,
        *,
        binding_id: str,
        generation: int,
        thread_id: str,
    ) -> MilestoneBinding:
        binding = doc.bindings.get(binding_id)
        if binding is None:
            raise MilestoneBindingError(f"binding {binding_id!r} is not registered", code="binding_not_found")
        if binding.binding_status is BindingStatus.REVOKED:
            raise MilestoneBindingError(f"binding {binding_id!r} is revoked", code="binding_revoked")
        if not binding.milestones_enabled:
            raise MilestoneBindingError(
                f"host milestones are disabled by owner policy for binding {binding_id!r}",
                code="milestones_disabled",
            )
        if binding.generation != generation:
            raise MilestoneBindingError(
                f"generation {generation} does not match active binding generation {binding.generation}",
                code="stale_generation",
            )
        if binding.thread_id != thread_id:
            raise MilestoneBindingError(
                f"thread_id {thread_id!r} does not match bound thread {binding.thread_id!r}",
                code="thread_mismatch",
            )
        return binding

    def resync_checkpoint(
        self,
        *,
        binding_id: str,
        generation: int,
        thread_id: str,
        new_host_position: int,
        checkpoint_ref: str,
        reason: str = "explicit_host_resync",
        resynced_at: str | None = None,
    ) -> ResyncCheckpoint:
        """Commit an explicit resync checkpoint updating the active head position."""
        clean_binding = _require_non_empty_str(binding_id, field="binding_id", error_cls=MilestoneBindingError)
        clean_gen = _require_int(generation, field="generation", minimum=1, error_cls=MilestoneBindingError)
        clean_thread = _require_non_empty_str(thread_id, field="thread_id", error_cls=MilestoneBindingError)
        clean_pos = _require_int(new_host_position, field="new_host_position", minimum=0)
        clean_ref = _require_non_empty_str(checkpoint_ref, field="checkpoint_ref")
        clean_reason = _require_non_empty_str(reason, field="reason")
        ts = resynced_at or _utc_now()

        with self._locked():
            doc = self._load_unlocked()
            self._validate_binding_unlocked(
                doc, binding_id=clean_binding, generation=clean_gen, thread_id=clean_thread
            )
            head_key = _head_storage_key(clean_binding, clean_gen)
            existing_head = doc.heads.get(head_key)
            prev_pos = existing_head.host_position if existing_head is not None else None
            next_count = (existing_head.resync_count + 1) if existing_head is not None else 1
            receipt = ResyncCheckpoint(
                resync_id=f"resync-{uuid4().hex}",
                binding_id=clean_binding,
                generation=clean_gen,
                thread_id=clean_thread,
                previous_host_position=prev_pos,
                new_host_position=clean_pos,
                checkpoint_ref=clean_ref,
                reason=clean_reason,
                resynced_at=ts,
            )
            doc.resync_checkpoints.append(receipt)
            doc.heads[head_key] = HeadCheckpoint(
                binding_id=clean_binding,
                generation=clean_gen,
                thread_id=clean_thread,
                host_position=clean_pos,
                source="resync",
                updated_at=ts,
                last_host_event_id=existing_head.last_host_event_id if existing_head is not None else None,
                last_kind=existing_head.last_kind if existing_head is not None else None,
                last_draft_revision=existing_head.last_draft_revision if existing_head is not None else None,
                checkpoint_ref=clean_ref,
                resync_count=next_count,
            )
            self._save_unlocked(doc)
            return receipt

    def record_declined_checkpoint(
        self,
        *,
        binding_id: str,
        generation: int,
        host_event_id: str,
        checkpoint_ref: str,
        reason_code: str,
        summary: str,
        wake_intent_id: str | None = None,
        receipt_id: str | None = None,
        declined_at: str | None = None,
    ) -> DeclinedCheckpointReceipt:
        """Atomically persist a declined checkpoint receipt and mark any matching wake intent declined."""
        clean_binding = _require_non_empty_str(binding_id, field="binding_id", error_cls=MilestoneBindingError)
        clean_gen = _require_int(generation, field="generation", minimum=1, error_cls=MilestoneBindingError)
        clean_event = _require_non_empty_str(host_event_id, field="host_event_id")
        clean_ref = _require_non_empty_str(checkpoint_ref, field="checkpoint_ref")
        clean_reason = _require_non_empty_str(reason_code, field="reason_code")
        clean_summary = _require_non_empty_str(summary, field="summary")
        clean_wake_id = _optional_non_empty_str(wake_intent_id, field="wake_intent_id")
        clean_receipt_id = _optional_non_empty_str(receipt_id, field="receipt_id") or f"declined-{uuid4().hex}"
        ts = declined_at or _utc_now()

        with self._locked():
            doc = self._load_unlocked()
            binding = doc.bindings.get(clean_binding)
            if binding is None:
                raise MilestoneBindingError(f"binding {clean_binding!r} is not registered", code="binding_not_found")
            if clean_wake_id is None:
                dedup_key = _dedup_storage_key(clean_binding, clean_gen, clean_event)
                committed = doc.milestones.get(dedup_key)
                if committed is not None:
                    clean_wake_id = committed.wake_intent_id
            receipt = DeclinedCheckpointReceipt(
                receipt_id=clean_receipt_id,
                run_id=binding.run_id,
                binding_id=clean_binding,
                generation=clean_gen,
                host_event_id=clean_event,
                checkpoint_ref=clean_ref,
                reason_code=clean_reason,
                summary=clean_summary,
                declined_at=ts,
                wake_intent_id=clean_wake_id,
            )
            doc.declined_checkpoints[receipt.receipt_id] = receipt
            if clean_wake_id is not None and clean_wake_id in doc.wake_intents:
                existing_wake = doc.wake_intents[clean_wake_id]
                doc.wake_intents[clean_wake_id] = WakeIntent(
                    wake_intent_id=existing_wake.wake_intent_id,
                    step_identity=existing_wake.step_identity,
                    run_id=existing_wake.run_id,
                    binding_id=existing_wake.binding_id,
                    generation=existing_wake.generation,
                    host_event_id=existing_wake.host_event_id,
                    kind=existing_wake.kind,
                    thread_id=existing_wake.thread_id,
                    turn_id=existing_wake.turn_id,
                    host_position=existing_wake.host_position,
                    approved_evidence_refs=existing_wake.approved_evidence_refs,
                    created_at=existing_wake.created_at,
                    draft_revision=existing_wake.draft_revision,
                    tree_digest=existing_wake.tree_digest,
                    file_count=existing_wake.file_count,
                    disposition="declined",
                    declined_receipt_id=receipt.receipt_id,
                )
            self._save_unlocked(doc)
            return receipt

    def ingest(
        self,
        packet: HostMilestonePacket | Mapping[str, Any],
        *,
        committed_at: str | None = None,
    ) -> IngestOutcome:
        """Validate, deduplicate, and atomically commit one typed host milestone packet."""
        typed = packet if isinstance(packet, HostMilestonePacket) else HostMilestonePacket.from_payload(packet)
        fingerprint = typed.semantic_fingerprint()
        dedup_storage = _dedup_storage_key(typed.binding_id, typed.generation, typed.host_event_id)
        head_storage = _head_storage_key(typed.binding_id, typed.generation)

        with self._locked():
            doc = self._load_unlocked()
            binding = self._validate_binding_unlocked(
                doc,
                binding_id=typed.binding_id,
                generation=typed.generation,
                thread_id=typed.thread_id,
            )

            existing = doc.milestones.get(dedup_storage)
            if existing is not None:
                if existing.semantic_fingerprint != fingerprint:
                    raise MilestoneConflictError(
                        f"host_event_id {typed.host_event_id!r} for binding {typed.binding_id!r} "
                        f"generation {typed.generation} was already committed with a different payload"
                    )
                existing_wake = doc.wake_intents.get(existing.wake_intent_id)
                existing_head = doc.heads.get(head_storage)
                if existing_wake is None or existing_head is None:
                    raise MilestoneStoreCorruptError(
                        f"committed milestone {typed.host_event_id!r} is missing its wake intent or head checkpoint"
                    )
                return IngestOutcome(
                    status="duplicate",
                    milestone=existing,
                    wake_intent=existing_wake,
                    latest_head=existing_head,
                    dedup_key=typed.dedup_key,
                    observed_subscription_id=typed.subscription_id,
                )

            current_head = doc.heads.get(head_storage)
            if current_head is not None:
                if current_head.source == "milestone" and typed.host_position <= current_head.host_position:
                    raise StaleHostPositionError(
                        f"host_position {typed.host_position} is not greater than committed head "
                        f"{current_head.host_position}; commit an explicit resync_checkpoint to advance or reset"
                    )
                if current_head.source == "resync" and typed.host_position < current_head.host_position:
                    raise StaleHostPositionError(
                        f"host_position {typed.host_position} precedes resynced head "
                        f"{current_head.host_position}; commit an explicit resync_checkpoint first"
                    )

            ts = committed_at or _utc_now()
            step_id = step_identity_for(binding.run_id, typed.generation, typed.host_event_id)
            wake_id = _wake_intent_id_for(binding.run_id, typed.binding_id, typed.generation, typed.host_event_id)

            wake_intent = WakeIntent(
                wake_intent_id=wake_id,
                step_identity=step_id,
                run_id=binding.run_id,
                binding_id=typed.binding_id,
                generation=typed.generation,
                host_event_id=typed.host_event_id,
                kind=typed.kind,
                thread_id=typed.thread_id,
                turn_id=typed.turn_id,
                host_position=typed.host_position,
                approved_evidence_refs=typed.approved_evidence_refs,
                created_at=ts,
                draft_revision=typed.draft_revision,
                tree_digest=typed.tree_digest,
                file_count=typed.file_count,
                disposition="pending",
            )
            committed = CommittedMilestone(
                packet=typed,
                semantic_fingerprint=fingerprint,
                wake_intent_id=wake_id,
                step_identity=step_id,
                committed_at=ts,
            )
            new_head = HeadCheckpoint(
                binding_id=typed.binding_id,
                generation=typed.generation,
                thread_id=typed.thread_id,
                host_position=typed.host_position,
                source="milestone",
                updated_at=ts,
                last_host_event_id=typed.host_event_id,
                last_kind=typed.kind,
                last_draft_revision=(
                    typed.draft_revision
                    if typed.draft_revision is not None
                    else (current_head.last_draft_revision if current_head is not None else None)
                ),
                checkpoint_ref=current_head.checkpoint_ref if current_head is not None else None,
                resync_count=current_head.resync_count if current_head is not None else 0,
            )

            # Single atomic disk commit for milestone + latest_head + durable wake intent.
            doc.milestones[dedup_storage] = committed
            doc.heads[head_storage] = new_head
            doc.wake_intents[wake_id] = wake_intent
            self._save_unlocked(doc)

            return IngestOutcome(
                status="accepted",
                milestone=committed,
                wake_intent=wake_intent,
                latest_head=new_head,
                dedup_key=typed.dedup_key,
                observed_subscription_id=typed.subscription_id,
            )


# ---------------------------------------------------------------- SUB-242 recovery model


@dataclass(frozen=True, slots=True)
class StaleHeadDetail:
    """Factual description of how the head advanced without leaking superseded advice."""

    reason: str = "head_advanced"
    produced_for_position: int | None = None
    current_head_position: int | None = None
    produced_for_revision: str | None = None
    current_draft_revision: str | None = None
    produced_for_generation: int | None = None
    current_generation: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason", _require_non_empty_str(self.reason, field="stale_head_detail.reason"))
        if self.produced_for_position is not None:
            _require_int(self.produced_for_position, field="produced_for_position", minimum=0)
        if self.current_head_position is not None:
            _require_int(self.current_head_position, field="current_head_position", minimum=0)
        if self.produced_for_generation is not None:
            _require_int(self.produced_for_generation, field="produced_for_generation", minimum=1)
        if self.current_generation is not None:
            _require_int(self.current_generation, field="current_generation", minimum=1)
        object.__setattr__(
            self,
            "produced_for_revision",
            _optional_non_empty_str(self.produced_for_revision, field="produced_for_revision"),
        )
        object.__setattr__(
            self,
            "current_draft_revision",
            _optional_non_empty_str(self.current_draft_revision, field="current_draft_revision"),
        )

    def describe(self) -> str:
        parts: list[str] = []
        if self.produced_for_generation is not None or self.current_generation is not None:
            parts.append(f"generation {self.produced_for_generation}->{self.current_generation}")
        if self.produced_for_position is not None or self.current_head_position is not None:
            parts.append(f"position {self.produced_for_position}->{self.current_head_position}")
        if self.produced_for_revision is not None or self.current_draft_revision is not None:
            parts.append(f"revision {self.produced_for_revision}->{self.current_draft_revision}")
        if not parts:
            return self.reason
        return f"{self.reason} ({', '.join(parts)})"

    def to_payload(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "produced_for_position": self.produced_for_position,
            "current_head_position": self.current_head_position,
            "produced_for_revision": self.produced_for_revision,
            "current_draft_revision": self.current_draft_revision,
            "produced_for_generation": self.produced_for_generation,
            "current_generation": self.current_generation,
        }

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> StaleHeadDetail:
        if not isinstance(raw, Mapping):
            raise InvalidMilestonePacketError("stale_head_detail must be a mapping")
        return cls(
            reason=raw.get("reason", "head_advanced"),
            produced_for_position=raw.get("produced_for_position"),
            current_head_position=raw.get("current_head_position"),
            produced_for_revision=raw.get("produced_for_revision"),
            current_draft_revision=raw.get("current_draft_revision"),
            produced_for_generation=raw.get("produced_for_generation"),
            current_generation=raw.get("current_generation"),
        )


@dataclass(frozen=True, slots=True)
class AgentWorkStatus:
    """Closed, cross-surface recovery status for one agent role or work lane."""

    role: str
    state: DegradedState
    reason_code: str
    summary: str
    receipt_id: str | None = None
    checkpoint_ref: str | None = None
    age_seconds: int | None = None
    continuing_work: tuple[str, ...] = ()
    allowed_actions: tuple[RecoveryAction, ...] = (RecoveryAction.NONE,)
    stale_head_detail: StaleHeadDetail | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "role", _require_non_empty_str(self.role, field="role"))
        if isinstance(self.state, str) and not isinstance(self.state, DegradedState):
            try:
                object.__setattr__(self, "state", DegradedState(self.state))
            except ValueError as error:
                raise InvalidMilestonePacketError(f"unsupported degraded state {self.state!r}") from error
        elif not isinstance(self.state, DegradedState):
            raise InvalidMilestonePacketError(f"unsupported degraded state {self.state!r}")

        object.__setattr__(self, "reason_code", _require_non_empty_str(self.reason_code, field="reason_code"))
        object.__setattr__(self, "summary", _require_non_empty_str(self.summary, field="summary"))
        object.__setattr__(self, "receipt_id", _optional_non_empty_str(self.receipt_id, field="receipt_id"))
        object.__setattr__(
            self, "checkpoint_ref", _optional_non_empty_str(self.checkpoint_ref, field="checkpoint_ref")
        )
        if self.age_seconds is not None:
            object.__setattr__(self, "age_seconds", _require_int(self.age_seconds, field="age_seconds", minimum=0))
        object.__setattr__(
            self, "continuing_work", _normalize_string_sequence(self.continuing_work, field="continuing_work")
        )

        if isinstance(self.allowed_actions, (str, bytes)) or not isinstance(self.allowed_actions, Sequence):
            raise InvalidMilestonePacketError("allowed_actions must be a non-empty sequence of RecoveryAction")
        parsed_actions: list[RecoveryAction] = []
        for item in self.allowed_actions:
            if isinstance(item, RecoveryAction):
                parsed_actions.append(item)
            elif isinstance(item, str):
                try:
                    parsed_actions.append(RecoveryAction(item))
                except ValueError as error:
                    raise InvalidMilestonePacketError(f"unsupported recovery action {item!r}") from error
            else:
                raise InvalidMilestonePacketError(f"unsupported recovery action {item!r}")
        deduped_actions = tuple(dict.fromkeys(parsed_actions))
        if not deduped_actions:
            raise InvalidMilestonePacketError("allowed_actions must not be empty")
        permitted = set(SAFE_ACTIONS_BY_STATE[self.state])
        disallowed = [action.value for action in deduped_actions if action not in permitted]
        if disallowed:
            raise InvalidMilestonePacketError(
                f"unsafe recovery actions {disallowed!r} for state {self.state.value!r}"
            )
        object.__setattr__(self, "allowed_actions", deduped_actions)

        if self.stale_head_detail is not None and not isinstance(self.stale_head_detail, StaleHeadDetail):
            raise InvalidMilestonePacketError("stale_head_detail must be a StaleHeadDetail or None")
        if self.state is DegradedState.LATE_RESULT and self.stale_head_detail is None:
            raise InvalidMilestonePacketError("late_result status requires stale_head_detail")

    @property
    def label(self) -> str:
        return CLOSED_STATE_LABELS[self.state]

    def to_payload(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "state": self.state.value,
            "label": self.label,
            "reason_code": self.reason_code,
            "summary": self.summary,
            "receipt_id": self.receipt_id,
            "checkpoint_ref": self.checkpoint_ref,
            "age_seconds": self.age_seconds,
            "continuing_work": list(self.continuing_work),
            "allowed_actions": [action.value for action in self.allowed_actions],
            "stale_head_detail": self.stale_head_detail.to_payload() if self.stale_head_detail is not None else None,
        }

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> AgentWorkStatus:
        if not isinstance(raw, Mapping):
            raise InvalidMilestonePacketError("agent work status payload must be a mapping")
        raw_stale = raw.get("stale_head_detail")
        return cls(
            role=raw.get("role"),  # type: ignore[arg-type]
            state=raw.get("state"),  # type: ignore[arg-type]
            reason_code=raw.get("reason_code"),  # type: ignore[arg-type]
            summary=raw.get("summary"),  # type: ignore[arg-type]
            receipt_id=raw.get("receipt_id"),
            checkpoint_ref=raw.get("checkpoint_ref"),
            age_seconds=raw.get("age_seconds"),
            continuing_work=raw.get("continuing_work", ()),
            allowed_actions=raw.get("allowed_actions", ()),
            stale_head_detail=StaleHeadDetail.from_payload(raw_stale) if raw_stale is not None else None,
        )


def _derive_stale_head_detail(
    *,
    stale_head_detail: StaleHeadDetail | None,
    produced_for_position: int | None,
    current_head_position: int | None,
    produced_for_revision: str | None,
    current_draft_revision: str | None,
    produced_for_generation: int | None,
    current_generation: int | None,
) -> StaleHeadDetail:
    if stale_head_detail is not None:
        return stale_head_detail
    if produced_for_generation is not None and current_generation is not None and produced_for_generation != current_generation:
        reason = "generation_advanced"
    elif produced_for_revision is not None and current_draft_revision is not None and produced_for_revision != current_draft_revision:
        reason = "draft_revision_advanced"
    elif produced_for_position is not None and current_head_position is not None and produced_for_position != current_head_position:
        reason = "host_position_advanced"
    else:
        reason = "head_advanced"
    return StaleHeadDetail(
        reason=reason,
        produced_for_position=produced_for_position,
        current_head_position=current_head_position,
        produced_for_revision=produced_for_revision,
        current_draft_revision=current_draft_revision,
        produced_for_generation=produced_for_generation,
        current_generation=current_generation,
    )


def project_recovery_status(
    *,
    role: str,
    state: DegradedState | str,
    reason_code: str | None = None,
    summary: str | None = None,
    receipt_id: str | None = None,
    checkpoint_ref: str | None = None,
    age_seconds: int | None = None,
    continuing_work: Sequence[str] = (),
    allowed_actions: Sequence[RecoveryAction | str] | None = None,
    stale_head_detail: StaleHeadDetail | None = None,
    produced_for_position: int | None = None,
    current_head_position: int | None = None,
    produced_for_revision: str | None = None,
    current_draft_revision: str | None = None,
    produced_for_generation: int | None = None,
    current_generation: int | None = None,
    declined_receipt: DeclinedCheckpointReceipt | None = None,
) -> AgentWorkStatus:
    """Project a closed, safe ``AgentWorkStatus`` with deterministic labels and actions.

    For ``DegradedState.LATE_RESULT``, ``summary`` is synthesized strictly from factual
    head-advancement metadata so superseded advice payloads are never surfaced.
    """
    resolved_state = state if isinstance(state, DegradedState) else DegradedState(str(state).strip())

    resolved_receipt = receipt_id
    resolved_checkpoint = checkpoint_ref
    resolved_reason = reason_code
    resolved_summary = summary

    if declined_receipt is not None:
        resolved_receipt = resolved_receipt or declined_receipt.receipt_id
        resolved_checkpoint = resolved_checkpoint or declined_receipt.checkpoint_ref
        resolved_reason = resolved_reason or declined_receipt.reason_code
        resolved_summary = resolved_summary or declined_receipt.summary

    resolved_reason = resolved_reason or _DEFAULT_REASON_BY_STATE[resolved_state]
    resolved_stale: StaleHeadDetail | None = stale_head_detail

    if resolved_state is DegradedState.LATE_RESULT:
        resolved_stale = _derive_stale_head_detail(
            stale_head_detail=stale_head_detail,
            produced_for_position=produced_for_position,
            current_head_position=current_head_position,
            produced_for_revision=produced_for_revision,
            current_draft_revision=current_draft_revision,
            produced_for_generation=produced_for_generation,
            current_generation=current_generation,
        )
        # Never echo untrusted/superseded advice payloads into late-result summaries.
        resolved_summary = f"Late result ignored; {resolved_stale.describe()}."
    else:
        resolved_summary = resolved_summary or _DEFAULT_SUMMARY_BY_STATE[resolved_state]

    resolved_actions: tuple[RecoveryAction, ...]
    if allowed_actions is None:
        resolved_actions = SAFE_ACTIONS_BY_STATE[resolved_state]
    else:
        resolved_actions = tuple(
            item if isinstance(item, RecoveryAction) else RecoveryAction(str(item).strip())
            for item in allowed_actions
        )

    return AgentWorkStatus(
        role=role,
        state=resolved_state,
        reason_code=resolved_reason,
        summary=resolved_summary,
        receipt_id=resolved_receipt,
        checkpoint_ref=resolved_checkpoint,
        age_seconds=age_seconds,
        continuing_work=tuple(continuing_work),
        allowed_actions=resolved_actions,
        stale_head_detail=resolved_stale,
    )


def project_declined_checkpoint(
    role: str,
    receipt: DeclinedCheckpointReceipt,
    *,
    continuing_work: Sequence[str] = (),
    age_seconds: int | None = None,
) -> AgentWorkStatus:
    """Project a persisted ``DeclinedCheckpointReceipt`` into a ``WAKE_DECLINED`` status."""
    return project_recovery_status(
        role=role,
        state=DegradedState.WAKE_DECLINED,
        declined_receipt=receipt,
        continuing_work=continuing_work,
        age_seconds=age_seconds,
    )


def _render_single_recovery_line(item: AgentWorkStatus) -> str:
    segments = [f"[{item.role}] {item.label} ({item.reason_code}): {item.summary}"]
    if item.stale_head_detail is not None:
        segments.append(f"stale={item.stale_head_detail.describe()}")
    if item.receipt_id is not None:
        segments.append(f"receipt={item.receipt_id}")
    if item.checkpoint_ref is not None:
        segments.append(f"checkpoint={item.checkpoint_ref}")
    if item.age_seconds is not None:
        segments.append(f"age={item.age_seconds}s")
    if item.continuing_work:
        segments.append(f"continuing={','.join(item.continuing_work)}")
    actions_text = ",".join(action.value for action in item.allowed_actions)
    segments.append(f"actions={actions_text}")
    return " | ".join(segments)


def render_recovery_summary(work: AgentWorkStatus | Sequence[AgentWorkStatus]) -> str:
    """Render a compact, deterministic recovery summary identical across TUI, Rex, Mac, and readback."""
    if isinstance(work, AgentWorkStatus):
        return _render_single_recovery_line(work)
    if not work:
        return "no active agent work"
    return "\n".join(_render_single_recovery_line(item) for item in work)
