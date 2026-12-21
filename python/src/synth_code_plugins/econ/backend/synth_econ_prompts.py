"""Normalized ordered prompt and attachment engine for Synth Econ.

Provides a single canonical ordered representation of prompt turns, prompt
parts, and binary-exact attachments across CLI arguments, site JSON payloads,
Synth Code UI builders, and ``econ-trace/1`` call records.

Design invariants:
- Exact raw bytes are preserved everywhere (no whitespace stripping or line-
  ending normalization).
- Duplicate prompt parts and duplicate attachments are preserved in exact
  occurrence order; order is never inferred from filenames and uploads are
  never silently concatenated.
- Reordering any distinct part or attachment changes the deterministic frozen
  rendered-request SHA-256 digest.
- Continuation (``resume`` / ``follow-up``) is structurally separated from
  fresh retry (``retry``); stale historical answer-dependent hints are blocked
  from leaking into fresh retries, and runs containing adaptive or unknown-
  origin parts are never silently labeled unassisted.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from .synth_econ_project import SHA, EconError, digest, encode

__all__ = [
    "ECON_TRACE_VERSION",
    "MAX_OBJECT_BYTES",
    "RENDERED_REQUEST_SCHEMA",
    "RENDERED_TURN_SCHEMA",
    "SITE_SCHEMA",
    "AssistanceClassification",
    "AuthorRole",
    "DanglingAttachmentError",
    "FreshRetryPlan",
    "FrozenRequest",
    "MissingParentError",
    "PromptAttachment",
    "PromptBuilder",
    "PromptOrigin",
    "PromptPart",
    "PromptRole",
    "PromptSequence",
    "PromptTurn",
    "PromptValidationError",
    "RunKind",
    "StaleHintLeakageError",
    "classify_assistance",
    "fork_from_draft",
    "from_econ_trace_calls",
    "from_site_json",
    "parse_cli_prompt_args",
    "plan_fresh_retry",
    "prepare_continuation",
    "prepare_fresh_retry",
    "to_econ_trace_calls",
    "to_site_json",
]

SITE_SCHEMA = "synth.econ.prompt-sequence.v1"
RENDERED_TURN_SCHEMA = "synth.econ.rendered-turn.v1"
RENDERED_REQUEST_SCHEMA = "synth.econ.rendered-request.v1"
ECON_TRACE_VERSION = "econ-trace/1"
MAX_OBJECT_BYTES = 16 * 1024 * 1024

_CALL_STATUSES = frozenset({"completed", "failed", "interrupted"})


class PromptValidationError(EconError):
    """A prompt sequence, turn, part, or CLI argument violated the contract."""


class DanglingAttachmentError(PromptValidationError):
    """An attachment is unbound, missing its bytes/object, or fails digest verification."""


class MissingParentError(PromptValidationError):
    """A follow-up, resume, downstream, or fork turn omitted its explicit parent pin."""


class StaleHintLeakageError(EconError):
    """A historical answer-dependent hint attempted to enter a fresh retry."""


class PromptOrigin(StrEnum):
    """Closed provenance enum distinguishing predetermined vs adaptive prompt parts."""

    PREDETERMINED = "predetermined"
    ADAPTIVE_HUMAN = "adaptive_human"
    ADAPTIVE_AUTOMATED = "adaptive_automated"
    UNKNOWN = "unknown"


class PromptRole(StrEnum):
    """Closed message role enum aligned with ``econ-trace/1`` ``calls[].parts[].role``."""

    SYSTEM = "system"
    DEVELOPER = "developer"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class AuthorRole(StrEnum):
    """Closed author enum aligned with ``econ-trace/1`` ``calls[].parts[].origin``."""

    HUMAN = "human"
    MODEL = "model"
    RUNNER = "runner"
    TOOL = "tool"
    UNKNOWN = "unknown"


class RunKind(StrEnum):
    """Closed run-kind enum aligned with ``econ-trace/1`` ``runs[].kind``."""

    ROOT = "root"
    RETRY = "retry"
    RESUME = "resume"
    FOLLOW_UP = "follow-up"
    DOWNSTREAM = "downstream"


_PARENT_REQUIRED_ARTIFACT_KINDS = frozenset(
    {RunKind.FOLLOW_UP, RunKind.RESUME, RunKind.DOWNSTREAM}
)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _validate_sha(value: object, label: str, *, exc_type: type[EconError] = PromptValidationError) -> str:
    if type(value) is not str or SHA.fullmatch(value) is None:
        raise exc_type(f"Invalid {label}: expected 64 lowercase hexadecimal characters")
    return value


def _validate_optional_sha(
    value: object,
    label: str,
    *,
    exc_type: type[EconError] = PromptValidationError,
) -> str | None:
    if value is None:
        return None
    return _validate_sha(value, label, exc_type=exc_type)


def _coerce_enum(value: object, enum_cls: type[StrEnum], label: str) -> Any:
    if isinstance(value, enum_cls):
        return value
    if type(value) is str:
        try:
            return enum_cls(value)
        except ValueError as err:
            allowed = ", ".join(member.value for member in enum_cls)
            raise PromptValidationError(
                f"Invalid {label} {value!r}: expected one of {allowed}"
            ) from err
    allowed = ", ".join(member.value for member in enum_cls)
    raise PromptValidationError(f"Invalid {label} {value!r}: expected one of {allowed}")


def _default_author_role(role: PromptRole, origin: PromptOrigin) -> AuthorRole:
    if origin is PromptOrigin.UNKNOWN:
        return AuthorRole.UNKNOWN
    if origin is PromptOrigin.ADAPTIVE_HUMAN:
        return AuthorRole.HUMAN
    if origin is PromptOrigin.ADAPTIVE_AUTOMATED:
        if role is PromptRole.TOOL:
            return AuthorRole.TOOL
        if role is PromptRole.ASSISTANT:
            return AuthorRole.MODEL
        return AuthorRole.RUNNER
    # PromptOrigin.PREDETERMINED
    if role is PromptRole.USER:
        return AuthorRole.HUMAN
    if role in (PromptRole.SYSTEM, PromptRole.DEVELOPER):
        return AuthorRole.RUNNER
    if role is PromptRole.ASSISTANT:
        return AuthorRole.MODEL
    return AuthorRole.TOOL


def _read_exact_file(path: Path, *, exc_type: type[EconError]) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise exc_type(f"Expected an existing regular file: {path}")
    with path.open("rb") as stream:
        raw = stream.read(MAX_OBJECT_BYTES + 1)
    if len(raw) > MAX_OBJECT_BYTES:
        raise exc_type(f"File exceeds {MAX_OBJECT_BYTES} bytes: {path}")
    return raw


def _decode_b64(value: object, label: str, *, exc_type: type[EconError]) -> bytes:
    if type(value) is not str:
        raise exc_type(f"Invalid {label}: expected base64 string")
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (UnicodeEncodeError, ValueError) as err:
        raise exc_type(f"Invalid base64 encoding for {label}") from err


def _encode_b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


@dataclass(frozen=True)
class PromptAttachment:
    """An immutable, byte-exact attachment bound to a specific ``PromptPart``."""

    content_bytes: bytes
    sha256: str = ""
    filename: str | None = None
    media_type: str = "application/octet-stream"
    role: str | None = None

    def __post_init__(self) -> None:
        if type(self.content_bytes) is not bytes:
            raise DanglingAttachmentError(
                "Attachment is missing raw content_bytes (expected bytes)"
            )
        computed = digest(self.content_bytes)
        if not self.sha256:
            object.__setattr__(self, "sha256", computed)
        else:
            checked = _validate_sha(
                self.sha256, "attachment sha256", exc_type=DanglingAttachmentError
            )
            if checked != computed:
                raise DanglingAttachmentError(
                    f"Attachment digest mismatch: declared {checked}, actual {computed}"
                )
        if self.filename is not None and (type(self.filename) is not str or not self.filename):
            raise PromptValidationError("Attachment filename must be a non-empty string or None")
        if type(self.media_type) is not str or not self.media_type:
            raise PromptValidationError("Attachment media_type must be a non-empty string")
        if self.role is not None and (type(self.role) is not str or not self.role):
            raise PromptValidationError("Attachment role must be a non-empty string or None")

    @property
    def size_bytes(self) -> int:
        return len(self.content_bytes)

    @classmethod
    def from_bytes(
        cls,
        data: bytes,
        *,
        filename: str | None = None,
        media_type: str = "application/octet-stream",
        role: str | None = None,
    ) -> PromptAttachment:
        return cls(
            content_bytes=data,
            filename=filename,
            media_type=media_type,
            role=role,
        )

    @classmethod
    def from_file(
        cls,
        path: Path | str,
        *,
        media_type: str = "application/octet-stream",
        role: str | None = None,
    ) -> PromptAttachment:
        file_path = Path(path)
        raw = _read_exact_file(file_path, exc_type=DanglingAttachmentError)
        return cls(
            content_bytes=raw,
            filename=file_path.name,
            media_type=media_type,
            role=role,
        )

    def to_site_dict(self) -> dict[str, Any]:
        return {
            "sha256": self.sha256,
            "content_b64": _encode_b64(self.content_bytes),
            "size_bytes": self.size_bytes,
            "filename": self.filename,
            "media_type": self.media_type,
            "role": self.role,
        }

    @classmethod
    def from_site_dict(cls, payload: Mapping[str, Any]) -> PromptAttachment:
        if not isinstance(payload, Mapping):
            raise DanglingAttachmentError("Attachment entry must be a JSON object")
        if "content_b64" not in payload or payload["content_b64"] is None:
            raise DanglingAttachmentError("Dangling attachment: missing content_b64 payload")
        raw = _decode_b64(
            payload["content_b64"], "attachment content_b64", exc_type=DanglingAttachmentError
        )
        declared_sha = payload.get("sha256", "")
        if declared_sha is None:
            declared_sha = ""
        return cls(
            content_bytes=raw,
            sha256=declared_sha,
            filename=payload.get("filename"),
            media_type=payload.get("media_type", "application/octet-stream"),
            role=payload.get("role"),
        )


@dataclass(frozen=True)
class PromptPart:
    """One ordered prompt part with exact bytes, provenance, and ordered attachments."""

    role: PromptRole = PromptRole.USER
    origin: PromptOrigin = PromptOrigin.PREDETERMINED
    author_role: AuthorRole | None = None
    timestamp: str | None = None
    text_bytes: bytes | None = None
    text_sha256: str | None = None
    attachments: tuple[PromptAttachment, ...] = ()
    parent_artifact_sha256: str | None = None
    triggering_evidence_sha256: str | None = None
    source_label: str | None = None

    def __post_init__(self) -> None:
        role = _coerce_enum(self.role, PromptRole, "role")
        origin = _coerce_enum(self.origin, PromptOrigin, "origin")
        author_role = (
            _default_author_role(role, origin)
            if self.author_role is None
            else _coerce_enum(self.author_role, AuthorRole, "author_role")
        )
        object.__setattr__(self, "role", role)
        object.__setattr__(self, "origin", origin)
        object.__setattr__(self, "author_role", author_role)

        if self.timestamp is not None and (type(self.timestamp) is not str or not self.timestamp):
            raise PromptValidationError("timestamp must be a non-empty ISO-8601 string or None")

        if self.text_bytes is not None:
            if type(self.text_bytes) is not bytes:
                raise PromptValidationError("text_bytes must be exact bytes or None")
            computed = digest(self.text_bytes)
            if self.text_sha256 is None:
                object.__setattr__(self, "text_sha256", computed)
            else:
                checked = _validate_sha(self.text_sha256, "text_sha256")
                if checked != computed:
                    raise PromptValidationError(
                        f"Part text digest mismatch: declared {checked}, actual {computed}"
                    )
        elif self.text_sha256 is not None:
            raise PromptValidationError("text_sha256 cannot be set when text_bytes is None")

        if isinstance(self.attachments, list):
            object.__setattr__(self, "attachments", tuple(self.attachments))
        elif type(self.attachments) is not tuple:
            raise PromptValidationError("attachments must be a tuple of PromptAttachment")

        for item in self.attachments:
            if not isinstance(item, PromptAttachment):
                raise DanglingAttachmentError(
                    f"Expected PromptAttachment, got {type(item).__name__}"
                )

        if self.text_bytes is None and len(self.attachments) == 0:
            raise PromptValidationError(
                "A PromptPart must contain text_bytes or at least one attachment"
            )

        _validate_optional_sha(self.parent_artifact_sha256, "parent_artifact_sha256")
        _validate_optional_sha(self.triggering_evidence_sha256, "triggering_evidence_sha256")

        if self.source_label is not None and (
            type(self.source_label) is not str or not self.source_label
        ):
            raise PromptValidationError("source_label must be a non-empty string or None")

    @property
    def text(self) -> str | None:
        """Display-only UTF-8 decoding; ``text_bytes`` remains the authoritative bytes."""
        if self.text_bytes is None:
            return None
        return self.text_bytes.decode("utf-8", errors="replace")

    @classmethod
    def from_text(
        cls,
        text: bytes | str,
        *,
        role: PromptRole | str = PromptRole.USER,
        origin: PromptOrigin | str = PromptOrigin.PREDETERMINED,
        author_role: AuthorRole | str | None = None,
        timestamp: str | None = None,
        attachments: Sequence[PromptAttachment] = (),
        parent_artifact_sha256: str | None = None,
        triggering_evidence_sha256: str | None = None,
        source_label: str | None = None,
    ) -> PromptPart:
        raw = text if type(text) is bytes else text.encode("utf-8") if type(text) is str else None
        if raw is None:
            raise PromptValidationError("Prompt text must be bytes or str")
        return cls(
            role=role,  # type: ignore[arg-type]
            origin=origin,  # type: ignore[arg-type]
            author_role=author_role,  # type: ignore[arg-type]
            timestamp=timestamp,
            text_bytes=raw,
            attachments=tuple(attachments),
            parent_artifact_sha256=parent_artifact_sha256,
            triggering_evidence_sha256=triggering_evidence_sha256,
            source_label=source_label,
        )

    @classmethod
    def from_file(
        cls,
        path: Path | str,
        *,
        role: PromptRole | str = PromptRole.USER,
        origin: PromptOrigin | str = PromptOrigin.PREDETERMINED,
        author_role: AuthorRole | str | None = None,
        timestamp: str | None = None,
        attachments: Sequence[PromptAttachment] = (),
        parent_artifact_sha256: str | None = None,
        triggering_evidence_sha256: str | None = None,
    ) -> PromptPart:
        file_path = Path(path)
        raw = _read_exact_file(file_path, exc_type=PromptValidationError)
        return cls(
            role=role,  # type: ignore[arg-type]
            origin=origin,  # type: ignore[arg-type]
            author_role=author_role,  # type: ignore[arg-type]
            timestamp=timestamp,
            text_bytes=raw,
            attachments=tuple(attachments),
            parent_artifact_sha256=parent_artifact_sha256,
            triggering_evidence_sha256=triggering_evidence_sha256,
            source_label=file_path.name,
        )

    def to_econ_trace_part(self) -> dict[str, Any]:
        """Serialize to an exact ``econ-trace/1`` ``calls[].parts[]`` object."""
        assert self.author_role is not None
        return {
            "role": self.role.value,
            "origin": self.author_role.value,
            "text": self.text_sha256,
            "attachments": [att.sha256 for att in self.attachments],
        }

    def to_site_dict(self) -> dict[str, Any]:
        assert self.author_role is not None
        return {
            "role": self.role.value,
            "origin": self.origin.value,
            "author_role": self.author_role.value,
            "timestamp": self.timestamp,
            "text_sha256": self.text_sha256,
            "text_b64": _encode_b64(self.text_bytes) if self.text_bytes is not None else None,
            "attachments": [att.to_site_dict() for att in self.attachments],
            "parent_artifact_sha256": self.parent_artifact_sha256,
            "triggering_evidence_sha256": self.triggering_evidence_sha256,
            "source_label": self.source_label,
        }

    @classmethod
    def from_site_dict(cls, payload: Mapping[str, Any]) -> PromptPart:
        if not isinstance(payload, Mapping):
            raise PromptValidationError("Prompt part entry must be a JSON object")
        text_b64 = payload.get("text_b64")
        text_bytes = (
            _decode_b64(text_b64, "part text_b64", exc_type=PromptValidationError)
            if text_b64 is not None
            else None
        )
        raw_attachments = payload.get("attachments", [])
        if not isinstance(raw_attachments, list):
            raise PromptValidationError("Part attachments must be an ordered list")
        attachments = tuple(PromptAttachment.from_site_dict(item) for item in raw_attachments)
        return cls(
            role=payload.get("role", PromptRole.USER),  # type: ignore[arg-type]
            origin=payload.get("origin", PromptOrigin.UNKNOWN),  # type: ignore[arg-type]
            author_role=payload.get("author_role"),  # type: ignore[arg-type]
            timestamp=payload.get("timestamp"),
            text_bytes=text_bytes,
            text_sha256=payload.get("text_sha256"),
            attachments=attachments,
            parent_artifact_sha256=payload.get("parent_artifact_sha256"),
            triggering_evidence_sha256=payload.get("triggering_evidence_sha256"),
            source_label=payload.get("source_label"),
        )


@dataclass(frozen=True)
class FrozenRequest:
    """Deterministic frozen rendered-request payload and SHA-256 digest."""

    schema: str
    rendered_bytes: bytes
    sha256: str
    turn_digests: tuple[str, ...]
    part_count: int
    attachment_count: int


def _canonical_part_wire(idx: int, part: PromptPart) -> dict[str, Any]:
    assert part.author_role is not None
    return {
        "index": idx,
        "role": part.role.value,
        "author_role": part.author_role.value,
        "text_sha256": part.text_sha256,
        "text_b64": _encode_b64(part.text_bytes) if part.text_bytes is not None else None,
        "attachments": [
            {
                "index": att_idx,
                "sha256": att.sha256,
                "size_bytes": att.size_bytes,
                "content_b64": _encode_b64(att.content_bytes),
            }
            for att_idx, att in enumerate(part.attachments)
        ],
    }


def _validate_turn_parentage(
    kind: RunKind,
    parent_run_id: str | None,
    parent_artifact_sha256: str | None,
    parent_manifest_sha256: str | None,
) -> None:
    if parent_run_id is not None and (type(parent_run_id) is not str or not parent_run_id.strip()):
        raise MissingParentError("parent_run_id must be a non-empty string when provided")
    _validate_optional_sha(
        parent_artifact_sha256, "parent_artifact_sha256", exc_type=MissingParentError
    )
    _validate_optional_sha(
        parent_manifest_sha256, "parent_manifest_sha256", exc_type=MissingParentError
    )

    if kind in _PARENT_REQUIRED_ARTIFACT_KINDS:
        if not parent_run_id or not parent_artifact_sha256:
            raise MissingParentError(
                f"Turn kind {kind.value!r} requires explicit parent_run_id and "
                "parent_artifact_sha256"
            )
        return

    if kind is RunKind.RETRY:
        if parent_artifact_sha256 is not None:
            raise PromptValidationError(
                "Fresh retry turn cannot inherit parent_artifact_sha256; "
                "use follow-up or resume for continuation"
            )
        if parent_manifest_sha256 is not None and not parent_run_id:
            raise MissingParentError("parent_manifest_sha256 requires parent_run_id")
        return

    # RunKind.ROOT
    if (
        parent_run_id is not None
        or parent_artifact_sha256 is not None
        or parent_manifest_sha256 is not None
    ):
        raise MissingParentError(
            "Root turn cannot declare parent references; use follow-up, resume, "
            "downstream, or retry"
        )


@dataclass(frozen=True)
class PromptTurn:
    """One ordered model-invocation turn containing ordered ``PromptPart`` items."""

    name: str
    parts: tuple[PromptPart, ...] = ()
    kind: RunKind = RunKind.ROOT
    parent_run_id: str | None = None
    parent_artifact_sha256: str | None = None
    parent_manifest_sha256: str | None = None
    model: str | None = None

    def __post_init__(self) -> None:
        if type(self.name) is not str or not self.name.strip():
            raise PromptValidationError("Turn name must be a non-empty string")
        kind = _coerce_enum(self.kind, RunKind, "kind")
        object.__setattr__(self, "kind", kind)
        if isinstance(self.parts, list):
            object.__setattr__(self, "parts", tuple(self.parts))
        elif type(self.parts) is not tuple:
            raise PromptValidationError("Turn parts must be a tuple of PromptPart")
        for part in self.parts:
            if not isinstance(part, PromptPart):
                raise PromptValidationError(f"Expected PromptPart, got {type(part).__name__}")
        if self.model is not None and (type(self.model) is not str or not self.model.strip()):
            raise PromptValidationError("Turn model must be a non-empty string or None")
        _validate_turn_parentage(
            kind,
            self.parent_run_id,
            self.parent_artifact_sha256,
            self.parent_manifest_sha256,
        )

    def freeze_rendered_request(self) -> FrozenRequest:
        if not self.parts:
            raise PromptValidationError(f"Cannot freeze empty turn {self.name!r}")
        payload = {
            "schema": RENDERED_TURN_SCHEMA,
            "name": self.name,
            "parts": [_canonical_part_wire(i, part) for i, part in enumerate(self.parts)],
        }
        rendered_bytes = encode(payload)
        sha = digest(rendered_bytes)
        attachment_count = sum(len(part.attachments) for part in self.parts)
        return FrozenRequest(
            schema=RENDERED_TURN_SCHEMA,
            rendered_bytes=rendered_bytes,
            sha256=sha,
            turn_digests=(sha,),
            part_count=len(self.parts),
            attachment_count=attachment_count,
        )

    def collect_objects(self) -> dict[str, bytes]:
        """Return every referenced object byte payload keyed by lowercase SHA-256."""
        objects: dict[str, bytes] = {}
        for part in self.parts:
            if part.text_bytes is not None and part.text_sha256 is not None:
                objects[part.text_sha256] = part.text_bytes
            for att in part.attachments:
                objects[att.sha256] = att.content_bytes
        if self.parts:
            frozen = self.freeze_rendered_request()
            objects[frozen.sha256] = frozen.rendered_bytes
        return objects

    def to_econ_trace_call(
        self,
        *,
        model: str = "unspecified",
        status: str = "completed",
        config_sha256: str | None = None,
        events_sha256: str | None = None,
        answer_sha256: str | None = None,
        failure_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Serialize this turn to an ``econ-trace/1`` ``runs[].calls[]`` object."""
        if status not in _CALL_STATUSES:
            raise PromptValidationError(
                f"Invalid call status {status!r}: expected one of {sorted(_CALL_STATUSES)}"
            )
        _validate_optional_sha(config_sha256, "config_sha256")
        _validate_optional_sha(events_sha256, "events_sha256")
        _validate_optional_sha(answer_sha256, "answer_sha256")
        _validate_optional_sha(failure_sha256, "failure_sha256")
        frozen = self.freeze_rendered_request()
        resolved_model = self.model or model
        if type(resolved_model) is not str or not resolved_model.strip():
            raise PromptValidationError("Call model must be a non-empty string")
        return {
            "id": self.name,
            "model": resolved_model,
            "parts": [part.to_econ_trace_part() for part in self.parts],
            "request": frozen.sha256,
            "config": config_sha256,
            "events": events_sha256,
            "answer": answer_sha256,
            "failure": failure_sha256,
            "status": status,
        }

    def preview(self) -> dict[str, Any]:
        frozen_sha = self.freeze_rendered_request().sha256 if self.parts else None
        return {
            "name": self.name,
            "kind": self.kind.value,
            "parent_run_id": self.parent_run_id,
            "parent_artifact_sha256": self.parent_artifact_sha256,
            "parent_manifest_sha256": self.parent_manifest_sha256,
            "model": self.model,
            "rendered_request_sha256": frozen_sha,
            "parts": [
                {
                    "index": idx,
                    "role": part.role.value,
                    "origin": part.origin.value,
                    "author_role": part.author_role.value if part.author_role else None,
                    "timestamp": part.timestamp,
                    "source_label": part.source_label,
                    "text_sha256": part.text_sha256,
                    "text_size_bytes": len(part.text_bytes) if part.text_bytes is not None else 0,
                    "text_preview": (
                        part.text[:160] if part.text is not None else None
                    ),
                    "parent_artifact_sha256": part.parent_artifact_sha256,
                    "triggering_evidence_sha256": part.triggering_evidence_sha256,
                    "attachments": [
                        {
                            "index": att_idx,
                            "sha256": att.sha256,
                            "size_bytes": att.size_bytes,
                            "filename": att.filename,
                            "media_type": att.media_type,
                            "role": att.role,
                        }
                        for att_idx, att in enumerate(part.attachments)
                    ],
                }
                for idx, part in enumerate(self.parts)
            ],
        }

    def to_site_dict(self) -> dict[str, Any]:
        frozen_sha = self.freeze_rendered_request().sha256 if self.parts else None
        return {
            "name": self.name,
            "kind": self.kind.value,
            "parent_run_id": self.parent_run_id,
            "parent_artifact_sha256": self.parent_artifact_sha256,
            "parent_manifest_sha256": self.parent_manifest_sha256,
            "model": self.model,
            "rendered_request_sha256": frozen_sha,
            "parts": [part.to_site_dict() for part in self.parts],
        }

    @classmethod
    def from_site_dict(cls, payload: Mapping[str, Any]) -> PromptTurn:
        if not isinstance(payload, Mapping):
            raise PromptValidationError("Turn entry must be a JSON object")
        raw_parts = payload.get("parts")
        if not isinstance(raw_parts, list) or not raw_parts:
            raise PromptValidationError("Turn must contain a non-empty ordered list of parts")
        parts = tuple(PromptPart.from_site_dict(item) for item in raw_parts)
        turn = cls(
            name=payload.get("name", ""),  # type: ignore[arg-type]
            parts=parts,
            kind=payload.get("kind", RunKind.ROOT),  # type: ignore[arg-type]
            parent_run_id=payload.get("parent_run_id"),
            parent_artifact_sha256=payload.get("parent_artifact_sha256"),
            parent_manifest_sha256=payload.get("parent_manifest_sha256"),
            model=payload.get("model"),
        )
        declared_req = payload.get("rendered_request_sha256")
        if declared_req is not None:
            checked = _validate_sha(declared_req, "turn rendered_request_sha256")
            actual = turn.freeze_rendered_request().sha256
            if checked != actual:
                raise PromptValidationError(
                    f"Turn {turn.name!r} rendered_request_sha256 mismatch: "
                    f"declared {checked}, actual {actual}"
                )
        return turn


@dataclass(frozen=True)
class AssistanceClassification:
    """Explicit assistance classification; adaptive/unknown parts are never unassisted."""

    assisted: bool
    label: str
    origins: tuple[PromptOrigin, ...]
    predetermined_parts: int
    adaptive_human_parts: int
    adaptive_automated_parts: int
    unknown_origin_parts: int
    has_parent_artifact_pin: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "assisted": self.assisted,
            "label": self.label,
            "origins": [origin.value for origin in self.origins],
            "predetermined_parts": self.predetermined_parts,
            "adaptive_human_parts": self.adaptive_human_parts,
            "adaptive_automated_parts": self.adaptive_automated_parts,
            "unknown_origin_parts": self.unknown_origin_parts,
            "has_parent_artifact_pin": self.has_parent_artifact_pin,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class PromptSequence:
    """Canonical immutable ordered sequence of prompt turns and attachments."""

    turns: tuple[PromptTurn, ...]
    task_bytes: bytes | None = None
    task_sha256: str | None = None
    problem_id: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.turns, list):
            object.__setattr__(self, "turns", tuple(self.turns))
        elif type(self.turns) is not tuple:
            raise PromptValidationError("turns must be a tuple of PromptTurn")
        if not self.turns:
            raise PromptValidationError("PromptSequence must contain at least one PromptTurn")

        seen_names: set[str] = set()
        for turn in self.turns:
            if not isinstance(turn, PromptTurn):
                raise PromptValidationError(f"Expected PromptTurn, got {type(turn).__name__}")
            if not turn.parts:
                raise PromptValidationError(
                    f"Turn {turn.name!r} must contain at least one PromptPart"
                )
            if turn.name in seen_names:
                raise PromptValidationError(f"Duplicate turn name {turn.name!r} in sequence")
            seen_names.add(turn.name)

        if self.task_bytes is not None:
            if type(self.task_bytes) is not bytes:
                raise PromptValidationError("task_bytes must be exact bytes or None")
            computed = digest(self.task_bytes)
            if self.task_sha256 is None:
                object.__setattr__(self, "task_sha256", computed)
            else:
                checked = _validate_sha(self.task_sha256, "task_sha256")
                if checked != computed:
                    raise PromptValidationError(
                        f"Task digest mismatch: declared {checked}, actual {computed}"
                    )
        elif self.task_sha256 is not None:
            _validate_sha(self.task_sha256, "task_sha256")

        if self.problem_id is not None and (
            type(self.problem_id) is not str or not self.problem_id.strip()
        ):
            raise PromptValidationError("problem_id must be a non-empty string or None")

    def freeze_rendered_request(self) -> FrozenRequest:
        """Freeze the entire ordered sequence into deterministic bytes and SHA-256."""
        turn_frozens = tuple(turn.freeze_rendered_request() for turn in self.turns)
        payload = {
            "schema": RENDERED_REQUEST_SCHEMA,
            "turns": [
                {
                    "index": idx,
                    "name": turn.name,
                    "turn_request_sha256": frozen.sha256,
                    "parts": json.loads(frozen.rendered_bytes.decode("utf-8"))["parts"],
                }
                for idx, (turn, frozen) in enumerate(
                    zip(self.turns, turn_frozens, strict=True)
                )
            ],
        }
        rendered_bytes = encode(payload)
        return FrozenRequest(
            schema=RENDERED_REQUEST_SCHEMA,
            rendered_bytes=rendered_bytes,
            sha256=digest(rendered_bytes),
            turn_digests=tuple(frozen.sha256 for frozen in turn_frozens),
            part_count=sum(frozen.part_count for frozen in turn_frozens),
            attachment_count=sum(frozen.attachment_count for frozen in turn_frozens),
        )

    def collect_objects(self) -> dict[str, bytes]:
        """Return all content-addressed objects (texts, attachments, frozen turns, task)."""
        objects: dict[str, bytes] = {}
        if self.task_bytes is not None and self.task_sha256 is not None:
            objects[self.task_sha256] = self.task_bytes
        for turn in self.turns:
            objects.update(turn.collect_objects())
        return objects

    def preview(self) -> dict[str, Any]:
        frozen = self.freeze_rendered_request()
        return {
            "schema": SITE_SCHEMA,
            "problem_id": self.problem_id,
            "task_sha256": self.task_sha256,
            "rendered_request_sha256": frozen.sha256,
            "turn_count": len(self.turns),
            "part_count": frozen.part_count,
            "attachment_count": frozen.attachment_count,
            "assistance": classify_assistance(self).to_dict(),
            "turns": [turn.preview() for turn in self.turns],
        }

    def to_site_json(self) -> dict[str, Any]:
        """Serialize to the canonical site JSON contract with exact bytes and digests."""
        frozen = self.freeze_rendered_request()
        return {
            "schema": SITE_SCHEMA,
            "problem_id": self.problem_id,
            "task_sha256": self.task_sha256,
            "task_b64": _encode_b64(self.task_bytes) if self.task_bytes is not None else None,
            "rendered_request_sha256": frozen.sha256,
            "assistance": classify_assistance(self).to_dict(),
            "turns": [turn.to_site_dict() for turn in self.turns],
        }

    @classmethod
    def from_site_json(cls, payload: Mapping[str, Any]) -> PromptSequence:
        if not isinstance(payload, Mapping):
            raise PromptValidationError("Site prompt payload must be a JSON object")
        if payload.get("schema") != SITE_SCHEMA:
            raise PromptValidationError(
                f"Unsupported prompt sequence schema {payload.get('schema')!r}; "
                f"expected {SITE_SCHEMA!r}"
            )
        raw_turns = payload.get("turns")
        if not isinstance(raw_turns, list) or not raw_turns:
            raise PromptValidationError("Site prompt payload requires a non-empty turns list")
        turns = tuple(PromptTurn.from_site_dict(item) for item in raw_turns)
        task_b64 = payload.get("task_b64")
        task_bytes = (
            _decode_b64(task_b64, "task_b64", exc_type=PromptValidationError)
            if task_b64 is not None
            else None
        )
        seq = cls(
            turns=turns,
            task_bytes=task_bytes,
            task_sha256=payload.get("task_sha256"),
            problem_id=payload.get("problem_id"),
        )
        declared_req = payload.get("rendered_request_sha256")
        if declared_req is not None:
            checked = _validate_sha(declared_req, "rendered_request_sha256")
            actual = seq.freeze_rendered_request().sha256
            if checked != actual:
                raise PromptValidationError(
                    f"Sequence rendered_request_sha256 mismatch: "
                    f"declared {checked}, actual {actual}"
                )
        return seq

    def to_econ_trace_calls(
        self,
        *,
        model: str = "unspecified",
        status: str = "completed",
        config_sha256: str | None = None,
        events_sha256: str | None = None,
        answer_sha256: str | None = None,
        failure_sha256: str | None = None,
    ) -> list[dict[str, Any]]:
        """Serialize every turn in order to ``econ-trace/1`` ``runs[].calls[]`` entries."""
        return [
            turn.to_econ_trace_call(
                model=model,
                status=status,
                config_sha256=config_sha256,
                events_sha256=events_sha256,
                answer_sha256=answer_sha256,
                failure_sha256=failure_sha256,
            )
            for turn in self.turns
        ]

    def to_econ_trace_run(
        self,
        *,
        run_id: str,
        runner: str = "synth-code",
        stage: str = "discovery",
        model: str = "unspecified",
        status: str = "completed",
        evidence: Sequence[str] = (),
        outputs: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Build a schema-valid ``econ-trace/1`` ``runs[]`` record for this sequence."""
        if type(run_id) is not str or not run_id.strip():
            raise PromptValidationError("run_id must be a non-empty string")
        if type(runner) is not str or not runner.strip():
            raise PromptValidationError("runner must be a non-empty string")
        if type(stage) is not str or not stage.strip():
            raise PromptValidationError("stage must be a non-empty string")

        # Derive run kind and explicit parents from turns (all non-root parent links).
        kinds = [turn.kind for turn in self.turns]
        non_root = [k for k in kinds if k is not RunKind.ROOT]
        run_kind = non_root[0] if non_root else RunKind.ROOT

        parents: list[dict[str, str | None]] = []
        seen_parents: set[tuple[str | None, str, str | None]] = set()
        for turn in self.turns:
            if turn.parent_run_id is not None:
                key = (turn.parent_manifest_sha256, turn.parent_run_id, turn.parent_artifact_sha256)
                if key not in seen_parents:
                    seen_parents.add(key)
                    parents.append(
                        {
                            "manifest": turn.parent_manifest_sha256,
                            "run": turn.parent_run_id,
                            "artifact": turn.parent_artifact_sha256,
                        }
                    )

        if run_kind is RunKind.ROOT and parents:
            raise MissingParentError("Root econ-trace run cannot include parents")
        if run_kind is not RunKind.ROOT and not parents:
            raise MissingParentError(
                f"Non-root econ-trace run kind {run_kind.value!r} requires at least one parent"
            )
        if run_kind in _PARENT_REQUIRED_ARTIFACT_KINDS:
            for parent in parents:
                if parent["artifact"] is None:
                    raise MissingParentError(
                        f"econ-trace run kind {run_kind.value!r} requires parent artifact SHA-256"
                    )

        validated_evidence = [_validate_sha(item, "evidence sha256") for item in evidence]
        validated_outputs = [_validate_sha(item, "output sha256") for item in outputs]

        return {
            "id": run_id,
            "runner": runner,
            "stage": stage,
            "kind": run_kind.value,
            "parents": parents,
            "calls": self.to_econ_trace_calls(model=model, status=status),
            "evidence": validated_evidence,
            "outputs": validated_outputs,
        }

    @classmethod
    def from_econ_trace_calls(
        cls,
        calls: Sequence[Mapping[str, Any]],
        objects: Mapping[str, bytes],
        *,
        task_bytes: bytes | None = None,
        problem_id: str | None = None,
        default_origin: PromptOrigin | str = PromptOrigin.UNKNOWN,
        part_origins: Sequence[Sequence[PromptOrigin | str]] | None = None,
        turn_kinds: Sequence[RunKind | str] | None = None,
        parents: Sequence[Mapping[str, Any]] | None = None,
    ) -> PromptSequence:
        """Reconstruct a ``PromptSequence`` from ``econ-trace/1`` calls and object store.

        Verifies every referenced text and attachment SHA-256 against ``objects`` and
        rejects dangling attachments or corrupted bytes.
        """
        if not isinstance(calls, Sequence) or isinstance(calls, (str, bytes)) or not calls:
            raise PromptValidationError("calls must be a non-empty sequence of econ-trace calls")
        if not isinstance(objects, Mapping):
            raise PromptValidationError("objects must be a mapping of sha256 -> bytes")

        fallback_origin = _coerce_enum(default_origin, PromptOrigin, "default_origin")
        if part_origins is not None and len(part_origins) != len(calls):
            raise PromptValidationError("part_origins length must match calls length")
        if turn_kinds is not None and len(turn_kinds) != len(calls):
            raise PromptValidationError("turn_kinds length must match calls length")

        parent_run_id: str | None = None
        parent_artifact_sha256: str | None = None
        parent_manifest_sha256: str | None = None
        if parents:
            first_parent = parents[0]
            if not isinstance(first_parent, Mapping):
                raise MissingParentError("Parent entry must be a mapping")
            parent_run_id = first_parent.get("run")
            parent_artifact_sha256 = first_parent.get("artifact")
            parent_manifest_sha256 = first_parent.get("manifest")

        turns: list[PromptTurn] = []
        for call_idx, call in enumerate(calls):
            if not isinstance(call, Mapping):
                raise PromptValidationError(f"Call {call_idx} must be a mapping")
            call_id = call.get("id")
            if type(call_id) is not str or not call_id.strip():
                raise PromptValidationError(f"Call {call_idx} missing non-empty id")
            raw_parts = call.get("parts")
            if not isinstance(raw_parts, list) or not raw_parts:
                raise PromptValidationError(f"Call {call_id!r} must contain non-empty parts")

            call_part_origins = part_origins[call_idx] if part_origins is not None else None
            if call_part_origins is not None and len(call_part_origins) != len(raw_parts):
                raise PromptValidationError(
                    f"part_origins[{call_idx}] length must match parts length"
                )

            parts: list[PromptPart] = []
            for part_idx, raw_part in enumerate(raw_parts):
                if not isinstance(raw_part, Mapping):
                    raise PromptValidationError(
                        f"Call {call_id!r} part {part_idx} must be a mapping"
                    )
                text_sha = raw_part.get("text")
                text_bytes: bytes | None = None
                if text_sha is not None:
                    checked_text_sha = _validate_sha(text_sha, "part text sha256")
                    if checked_text_sha not in objects:
                        raise PromptValidationError(
                            f"Missing text object {checked_text_sha} for call {call_id!r}"
                        )
                    text_bytes = objects[checked_text_sha]
                    if type(text_bytes) is not bytes or digest(text_bytes) != checked_text_sha:
                        raise PromptValidationError(
                            f"Corrupted text object {checked_text_sha} for call {call_id!r}"
                        )

                raw_atts = raw_part.get("attachments", [])
                if not isinstance(raw_atts, list):
                    raise DanglingAttachmentError(
                        f"Call {call_id!r} part {part_idx} attachments must be a list"
                    )
                attachments: list[PromptAttachment] = []
                for att_sha in raw_atts:
                    checked_att_sha = _validate_sha(
                        att_sha, "attachment sha256", exc_type=DanglingAttachmentError
                    )
                    if checked_att_sha not in objects:
                        raise DanglingAttachmentError(
                            f"Dangling attachment object {checked_att_sha} missing from objects"
                        )
                    att_bytes = objects[checked_att_sha]
                    attachments.append(
                        PromptAttachment(content_bytes=att_bytes, sha256=checked_att_sha)
                    )

                origin = (
                    _coerce_enum(call_part_origins[part_idx], PromptOrigin, "origin")
                    if call_part_origins is not None
                    else fallback_origin
                )
                parts.append(
                    PromptPart(
                        role=raw_part.get("role"),  # type: ignore[arg-type]
                        origin=origin,
                        author_role=raw_part.get("origin"),  # type: ignore[arg-type]
                        text_bytes=text_bytes,
                        text_sha256=text_sha,
                        attachments=tuple(attachments),
                    )
                )

            kind = (
                _coerce_enum(turn_kinds[call_idx], RunKind, "kind")
                if turn_kinds is not None
                else (
                    RunKind.FOLLOW_UP
                    if parent_run_id and parent_artifact_sha256 and call_idx == 0
                    else RunKind.ROOT
                )
            )
            use_parent = kind is not RunKind.ROOT
            turn = PromptTurn(
                name=call_id,
                parts=tuple(parts),
                kind=kind,
                parent_run_id=parent_run_id if use_parent else None,
                parent_artifact_sha256=parent_artifact_sha256 if use_parent else None,
                parent_manifest_sha256=parent_manifest_sha256 if use_parent else None,
                model=call.get("model"),
            )

            declared_req = call.get("request")
            if declared_req is not None:
                checked_req = _validate_sha(declared_req, "call request sha256")
                if checked_req in objects:
                    req_bytes = objects[checked_req]
                    if type(req_bytes) is not bytes or digest(req_bytes) != checked_req:
                        raise PromptValidationError(
                            f"Corrupted request object {checked_req} for call {call_id!r}"
                        )
                    frozen_turn = turn.freeze_rendered_request()
                    if frozen_turn.sha256 != checked_req:
                        raise PromptValidationError(
                            f"Call {call_id!r} request digest mismatch: "
                            f"declared {checked_req}, reconstructed {frozen_turn.sha256}"
                        )

            turns.append(turn)

        return cls(turns=tuple(turns), task_bytes=task_bytes, problem_id=problem_id)

    def to_builder(self) -> PromptBuilder:
        return PromptBuilder.from_sequence(self)


@dataclass
class _TurnDraft:
    name: str
    parts: list[PromptPart]
    kind: RunKind
    parent_run_id: str | None = None
    parent_artifact_sha256: str | None = None
    parent_manifest_sha256: str | None = None
    model: str | None = None


class PromptBuilder:
    """Mutable editing, preview, and freezing builder shared across UI and CLI."""

    def __init__(
        self,
        *,
        task_bytes: bytes | None = None,
        problem_id: str | None = None,
        initial_turn_name: str = "turn-1",
        kind: RunKind | str = RunKind.ROOT,
        parent_run_id: str | None = None,
        parent_artifact_sha256: str | None = None,
        parent_manifest_sha256: str | None = None,
        model: str | None = None,
    ) -> None:
        if task_bytes is not None and type(task_bytes) is not bytes:
            raise PromptValidationError("task_bytes must be exact bytes or None")
        if type(initial_turn_name) is not str or not initial_turn_name.strip():
            raise PromptValidationError("initial_turn_name must be a non-empty string")
        resolved_kind = _coerce_enum(kind, RunKind, "kind")
        _validate_turn_parentage(
            resolved_kind, parent_run_id, parent_artifact_sha256, parent_manifest_sha256
        )
        self._task_bytes: bytes | None = task_bytes
        self._task_sha256: str | None = digest(task_bytes) if task_bytes is not None else None
        self._problem_id: str | None = problem_id
        self._turns: list[_TurnDraft] = [
            _TurnDraft(
                name=initial_turn_name,
                parts=[],
                kind=resolved_kind,
                parent_run_id=parent_run_id,
                parent_artifact_sha256=parent_artifact_sha256,
                parent_manifest_sha256=parent_manifest_sha256,
                model=model,
            )
        ]

    @property
    def task_bytes(self) -> bytes | None:
        return self._task_bytes

    @property
    def task_sha256(self) -> str | None:
        return self._task_sha256

    @property
    def turn_count(self) -> int:
        return len(self._turns)

    @classmethod
    def from_sequence(cls, sequence: PromptSequence) -> PromptBuilder:
        first = sequence.turns[0]
        builder = cls(
            task_bytes=sequence.task_bytes,
            problem_id=sequence.problem_id,
            initial_turn_name=first.name,
            kind=first.kind,
            parent_run_id=first.parent_run_id,
            parent_artifact_sha256=first.parent_artifact_sha256,
            parent_manifest_sha256=first.parent_manifest_sha256,
            model=first.model,
        )
        builder._turns[0].parts = list(first.parts)
        for turn in sequence.turns[1:]:
            builder._turns.append(
                _TurnDraft(
                    name=turn.name,
                    parts=list(turn.parts),
                    kind=turn.kind,
                    parent_run_id=turn.parent_run_id,
                    parent_artifact_sha256=turn.parent_artifact_sha256,
                    parent_manifest_sha256=turn.parent_manifest_sha256,
                    model=turn.model,
                )
            )
        return builder

    def _resolve_turn(self, turn_index: int) -> _TurnDraft:
        if type(turn_index) is not int:
            raise PromptValidationError("turn_index must be an integer")
        try:
            return self._turns[turn_index]
        except IndexError as err:
            raise PromptValidationError(
                f"turn_index {turn_index} out of range (have {len(self._turns)} turns)"
            ) from err

    def add_part(
        self,
        part_or_text: PromptPart | bytes | str | None = None,
        *,
        role: PromptRole | str = PromptRole.USER,
        origin: PromptOrigin | str = PromptOrigin.PREDETERMINED,
        author_role: AuthorRole | str | None = None,
        timestamp: str | None = None,
        attachments: Sequence[PromptAttachment] = (),
        parent_artifact_sha256: str | None = None,
        triggering_evidence_sha256: str | None = None,
        source_label: str | None = None,
        turn_index: int = -1,
    ) -> PromptBuilder:
        """Append a ``PromptPart`` in occurrence order (preserving exact bytes & duplicates)."""
        turn = self._resolve_turn(turn_index)
        if isinstance(part_or_text, PromptPart):
            part = part_or_text
        else:
            text_bytes: bytes | None
            if part_or_text is None:
                text_bytes = None
            elif type(part_or_text) is bytes:
                text_bytes = part_or_text
            elif type(part_or_text) is str:
                text_bytes = part_or_text.encode("utf-8")
            else:
                raise PromptValidationError(
                    f"Expected PromptPart, bytes, str, or None; got {type(part_or_text).__name__}"
                )
            part = PromptPart(
                role=role,  # type: ignore[arg-type]
                origin=origin,  # type: ignore[arg-type]
                author_role=author_role,  # type: ignore[arg-type]
                timestamp=timestamp,
                text_bytes=text_bytes,
                attachments=tuple(attachments),
                parent_artifact_sha256=parent_artifact_sha256,
                triggering_evidence_sha256=triggering_evidence_sha256,
                source_label=source_label,
            )
        turn.parts.append(part)
        return self

    def reorder_parts(self, turn_index: int, new_order: Sequence[int]) -> PromptBuilder:
        """Reorder parts in ``turn_index`` according to an exact permutation ``new_order``."""
        turn = self._resolve_turn(turn_index)
        n = len(turn.parts)
        order = list(new_order)
        if len(order) != n or any(type(i) is not int for i in order) or sorted(order) != list(range(n)):
            raise PromptValidationError(
                f"new_order must be an exact permutation of 0..{n - 1}, got {order!r}"
            )
        turn.parts = [turn.parts[i] for i in order]
        return self

    def reorder_attachments(
        self,
        turn_index: int,
        part_index: int,
        new_order: Sequence[int],
    ) -> PromptBuilder:
        """Reorder attachments on a specific part according to an exact permutation."""
        turn = self._resolve_turn(turn_index)
        if type(part_index) is not int or not (-len(turn.parts) <= part_index < len(turn.parts)):
            raise PromptValidationError(f"part_index {part_index} out of range")
        part = turn.parts[part_index]
        n = len(part.attachments)
        order = list(new_order)
        if len(order) != n or any(type(i) is not int for i in order) or sorted(order) != list(range(n)):
            raise PromptValidationError(
                f"new_order must be an exact permutation of 0..{n - 1}, got {order!r}"
            )
        reordered = tuple(part.attachments[i] for i in order)
        turn.parts[part_index] = replace(part, attachments=reordered)
        return self

    def remove_part(self, turn_index: int, part_index: int) -> PromptPart:
        """Remove and return the part at ``(turn_index, part_index)``."""
        turn = self._resolve_turn(turn_index)
        if type(part_index) is not int or not (-len(turn.parts) <= part_index < len(turn.parts)):
            raise PromptValidationError(f"part_index {part_index} out of range")
        return turn.parts.pop(part_index)

    def attach(
        self,
        turn_index: int,
        part_index: int,
        attachment: PromptAttachment,
    ) -> PromptBuilder:
        """Attach a validated ``PromptAttachment`` to an existing part in exact order."""
        if not isinstance(attachment, PromptAttachment):
            raise DanglingAttachmentError(
                f"Expected PromptAttachment, got {type(attachment).__name__}"
            )
        turn = self._resolve_turn(turn_index)
        if not turn.parts:
            raise DanglingAttachmentError(
                f"Cannot attach to turn {turn.name!r} before adding a prompt part"
            )
        if type(part_index) is not int or not (-len(turn.parts) <= part_index < len(turn.parts)):
            raise DanglingAttachmentError(
                f"Dangling attachment: part_index {part_index} does not exist in turn {turn.name!r}"
            )
        part = turn.parts[part_index]
        turn.parts[part_index] = replace(part, attachments=(*part.attachments, attachment))
        return self

    def next_turn(
        self,
        name: str | None = None,
        *,
        kind: RunKind | str | None = None,
        parent_run_id: str | None = None,
        parent_artifact_sha256: str | None = None,
        parent_manifest_sha256: str | None = None,
        model: str | None = None,
    ) -> PromptBuilder:
        """Start a new ordered turn; follow-up/resume/downstream turns require parent pins."""
        resolved_name = name if name is not None else f"turn-{len(self._turns) + 1}"
        if type(resolved_name) is not str or not resolved_name.strip():
            raise PromptValidationError("Turn name must be a non-empty string")
        if any(existing.name == resolved_name for existing in self._turns):
            raise PromptValidationError(f"Duplicate turn name {resolved_name!r}")

        if kind is None:
            if parent_run_id is not None or parent_artifact_sha256 is not None:
                resolved_kind = RunKind.FOLLOW_UP
            else:
                resolved_kind = RunKind.ROOT
        else:
            resolved_kind = _coerce_enum(kind, RunKind, "kind")

        _validate_turn_parentage(
            resolved_kind, parent_run_id, parent_artifact_sha256, parent_manifest_sha256
        )
        self._turns.append(
            _TurnDraft(
                name=resolved_name,
                parts=[],
                kind=resolved_kind,
                parent_run_id=parent_run_id,
                parent_artifact_sha256=parent_artifact_sha256,
                parent_manifest_sha256=parent_manifest_sha256,
                model=model,
            )
        )
        return self

    def fork_from_draft(
        self,
        parent_run_id: str,
        draft_bytes: bytes,
        *,
        prompt_text: bytes | str | None = None,
        draft_filename: str | None = "draft.md",
        draft_media_type: str = "text/markdown",
        turn_name: str = "fork-from-draft",
        role: PromptRole | str = PromptRole.USER,
        origin: PromptOrigin | str = PromptOrigin.ADAPTIVE_HUMAN,
        author_role: AuthorRole | str | None = None,
        parent_manifest_sha256: str | None = None,
        timestamp: str | None = None,
        model: str | None = None,
    ) -> PromptBuilder:
        """Fork a new follow-up builder pinned to a prior run's saved draft bytes.

        The original builder and original ``task_bytes`` remain completely untouched.
        """
        return fork_from_draft(
            parent_run_id,
            draft_bytes,
            task_bytes=self._task_bytes,
            problem_id=self._problem_id,
            prompt_text=prompt_text,
            draft_filename=draft_filename,
            draft_media_type=draft_media_type,
            turn_name=turn_name,
            role=role,
            origin=origin,
            author_role=author_role,
            parent_manifest_sha256=parent_manifest_sha256,
            timestamp=timestamp,
            model=model,
        )

    def build(self) -> PromptSequence:
        turns = tuple(
            PromptTurn(
                name=draft.name,
                parts=tuple(draft.parts),
                kind=draft.kind,
                parent_run_id=draft.parent_run_id,
                parent_artifact_sha256=draft.parent_artifact_sha256,
                parent_manifest_sha256=draft.parent_manifest_sha256,
                model=draft.model,
            )
            for draft in self._turns
        )
        return PromptSequence(
            turns=turns,
            task_bytes=self._task_bytes,
            task_sha256=self._task_sha256,
            problem_id=self._problem_id,
        )

    def preview(self) -> dict[str, Any]:
        """Structured preview of all turns, parts, attachments, and digests."""
        if all(draft.parts for draft in self._turns):
            return self.build().preview()
        turns = [
            PromptTurn(
                name=draft.name,
                parts=tuple(draft.parts),
                kind=draft.kind,
                parent_run_id=draft.parent_run_id,
                parent_artifact_sha256=draft.parent_artifact_sha256,
                parent_manifest_sha256=draft.parent_manifest_sha256,
                model=draft.model,
            ).preview()
            for draft in self._turns
        ]
        return {
            "schema": SITE_SCHEMA,
            "problem_id": self._problem_id,
            "task_sha256": self._task_sha256,
            "rendered_request_sha256": None,
            "turn_count": len(turns),
            "part_count": sum(len(draft.parts) for draft in self._turns),
            "attachment_count": sum(
                len(part.attachments) for draft in self._turns for part in draft.parts
            ),
            "turns": turns,
        }

    def freeze_rendered_request(self) -> FrozenRequest:
        return self.build().freeze_rendered_request()


def fork_from_draft(
    parent_run_id: str,
    draft_bytes: bytes,
    *,
    task_bytes: bytes | None = None,
    problem_id: str | None = None,
    prompt_text: bytes | str | None = None,
    draft_filename: str | None = "draft.md",
    draft_media_type: str = "text/markdown",
    turn_name: str = "fork-from-draft",
    role: PromptRole | str = PromptRole.USER,
    origin: PromptOrigin | str = PromptOrigin.ADAPTIVE_HUMAN,
    author_role: AuthorRole | str | None = None,
    parent_manifest_sha256: str | None = None,
    timestamp: str | None = None,
    model: str | None = None,
) -> PromptBuilder:
    """Create a follow-up ``PromptBuilder`` forked from a failed/prior run's saved draft.

    Preserves ``task_bytes`` untouched and pins ``parent_run_id`` + exact draft SHA-256.
    """
    if type(parent_run_id) is not str or not parent_run_id.strip():
        raise MissingParentError("fork_from_draft requires a non-empty parent_run_id")
    if type(draft_bytes) is not bytes:
        raise DanglingAttachmentError("fork_from_draft requires exact draft_bytes")

    draft_attachment = PromptAttachment(
        content_bytes=draft_bytes,
        filename=draft_filename,
        media_type=draft_media_type,
        role="draft",
    )
    builder = PromptBuilder(
        task_bytes=task_bytes,
        problem_id=problem_id,
        initial_turn_name=turn_name,
        kind=RunKind.FOLLOW_UP,
        parent_run_id=parent_run_id,
        parent_artifact_sha256=draft_attachment.sha256,
        parent_manifest_sha256=parent_manifest_sha256,
        model=model,
    )
    builder.add_part(
        prompt_text,
        role=role,
        origin=origin,
        author_role=author_role,
        timestamp=timestamp,
        attachments=(draft_attachment,),
        parent_artifact_sha256=draft_attachment.sha256,
        triggering_evidence_sha256=draft_attachment.sha256,
    )
    return builder


# ---------------------------------------------------------------------------
# Cross-interface CLI / site JSON / econ-trace/1 parsers & serializers
# ---------------------------------------------------------------------------


def _resolve_cli_path(raw: str, base_dir: Path | None) -> Path:
    candidate = Path(raw)
    if base_dir is not None and not candidate.is_absolute():
        return base_dir / candidate
    return candidate


def _split_flag(token: str) -> tuple[str, str | None]:
    if token.startswith("--") and "=" in token:
        flag, val = token.split("=", 1)
        return flag, val
    return token, None


def parse_cli_prompt_args(
    argv: Sequence[str],
    *,
    base_dir: Path | str | None = None,
    task_file: Path | str | None = None,
    task_bytes: bytes | None = None,
) -> PromptSequence:
    """Parse repeatable ordered CLI prompt & attachment flags into a ``PromptSequence``.

    Supported flags:
    - ``--prompt-file <path>``: repeatable in exact occurrence order.
    - ``--attachment <path>``: bound to the immediately preceding ``--prompt-file``
      in the current turn; unattached files are rejected with
      :class:`DanglingAttachmentError`.
    - ``--role <role>``: ``system | developer | user | assistant | tool``.
    - ``--origin <origin>``: ``predetermined | adaptive_human | adaptive_automated | unknown``.
    - ``--author-role <author>``: ``human | model | runner | tool | unknown``.
    - ``--triggering-evidence <sha256>``: evidence digest for adaptive parts.
    - ``--timestamp <iso8601>``: optional explicit timestamp on the bound part.
    - ``--next-turn [name]``: start a new ordered turn (optional turn name).
    - ``--kind <kind>``: ``root | retry | resume | follow-up | downstream``.
    - ``--parent-run <id>`` / ``--parent-artifact <sha256>`` / ``--parent-manifest <sha256>``.
    - ``--model <name>`` / ``--problem <id>`` / ``--task-file <path>``.

    ``--role`` / ``--origin`` / ``--author-role`` / ``--triggering-evidence`` /
    ``--timestamp`` bind either prefix-style (before the first ``--prompt-file`` in
    a turn, applying to the next ``--prompt-file``) or postfix-style (immediately
    following a ``--prompt-file``, modifying that part just like ``--attachment``).
    """
    tokens = list(argv)
    if not tokens:
        raise PromptValidationError("No CLI prompt arguments supplied")

    root_dir = Path(base_dir) if base_dir is not None else None
    resolved_task_bytes = task_bytes
    if task_file is not None:
        if resolved_task_bytes is not None:
            raise PromptValidationError("Provide at most one of task_file or task_bytes")
        resolved_task_bytes = _read_exact_file(
            _resolve_cli_path(str(task_file), root_dir), exc_type=PromptValidationError
        )

    problem_id: str | None = None

    @dataclass
    class _CliTurn:
        name: str
        parts: list[PromptPart]
        kind: RunKind | None = None
        parent_run_id: str | None = None
        parent_artifact_sha256: str | None = None
        parent_manifest_sha256: str | None = None
        model: str | None = None

    turns: list[_CliTurn] = [_CliTurn(name="turn-1", parts=[])]
    # Track pending part-level options for prefix style (before --prompt-file).
    prefix_mode: bool | None = None
    pending_role: PromptRole | None = None
    pending_origin: PromptOrigin | None = None
    pending_author_role: AuthorRole | None = None
    pending_triggering_evidence: str | None = None
    pending_timestamp: str | None = None

    def _has_pending() -> bool:
        return any(
            v is not None
            for v in (
                pending_role,
                pending_origin,
                pending_author_role,
                pending_triggering_evidence,
                pending_timestamp,
            )
        )

    def _clear_pending() -> None:
        nonlocal pending_role, pending_origin, pending_author_role
        nonlocal pending_triggering_evidence, pending_timestamp
        pending_role = None
        pending_origin = None
        pending_author_role = None
        pending_triggering_evidence = None
        pending_timestamp = None

    def _consume_value(idx: int, flag: str, inline: str | None) -> tuple[str, int]:
        if inline is not None:
            return inline, idx + 1
        if idx + 1 >= len(tokens):
            raise PromptValidationError(f"CLI flag {flag} requires a value")
        return tokens[idx + 1], idx + 2

    i = 0
    while i < len(tokens):
        flag, inline = _split_flag(tokens[i])
        current = turns[-1]

        if flag == "--prompt-file":
            val, i = _consume_value(i, flag, inline)
            if prefix_mode is None:
                prefix_mode = False
            role = pending_role if pending_role is not None else PromptRole.USER
            origin = pending_origin if pending_origin is not None else PromptOrigin.PREDETERMINED
            part = PromptPart.from_file(
                _resolve_cli_path(val, root_dir),
                role=role,
                origin=origin,
                author_role=pending_author_role,
                timestamp=pending_timestamp,
                triggering_evidence_sha256=pending_triggering_evidence,
            )
            current.parts.append(part)
            _clear_pending()

        elif flag == "--attachment":
            val, i = _consume_value(i, flag, inline)
            if not current.parts:
                raise DanglingAttachmentError(
                    f"Unattached --attachment {val!r}: must follow a --prompt-file in the same turn"
                )
            att = PromptAttachment.from_file(_resolve_cli_path(val, root_dir))
            last = current.parts[-1]
            current.parts[-1] = replace(last, attachments=(*last.attachments, att))

        elif flag in ("--role", "--origin", "--author-role", "--triggering-evidence", "--timestamp"):
            val, i = _consume_value(i, flag, inline)
            if prefix_mode is None:
                prefix_mode = True

            if prefix_mode or not current.parts:
                if flag == "--role":
                    pending_role = _coerce_enum(val, PromptRole, "role")
                elif flag == "--origin":
                    pending_origin = _coerce_enum(val, PromptOrigin, "origin")
                elif flag == "--author-role":
                    pending_author_role = _coerce_enum(val, AuthorRole, "author_role")
                elif flag == "--triggering-evidence":
                    pending_triggering_evidence = _validate_sha(val, "triggering_evidence_sha256")
                else:
                    pending_timestamp = val
            else:
                last = current.parts[-1]
                if flag == "--role":
                    new_role = _coerce_enum(val, PromptRole, "role")
                    recomputed_author = (
                        _default_author_role(new_role, last.origin)
                        if last.author_role == _default_author_role(last.role, last.origin)
                        else last.author_role
                    )
                    current.parts[-1] = replace(last, role=new_role, author_role=recomputed_author)
                elif flag == "--origin":
                    new_origin = _coerce_enum(val, PromptOrigin, "origin")
                    recomputed_author = (
                        _default_author_role(last.role, new_origin)
                        if last.author_role == _default_author_role(last.role, last.origin)
                        else last.author_role
                    )
                    current.parts[-1] = replace(
                        last, origin=new_origin, author_role=recomputed_author
                    )
                elif flag == "--author-role":
                    new_author = _coerce_enum(val, AuthorRole, "author_role")
                    current.parts[-1] = replace(last, author_role=new_author)
                elif flag == "--triggering-evidence":
                    sha = _validate_sha(val, "triggering_evidence_sha256")
                    current.parts[-1] = replace(last, triggering_evidence_sha256=sha)
                else:
                    current.parts[-1] = replace(last, timestamp=val)

        elif flag == "--next-turn":
            if _has_pending():
                raise PromptValidationError(
                    "Part options (--role/--origin/...) cannot be left unbound before --next-turn"
                )
            if not current.parts:
                raise PromptValidationError(
                    f"Turn {current.name!r} has no --prompt-file before --next-turn"
                )
            if inline is not None:
                turn_name = inline
                i += 1
            elif i + 1 < len(tokens) and not tokens[i + 1].startswith("--"):
                turn_name = tokens[i + 1]
                i += 2
            else:
                turn_name = f"turn-{len(turns) + 1}"
                i += 1
            turns.append(_CliTurn(name=turn_name, parts=[]))

        elif flag == "--kind":
            val, i = _consume_value(i, flag, inline)
            current.kind = _coerce_enum(val, RunKind, "kind")

        elif flag == "--parent-run":
            val, i = _consume_value(i, flag, inline)
            current.parent_run_id = val

        elif flag == "--parent-artifact":
            val, i = _consume_value(i, flag, inline)
            current.parent_artifact_sha256 = _validate_sha(
                val, "parent_artifact_sha256", exc_type=MissingParentError
            )

        elif flag == "--parent-manifest":
            val, i = _consume_value(i, flag, inline)
            current.parent_manifest_sha256 = _validate_sha(
                val, "parent_manifest_sha256", exc_type=MissingParentError
            )

        elif flag == "--model":
            val, i = _consume_value(i, flag, inline)
            current.model = val

        elif flag == "--problem":
            val, i = _consume_value(i, flag, inline)
            problem_id = val

        elif flag == "--task-file":
            val, i = _consume_value(i, flag, inline)
            resolved_task_bytes = _read_exact_file(
                _resolve_cli_path(val, root_dir), exc_type=PromptValidationError
            )

        else:
            raise PromptValidationError(f"Unrecognized CLI prompt argument: {tokens[i]!r}")

    if _has_pending():
        raise PromptValidationError(
            "Dangling part options (--role/--origin/...) without a following --prompt-file"
        )

    built_turns: list[PromptTurn] = []
    for draft in turns:
        if not draft.parts:
            raise PromptValidationError(f"Turn {draft.name!r} has no --prompt-file entries")
        if draft.kind is None:
            resolved_kind = (
                RunKind.FOLLOW_UP
                if draft.parent_run_id is not None or draft.parent_artifact_sha256 is not None
                else RunKind.ROOT
            )
        else:
            resolved_kind = draft.kind
        built_turns.append(
            PromptTurn(
                name=draft.name,
                parts=tuple(draft.parts),
                kind=resolved_kind,
                parent_run_id=draft.parent_run_id,
                parent_artifact_sha256=draft.parent_artifact_sha256,
                parent_manifest_sha256=draft.parent_manifest_sha256,
                model=draft.model,
            )
        )

    return PromptSequence(
        turns=tuple(built_turns),
        task_bytes=resolved_task_bytes,
        problem_id=problem_id,
    )


def to_site_json(sequence: PromptSequence) -> dict[str, Any]:
    return sequence.to_site_json()


def from_site_json(payload: Mapping[str, Any]) -> PromptSequence:
    return PromptSequence.from_site_json(payload)


def to_econ_trace_calls(
    sequence: PromptSequence,
    *,
    model: str = "unspecified",
    status: str = "completed",
    config_sha256: str | None = None,
    events_sha256: str | None = None,
    answer_sha256: str | None = None,
    failure_sha256: str | None = None,
) -> list[dict[str, Any]]:
    return sequence.to_econ_trace_calls(
        model=model,
        status=status,
        config_sha256=config_sha256,
        events_sha256=events_sha256,
        answer_sha256=answer_sha256,
        failure_sha256=failure_sha256,
    )


def from_econ_trace_calls(
    calls: Sequence[Mapping[str, Any]],
    objects: Mapping[str, bytes],
    *,
    task_bytes: bytes | None = None,
    problem_id: str | None = None,
    default_origin: PromptOrigin | str = PromptOrigin.UNKNOWN,
    part_origins: Sequence[Sequence[PromptOrigin | str]] | None = None,
    turn_kinds: Sequence[RunKind | str] | None = None,
    parents: Sequence[Mapping[str, Any]] | None = None,
) -> PromptSequence:
    return PromptSequence.from_econ_trace_calls(
        calls,
        objects,
        task_bytes=task_bytes,
        problem_id=problem_id,
        default_origin=default_origin,
        part_origins=part_origins,
        turn_kinds=turn_kinds,
        parents=parents,
    )


# ---------------------------------------------------------------------------
# Structural anti-stale-hint-leakage & assisted-run policy
# ---------------------------------------------------------------------------


def classify_assistance(sequence: PromptSequence) -> AssistanceClassification:
    """Classify whether a ``PromptSequence`` is assisted.

    Any sequence containing ``ADAPTIVE_HUMAN``, ``ADAPTIVE_AUTOMATED``, or
    ``UNKNOWN`` origin parts, triggering-evidence links, or follow-up/parent
    artifact pins is explicitly labeled ``assisted=True`` (fail-closed; never
    silently labeled unassisted).
    """
    origins_seen: list[PromptOrigin] = []
    predetermined = 0
    adaptive_human = 0
    adaptive_automated = 0
    unknown_origin = 0
    has_parent_artifact_pin = False
    reasons: list[str] = []

    def _add_reason(reason: str) -> None:
        if reason not in reasons:
            reasons.append(reason)

    for turn in sequence.turns:
        if turn.parent_artifact_sha256 is not None:
            has_parent_artifact_pin = True
            _add_reason("turn_parent_artifact_pin_present")
        if turn.kind in (RunKind.FOLLOW_UP, RunKind.RESUME):
            _add_reason(f"continuation_turn_kind:{turn.kind.value}")
        for part in turn.parts:
            if part.origin not in origins_seen:
                origins_seen.append(part.origin)
            if part.origin is PromptOrigin.PREDETERMINED:
                predetermined += 1
            elif part.origin is PromptOrigin.ADAPTIVE_HUMAN:
                adaptive_human += 1
                _add_reason("adaptive_human_part_present")
            elif part.origin is PromptOrigin.ADAPTIVE_AUTOMATED:
                adaptive_automated += 1
                _add_reason("adaptive_automated_part_present")
            else:
                unknown_origin += 1
                _add_reason("unknown_origin_part_present")

            if part.parent_artifact_sha256 is not None:
                has_parent_artifact_pin = True
                _add_reason("part_parent_artifact_pin_present")
            if part.triggering_evidence_sha256 is not None:
                _add_reason("triggering_evidence_present")

    assisted = bool(reasons)
    return AssistanceClassification(
        assisted=assisted,
        label="assisted" if assisted else "unassisted",
        origins=tuple(origins_seen),
        predetermined_parts=predetermined,
        adaptive_human_parts=adaptive_human,
        adaptive_automated_parts=adaptive_automated,
        unknown_origin_parts=unknown_origin,
        has_parent_artifact_pin=has_parent_artifact_pin,
        reasons=tuple(reasons),
    )


def prepare_continuation(
    sequence: PromptSequence,
    *,
    kind: RunKind | str = RunKind.FOLLOW_UP,
    parent_run_id: str,
    parent_artifact_sha256: str,
    next_turn_name: str | None = None,
    parts: Sequence[PromptPart] = (),
    parent_manifest_sha256: str | None = None,
    model: str | None = None,
) -> PromptSequence:
    """Create an explicit continuation (``follow-up`` or ``resume``) with parent pin.

    Structurally distinct from :func:`prepare_fresh_retry`: continuation inherits an
    explicit parent artifact digest and preserves original ``task_bytes`` untouched.
    """
    resolved_kind = _coerce_enum(kind, RunKind, "kind")
    if resolved_kind not in (RunKind.FOLLOW_UP, RunKind.RESUME):
        raise PromptValidationError(
            "prepare_continuation only accepts kind='follow-up' or kind='resume'"
        )
    if not parts:
        raise PromptValidationError("prepare_continuation requires at least one PromptPart")
    builder = sequence.to_builder()
    builder.next_turn(
        name=next_turn_name,
        kind=resolved_kind,
        parent_run_id=parent_run_id,
        parent_artifact_sha256=parent_artifact_sha256,
        parent_manifest_sha256=parent_manifest_sha256,
        model=model,
    )
    for part in parts:
        builder.add_part(part)
    return builder.build()


@dataclass(frozen=True)
class FreshRetryPlan:
    """Result of preparing a fresh retry, including audit trail of stripped parts."""

    sequence: PromptSequence
    stripped_parts: tuple[PromptPart, ...]
    decision_rule_parts: tuple[PromptPart, ...]
    assistance: AssistanceClassification


def _normalize_decision_rule_output(
    raw_output: object,
    *,
    current_answer_sha256: str,
) -> tuple[PromptPart, ...]:
    if raw_output is None:
        return ()
    if isinstance(raw_output, (PromptPart, bytes, str)):
        items: list[Any] = [raw_output]
    elif isinstance(raw_output, Sequence):
        items = list(raw_output)
    else:
        raise PromptValidationError(
            "authorized_decision_rule must return None, bytes, str, PromptPart, "
            "or a sequence of those"
        )

    parts: list[PromptPart] = []
    for item in items:
        if isinstance(item, PromptPart):
            if item.origin is PromptOrigin.PREDETERMINED:
                raise StaleHintLeakageError(
                    "Decision-rule output cannot masquerade as PromptOrigin.PREDETERMINED"
                )
            if (
                item.triggering_evidence_sha256 is not None
                and item.triggering_evidence_sha256 != current_answer_sha256
            ):
                raise StaleHintLeakageError(
                    "Decision-rule output triggering_evidence_sha256 does not match "
                    "the current first answer digest"
                )
            parts.append(
                replace(
                    item,
                    origin=PromptOrigin.ADAPTIVE_AUTOMATED,
                    author_role=(
                        item.author_role
                        if item.author_role is not None
                        else AuthorRole.RUNNER
                    ),
                    triggering_evidence_sha256=current_answer_sha256,
                )
            )
        elif type(item) is bytes:
            parts.append(
                PromptPart(
                    role=PromptRole.USER,
                    origin=PromptOrigin.ADAPTIVE_AUTOMATED,
                    author_role=AuthorRole.RUNNER,
                    text_bytes=item,
                    triggering_evidence_sha256=current_answer_sha256,
                )
            )
        elif type(item) is str:
            parts.append(
                PromptPart(
                    role=PromptRole.USER,
                    origin=PromptOrigin.ADAPTIVE_AUTOMATED,
                    author_role=AuthorRole.RUNNER,
                    text_bytes=item.encode("utf-8"),
                    triggering_evidence_sha256=current_answer_sha256,
                )
            )
        else:
            raise PromptValidationError(
                f"Unsupported decision-rule output element: {type(item).__name__}"
            )
    return tuple(parts)


def plan_fresh_retry(
    sequence: PromptSequence,
    *,
    current_first_answer_sha256: str | None = None,
    current_first_answer_bytes: bytes | None = None,
    authorized_decision_rule: Callable[[Any], Any] | None = None,
    parent_run_id: str | None = None,
    on_stale: str = "raise",
) -> FreshRetryPlan:
    """Prepare a fresh ``retry`` sequence with structural anti-stale-hint enforcement.

    Policy:
    - Any part labeled ``PREDETERMINED`` (or ``UNKNOWN``) that carries historical
      evidence (``triggering_evidence_sha256`` or ``parent_artifact_sha256`` or a
      historical follow-up parent pin) ALWAYS raises :class:`StaleHintLeakageError`
      — a stale hint can never be force-injected as predetermined.
    - Any ``ADAPTIVE_HUMAN`` or ``ADAPTIVE_AUTOMATED`` part whose triggering
      evidence belonged to a prior/different answer (``triggering_evidence_sha256 !=
      current_first_answer_sha256`` or missing/historical follow-up) is blocked with
      :class:`StaleHintLeakageError` when ``on_stale="raise"`` (default), or
      automatically stripped when ``on_stale="strip"``.
    - Only clean ``PREDETERMINED`` parts plus live outputs of an explicitly
      ``authorized_decision_rule`` evaluated against the NEW answer may enter the
      resulting fresh retry sequence.
    """
    if on_stale not in ("raise", "strip"):
        raise PromptValidationError("on_stale must be 'raise' or 'strip'")

    resolved_answer_sha = _validate_optional_sha(
        current_first_answer_sha256, "current_first_answer_sha256"
    )
    if current_first_answer_bytes is not None:
        if type(current_first_answer_bytes) is not bytes:
            raise PromptValidationError("current_first_answer_bytes must be bytes or None")
        computed_answer_sha = digest(current_first_answer_bytes)
        if resolved_answer_sha is not None and resolved_answer_sha != computed_answer_sha:
            raise PromptValidationError(
                f"current_first_answer_sha256 mismatch: declared {resolved_answer_sha}, "
                f"actual {computed_answer_sha}"
            )
        resolved_answer_sha = computed_answer_sha

    if authorized_decision_rule is not None and resolved_answer_sha is None:
        raise PromptValidationError(
            "authorized_decision_rule requires current_first_answer_sha256 or "
            "current_first_answer_bytes"
        )

    clean_turns: list[PromptTurn] = []
    stripped_parts: list[PromptPart] = []

    for turn in sequence.turns:
        turn_has_historical_pin = turn.parent_artifact_sha256 is not None and (
            resolved_answer_sha is None or turn.parent_artifact_sha256 != resolved_answer_sha
        )
        turn_is_historical_followup = turn.kind in _PARENT_REQUIRED_ARTIFACT_KINDS

        kept_parts: list[PromptPart] = []
        for part in turn.parts:
            part_has_historical_evidence = (
                part.triggering_evidence_sha256 is not None
                and (
                    resolved_answer_sha is None
                    or part.triggering_evidence_sha256 != resolved_answer_sha
                )
            )
            part_has_historical_parent = (
                part.parent_artifact_sha256 is not None
                and (
                    resolved_answer_sha is None
                    or part.parent_artifact_sha256 != resolved_answer_sha
                )
            )

            # Force-injection guard: a part claiming PREDETERMINED (or UNKNOWN)
            # cannot carry historical evidence or ride inside a historical follow-up.
            if part.origin in (PromptOrigin.PREDETERMINED, PromptOrigin.UNKNOWN):
                if (
                    part.triggering_evidence_sha256 is not None
                    or part.parent_artifact_sha256 is not None
                    or turn_has_historical_pin
                    or turn_is_historical_followup
                ):
                    raise StaleHintLeakageError(
                        f"Cannot force-inject historical/answer-dependent part in turn "
                        f"{turn.name!r} as {part.origin.value!r}"
                    )
                if part.origin is PromptOrigin.UNKNOWN:
                    if on_stale == "raise":
                        raise StaleHintLeakageError(
                            f"Refusing unknown-origin part in turn {turn.name!r} during fresh retry"
                        )
                    stripped_parts.append(part)
                    continue
                kept_parts.append(part)
                continue

            # Adaptive parts (ADAPTIVE_HUMAN / ADAPTIVE_AUTOMATED):
            # In a fresh retry, historical human interventions and any automated
            # follow-up triggered by a prior/different answer are stale.
            is_stale_adaptive = (
                part.origin is PromptOrigin.ADAPTIVE_HUMAN
                or part.triggering_evidence_sha256 is None
                or resolved_answer_sha is None
                or part_has_historical_evidence
                or part_has_historical_parent
                or turn_has_historical_pin
                or turn_is_historical_followup
            )
            if is_stale_adaptive:
                if on_stale == "raise":
                    raise StaleHintLeakageError(
                        f"Blocked stale {part.origin.value} part in turn {turn.name!r}: "
                        f"triggering_evidence={part.triggering_evidence_sha256!r} != "
                        f"current_first_answer={resolved_answer_sha!r}"
                    )
                stripped_parts.append(part)
                continue

            # Only reachable for an ADAPTIVE_AUTOMATED part whose triggering
            # evidence strictly matches the current new first answer digest.
            kept_parts.append(part)

        if kept_parts:
            clean_turns.append(
                PromptTurn(
                    name=turn.name,
                    parts=tuple(kept_parts),
                    kind=RunKind.RETRY,
                    parent_run_id=parent_run_id,
                    parent_artifact_sha256=None,
                    parent_manifest_sha256=None,
                    model=turn.model,
                )
            )

    decision_parts: tuple[PromptPart, ...] = ()
    if authorized_decision_rule is not None:
        assert resolved_answer_sha is not None
        decision_input = (
            current_first_answer_bytes
            if current_first_answer_bytes is not None
            else resolved_answer_sha
        )
        raw_emitted = authorized_decision_rule(decision_input)
        decision_parts = _normalize_decision_rule_output(
            raw_emitted, current_answer_sha256=resolved_answer_sha
        )
        if decision_parts:
            existing_names = {turn.name for turn in clean_turns}
            next_idx = len(clean_turns) + 1
            candidate_name = f"decision-turn-{next_idx}"
            while candidate_name in existing_names:
                next_idx += 1
                candidate_name = f"decision-turn-{next_idx}"
            clean_turns.append(
                PromptTurn(
                    name=candidate_name,
                    parts=decision_parts,
                    kind=RunKind.RETRY,
                    parent_run_id=parent_run_id,
                    parent_artifact_sha256=None,
                    parent_manifest_sha256=None,
                )
            )

    if not clean_turns:
        raise PromptValidationError(
            "No predetermined or authorized parts remain after preparing fresh retry"
        )

    retry_sequence = PromptSequence(
        turns=tuple(clean_turns),
        task_bytes=sequence.task_bytes,
        task_sha256=sequence.task_sha256,
        problem_id=sequence.problem_id,
    )
    return FreshRetryPlan(
        sequence=retry_sequence,
        stripped_parts=tuple(stripped_parts),
        decision_rule_parts=decision_parts,
        assistance=classify_assistance(retry_sequence),
    )


def prepare_fresh_retry(
    sequence: PromptSequence,
    *,
    current_first_answer_sha256: str | None = None,
    current_first_answer_bytes: bytes | None = None,
    authorized_decision_rule: Callable[[Any], Any] | None = None,
    parent_run_id: str | None = None,
    on_stale: str = "raise",
) -> PromptSequence:
    """Return a sanitized fresh-retry ``PromptSequence`` (see :func:`plan_fresh_retry`)."""
    return plan_fresh_retry(
        sequence,
        current_first_answer_sha256=current_first_answer_sha256,
        current_first_answer_bytes=current_first_answer_bytes,
        authorized_decision_rule=authorized_decision_rule,
        parent_run_id=parent_run_id,
        on_stale=on_stale,
    ).sequence
