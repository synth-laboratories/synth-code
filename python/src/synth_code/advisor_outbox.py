"""Durable, cursor-paginated Advisor outbox with delivery and acknowledgement receipts (SYN-6515)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

__all__ = [
    "VALID_ACK_STATUSES",
    "AckConflict",
    "AckReceipt",
    "AckStatus",
    "AdvisorOutbox",
    "FinalAckStatus",
    "InvalidAckStatus",
    "OutboxConflict",
    "OutboxError",
    "OutboxMessage",
    "OutboxMessageNotFound",
]

AckStatus = Literal["pending", "delivered", "applied", "dismissed", "superseded"]
FinalAckStatus = Literal["applied", "dismissed", "superseded"]
from .limits import LIMITS

VALID_ACK_STATUSES: frozenset[str] = frozenset({"applied", "dismissed", "superseded"})
_MAX_LIMIT = LIMITS.advisor_outbox_rows
_SUMMARY_MAX_CHARS = LIMITS.advisor_outbox_summary_chars
_STORE_VERSION = 1


class OutboxError(ValueError):
    """Base typed refusal for Advisor outbox operations."""

    code = "advisor_outbox_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class OutboxConflict(OutboxError):
    """Raised when appending a duplicate request_id with a conflicting payload."""

    code = "advisor_outbox_conflict"


class OutboxMessageNotFound(OutboxError):
    """Raised when acknowledging an unknown outbox message ID."""

    code = "advisor_outbox_message_not_found"


class InvalidAckStatus(OutboxError):
    """Raised when acknowledging with an unsupported status."""

    code = "advisor_outbox_invalid_ack_status"


class AckConflict(OutboxError):
    """Raised when re-acknowledging a message with conflicting outcome metadata."""

    code = "advisor_outbox_ack_conflict"


class OutboxMessage(BaseModel):
    """One Advisor message persisted in a bound run's durable outbox."""

    model_config = ConfigDict(extra="forbid")

    seq: int = Field(ge=1)
    message_id: str
    binding_id: str | None = None
    sender: Literal["advisor"] = "advisor"
    request_id: str
    target_turn: str | None = None
    draft_revision: str | None = None
    summary: str
    body: str
    evidence_refs: list[dict[str, Any] | str] = Field(default_factory=list)
    created_at: str
    delivered_at: str | None = None
    acknowledged_at: str | None = None
    ack_id: str | None = None
    ack_status: AckStatus = "pending"
    ack_host_turn: str | None = None
    ack_note: str | None = None


class AckReceipt(BaseModel):
    """Durable acknowledgement receipt returned to the external host."""

    model_config = ConfigDict(extra="forbid")

    ack_id: str
    message_id: str
    seq: int = Field(ge=1)
    binding_id: str | None = None
    request_id: str
    status: FinalAckStatus
    acknowledged_at: str
    host_turn: str | None = None
    note: str | None = None


class _OutboxState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = _STORE_VERSION
    last_seq: int = Field(default=0, ge=0)
    messages: list[OutboxMessage] = Field(default_factory=list)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _deterministic_message_id(binding_id: str | None, request_id: str) -> str:
    payload = f"{binding_id or ''}:{request_id}".encode()
    return f"advmsg-{hashlib.sha256(payload).hexdigest()[:24]}"


def _normalize_optional_text(value: str | None, *, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise OutboxError(f"{field} must be a string")
    stripped = value.strip()
    return stripped or None


def _normalize_evidence_refs(
    evidence_refs: Sequence[dict[str, Any] | str] | None,
) -> list[dict[str, Any] | str]:
    if not evidence_refs:
        return []
    normalized: list[dict[str, Any] | str] = []
    for item in evidence_refs:
        if isinstance(item, str):
            text = item.strip()
            if not text:
                raise OutboxError("evidence_refs strings must be non-empty")
            normalized.append(text)
        elif isinstance(item, dict):
            # Validate JSON serializability up front so persistence cannot fail mid-write.
            try:
                encoded = json.dumps(item, ensure_ascii=False)
                normalized.append(json.loads(encoded))
            except (TypeError, ValueError) as error:
                raise OutboxError("evidence_refs dicts must be JSON-serializable") from error
        else:
            raise OutboxError("evidence_refs items must be strings or dicts")
    return normalized


def _canonical_body(body: str) -> str:
    try:
        parsed = json.loads(body)
    except ValueError:
        return body
    if isinstance(parsed, (dict, list)):
        return json.dumps(
            parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
    return body


def _derive_summary(summary: str, body: str) -> str:
    cleaned = summary.strip()
    if cleaned:
        return cleaned[:_SUMMARY_MAX_CHARS]
    first_line = next((line.strip() for line in body.splitlines() if line.strip()), "")
    if not first_line:
        raise OutboxError("Outbox message requires a non-empty summary or body")
    return first_line[:_SUMMARY_MAX_CHARS]


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    _ensure_private_dir(path.parent)
    encoded = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    candidate: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as pending:
            candidate = Path(pending.name)
            os.chmod(candidate, 0o600)
            pending.write(encoded)
            pending.flush()
            os.fsync(pending.fileno())
        os.replace(candidate, path)
        os.chmod(path, 0o600)
        candidate = None
    finally:
        if candidate is not None:
            candidate.unlink(missing_ok=True)


class AdvisorOutbox:
    """File-backed durable outbox scoped to one bound run state directory."""

    def __init__(self, state_dir: Path, *, binding_id: str | None = None) -> None:
        self.state_dir = Path(state_dir)
        self.binding_id = binding_id
        self.path = self.state_dir / "advisor_outbox.json"
        self._lock_path = self.state_dir / "advisor_outbox.lock"

    @contextmanager
    def _locked(self) -> Iterator[None]:
        _ensure_private_dir(self.state_dir)
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.chmod(self._lock_path, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _load_unlocked(self) -> _OutboxState:
        if not self.path.exists():
            return _OutboxState()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return _OutboxState.model_validate(raw)
        except (OSError, ValueError, ValidationError) as error:
            raise OutboxError(
                f"Advisor outbox store at {self.path} is unreadable or corrupt",
                code="advisor_outbox_corrupt",
            ) from error

    def _save_unlocked(self, state: _OutboxState) -> None:
        _atomic_write_json(self.path, state.model_dump(mode="json"))

    def append(
        self,
        request_id: str,
        summary: str,
        body: str,
        *,
        binding_id: str | None = None,
        sender: Literal["advisor"] = "advisor",
        target_turn: str | None = None,
        draft_revision: str | None = None,
        evidence_refs: Sequence[dict[str, Any] | str] = (),
    ) -> OutboxMessage:
        """Append an Advisor message idempotently keyed by ``request_id``."""
        if not isinstance(request_id, str) or not request_id.strip():
            raise OutboxError("request_id must be a non-empty string")
        if sender != "advisor":
            raise OutboxError("Only advisor messages may be appended to AdvisorOutbox")
        if not isinstance(summary, str) or not isinstance(body, str):
            raise OutboxError("summary and body must be strings")

        clean_request_id = request_id.strip()
        clean_summary = _derive_summary(summary, body)
        clean_body = body if body.strip() else clean_summary
        effective_binding = (
            binding_id if binding_id is not None else self.binding_id
        )
        clean_target_turn = _normalize_optional_text(target_turn, field="target_turn")
        clean_draft_revision = _normalize_optional_text(
            draft_revision, field="draft_revision"
        )
        clean_evidence = _normalize_evidence_refs(evidence_refs)

        with self._locked():
            state = self._load_unlocked()
            for existing in state.messages:
                if existing.request_id == clean_request_id:
                    conflicts: list[str] = []
                    comparisons = (
                        ("binding_id", existing.binding_id, effective_binding),
                        ("sender", existing.sender, sender),
                        ("target_turn", existing.target_turn, clean_target_turn),
                        ("draft_revision", existing.draft_revision, clean_draft_revision),
                        ("summary", existing.summary, clean_summary),
                        (
                            "body",
                            _canonical_body(existing.body),
                            _canonical_body(clean_body),
                        ),
                        ("evidence_refs", existing.evidence_refs, clean_evidence),
                    )
                    for field_name, prior_val, next_val in comparisons:
                        if prior_val != next_val:
                            conflicts.append(field_name)
                    if conflicts:
                        joined = ", ".join(conflicts)
                        raise OutboxConflict(
                            f"Outbox message for request_id {clean_request_id!r} already "
                            f"exists with conflicting payload ({joined})"
                        )
                    return existing.model_copy(deep=True)

            next_seq = max(state.last_seq, state.messages[-1].seq if state.messages else 0) + 1
            message = OutboxMessage(
                seq=next_seq,
                message_id=_deterministic_message_id(effective_binding, clean_request_id),
                binding_id=effective_binding,
                sender="advisor",
                request_id=clean_request_id,
                target_turn=clean_target_turn,
                draft_revision=clean_draft_revision,
                summary=clean_summary,
                body=clean_body,
                evidence_refs=clean_evidence,
                created_at=_utc_now(),
                ack_status="pending",
            )
            state.last_seq = next_seq
            state.messages.append(message)
            self._save_unlocked(state)
            return message.model_copy(deep=True)

    def list_since(self, after_seq: int = 0, limit: int = 50) -> dict[str, Any]:
        """Observational read of messages strictly after ``after_seq`` without mutating state."""
        if type(after_seq) is not int or after_seq < 0:
            raise OutboxError("after_seq must be a non-negative integer")
        if type(limit) is not int or limit < 1 or limit > _MAX_LIMIT:
            raise OutboxError(f"limit must be an integer between 1 and {_MAX_LIMIT}")

        with self._locked():
            state = self._load_unlocked()
            eligible = [msg for msg in state.messages if msg.seq > after_seq]
            page = eligible[:limit]
            has_more = len(eligible) > limit
            cursor = page[-1].seq if page else after_seq
            return {
                "messages": [msg.model_dump(mode="json") for msg in page],
                "cursor": cursor,
                "has_more": has_more,
            }

    def acknowledge(
        self,
        message_id: str,
        status: str = "applied",
        host_turn: str | None = None,
        note: str | None = None,
    ) -> AckReceipt:
        """Persist an idempotent acknowledgement receipt for one outbox message."""
        if not isinstance(message_id, str) or not message_id.strip():
            raise OutboxMessageNotFound("message_id must be a non-empty string")
        if not isinstance(status, str) or status not in VALID_ACK_STATUSES:
            allowed = ", ".join(sorted(VALID_ACK_STATUSES))
            raise InvalidAckStatus(
                f"Invalid ack status {status!r}; expected one of: {allowed}"
            )

        clean_id = message_id.strip()
        clean_turn = _normalize_optional_text(host_turn, field="host_turn")
        clean_note = _normalize_optional_text(note, field="note")

        with self._locked():
            state = self._load_unlocked()
            target = next(
                (msg for msg in state.messages if msg.message_id == clean_id), None
            )
            if target is None:
                raise OutboxMessageNotFound(f"Unknown advisor outbox message: {clean_id}")

            if target.acknowledged_at is not None:
                if (
                    target.ack_status == status
                    and target.ack_host_turn == clean_turn
                    and target.ack_note == clean_note
                ):
                    return AckReceipt(
                        ack_id=target.ack_id or f"ack-{target.message_id}",
                        message_id=target.message_id,
                        seq=target.seq,
                        binding_id=target.binding_id,
                        request_id=target.request_id,
                        status=target.ack_status,  # type: ignore[arg-type]
                        acknowledged_at=target.acknowledged_at,
                        host_turn=target.ack_host_turn,
                        note=target.ack_note,
                    )
                raise AckConflict(
                    f"Message {clean_id} was already acknowledged as {target.ack_status!r}"
                )

            now = _utc_now()
            ack_id = f"ack-{uuid4().hex}"
            if target.delivered_at is None:
                target.delivered_at = now
            target.acknowledged_at = now
            target.ack_id = ack_id
            target.ack_status = status  # type: ignore[assignment]
            target.ack_host_turn = clean_turn
            target.ack_note = clean_note
            self._save_unlocked(state)

            return AckReceipt(
                ack_id=ack_id,
                message_id=target.message_id,
                seq=target.seq,
                binding_id=target.binding_id,
                request_id=target.request_id,
                status=status,  # type: ignore[arg-type]
                acknowledged_at=now,
                host_turn=clean_turn,
                note=clean_note,
            )

    def get(self, message_id: str) -> OutboxMessage | None:
        """Fetch one message by ``message_id`` without mutating delivery state."""
        with self._locked():
            state = self._load_unlocked()
            for msg in state.messages:
                if msg.message_id == message_id:
                    return msg.model_copy(deep=True)
            return None

    def get_by_request_id(self, request_id: str) -> OutboxMessage | None:
        """Fetch one message by ``request_id`` without mutating delivery state."""
        with self._locked():
            state = self._load_unlocked()
            for msg in state.messages:
                if msg.request_id == request_id:
                    return msg.model_copy(deep=True)
            return None

    def summary(self) -> dict[str, Any]:
        """Return counts by acknowledgement status and the latest cursor."""
        with self._locked():
            state = self._load_unlocked()
            messages = state.messages
            return {
                "total": len(messages),
                "latest_seq": messages[-1].seq if messages else 0,
                "pending": sum(1 for msg in messages if msg.ack_status == "pending"),
                "delivered": sum(1 for msg in messages if msg.ack_status == "delivered"),
                "applied": sum(1 for msg in messages if msg.ack_status == "applied"),
                "dismissed": sum(1 for msg in messages if msg.ack_status == "dismissed"),
                "superseded": sum(1 for msg in messages if msg.ack_status == "superseded"),
                "unacknowledged": sum(
                    1 for msg in messages if msg.acknowledged_at is None
                ),
            }
