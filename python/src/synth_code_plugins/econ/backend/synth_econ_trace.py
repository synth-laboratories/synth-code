"""Complete `econ-trace/1` research trace capture, lineage DAG validation, and Harbor/ATIF v2 import.

Implements a pure-stdlib portable research trace sidecar conforming strictly to
the ``econ-trace/1`` manifest contract:

- Content-addressed byte store (``TraceObjectStore``) under ``objects/<lowercase-sha256>``
  with atomic ``0o600`` writes, ``O_NOFOLLOW`` symlink refusal, exact byte preservation
  (including line endings and gzip compression), and read-time SHA-256 verification.
- Incremental manifest builder and crash-safe writer (``EconTraceStore``) that persists
  ``manifest.json`` atomically (``0o600``) after every stage/run, preserves separate
  immutable ``timed_attempts``, logs structured ``redactions`` and ``missing`` gaps, and
  enforces secret-free public/redacted exports.
- Strict bundle validator (``validate_trace_bundle``) enforcing exact ``econ-trace/1``
  schema conformance, object digest integrity, event stream readability, unique run/call
  IDs, topological DAG parentage, cycle detection, ancestry and changed-parent checks,
  failure-over-answer precedence, coverage guarantees, and optional controller-journal
  call-count/order cross-checks.
- Harbor trial & ATIF v2 canonical interchange (``import_harbor_trial``,
  ``import_atif_trajectory``, ``export_atif_trajectory``, ``validate_atif_trajectory``)
  preserving call order, branch IDs, failed calls, tool outputs, usage, runtime, and
  budgets, plus explicit historical partial imports distinguishing missing data from
  redactions.
"""

from __future__ import annotations

import errno
import gzip
import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

__all__ = [
    "ATIF_V2_SCHEMA",
    "SHA256_RE",
    "TRACE_META_SCHEMA",
    "TRACE_VERSION",
    "AtifFormatError",
    "CallStatus",
    "Coverage",
    "EconTraceStore",
    "GapKind",
    "GapRecord",
    "PartOrigin",
    "PartRole",
    "RedactionRecord",
    "RunKind",
    "TimedAttempt",
    "TraceAncestryError",
    "TraceCall",
    "TraceCoverageError",
    "TraceCycleError",
    "TraceJournalMismatchError",
    "TraceObjectStore",
    "TraceParent",
    "TracePart",
    "TraceRun",
    "TraceSecretLeakError",
    "TraceTamperError",
    "TraceValidationError",
    "ValidationReport",
    "Visibility",
    "detect_secret_tokens",
    "export_atif_trajectory",
    "import_atif_trajectory",
    "import_harbor_trial",
    "import_historical_trace",
    "sha256_bytes",
    "strip_secret_tokens",
    "validate_atif_trajectory",
    "validate_trace_bundle",
]

TRACE_VERSION = "econ-trace/1"
TRACE_META_SCHEMA = "econ-trace-meta/1"
ATIF_V2_SCHEMA = "ATIF-v2.0"

SHA256_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_ATIF_SUPPORTED_RE = re.compile(r"^ATIF-v(?P<major>[12])\.(?P<minor>[0-9]+)(?:\.[0-9]+)?$", re.ASCII)
_GZIP_MAGIC = b"\x1f\x8b"
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_MAX_OBJECT_BYTES = 256 * 1024 * 1024

_MANIFEST_KEYS = frozenset(
    {"version", "problem", "question", "coverage", "visibility", "gaps", "runs", "selected"}
)
_RUN_KEYS = frozenset({"id", "runner", "stage", "kind", "parents", "calls", "evidence", "outputs"})
_PARENT_KEYS = frozenset({"manifest", "run", "artifact"})
_CALL_KEYS = frozenset(
    {"id", "model", "parts", "request", "config", "events", "answer", "failure", "status"}
)
_PART_KEYS = frozenset({"role", "origin", "text", "attachments"})
_SELECTED_KEYS = frozenset({"run", "artifact"})

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("api_key_sk", re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github_fine_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[abpr]-[A-Za-z0-9-]{10,}\b")),
    ("private_key_pem", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    (
        "bearer_token",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{24,}\b"),
    ),
    (
        "credential_assignment",
        re.compile(
            r"(?i)\b(?:api[_-]?key|auth[_-]?token|access[_-]?token|secret[_-]?key|password)"
            r"\s*[:=]\s*['\"]?[A-Za-z0-9._/+=-]{16,}['\"]?"
        ),
    ),
)


class Coverage(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    HUMAN_ONLY = "human-only"


class Visibility(StrEnum):
    PRIVATE = "private"
    PUBLIC = "public"
    REDACTED = "redacted"


class RunKind(StrEnum):
    ROOT = "root"
    RETRY = "retry"
    RESUME = "resume"
    FOLLOW_UP = "follow-up"
    DOWNSTREAM = "downstream"


class PartRole(StrEnum):
    SYSTEM = "system"
    DEVELOPER = "developer"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class PartOrigin(StrEnum):
    HUMAN = "human"
    MODEL = "model"
    RUNNER = "runner"
    TOOL = "tool"
    UNKNOWN = "unknown"


class CallStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class GapKind(StrEnum):
    MISSING = "missing"
    REDACTED = "redacted"


_VALID_COVERAGES = frozenset(item.value for item in Coverage)
_VALID_VISIBILITIES = frozenset(item.value for item in Visibility)
_VALID_RUN_KINDS = frozenset(item.value for item in RunKind)
_VALID_PART_ROLES = frozenset(item.value for item in PartRole)
_VALID_PART_ORIGINS = frozenset(item.value for item in PartOrigin)
_VALID_CALL_STATUSES = frozenset(item.value for item in CallStatus)
_ARTIFACT_REQUIRED_KINDS = frozenset(
    {RunKind.FOLLOW_UP.value, RunKind.DOWNSTREAM.value, RunKind.RESUME.value}
)


# ---------------------------------------------------------------- exceptions


class TraceValidationError(ValueError):
    """Typed validation error for ``econ-trace/1`` bundles and objects."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class TraceTamperError(TraceValidationError):
    """Raised when a content-addressed object is missing, tampered, or a symlink."""


class TraceCycleError(TraceValidationError):
    """Raised when the run parentage graph contains a cycle."""


class TraceAncestryError(TraceValidationError):
    """Raised when run parentage is missing, non-topological, or changed."""


class TraceCoverageError(TraceValidationError):
    """Raised when coverage claims conflict with gaps, calls, or evidence."""


class TraceSecretLeakError(TraceValidationError):
    """Raised when raw credential or secret tokens are detected in a public/redacted export."""


class TraceJournalMismatchError(TraceValidationError):
    """Raised when manifest calls disagree with the controller journal's order or count."""


class AtifFormatError(TraceValidationError):
    """Raised when an ATIF trajectory payload is malformed or has an unsupported version."""


# ---------------------------------------------------------------- low-level helpers


def sha256_bytes(data: bytes) -> str:
    """Return the lowercase 64-hex SHA-256 digest of exact ``data`` bytes."""
    return hashlib.sha256(data).hexdigest()


def _is_sha256(value: object) -> bool:
    return type(value) is str and SHA256_RE.fullmatch(value) is not None


def _is_nonempty_str(value: object) -> bool:
    return type(value) is str and len(value) > 0


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _encode_json(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode(
        "utf-8"
    )


def _reject_symlink(path: Path, *, label: str) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode):
        raise TraceTamperError("symlink_refused", f"{label} must not be a symlink: {path}")


def _ensure_private_dir(path: Path) -> None:
    _reject_symlink(path, label="directory")
    if path.exists():
        if not path.is_dir():
            raise TraceTamperError("not_a_directory", f"expected directory at {path}")
        os.chmod(path, 0o700)
        return
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    _reject_symlink(path, label="directory")
    os.chmod(path, 0o700)


def _fsync_dir(directory: Path) -> None:
    flags = os.O_RDONLY | _O_NOFOLLOW | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_regular_bytes_nofollow(path: Path, *, label: str) -> bytes:
    _reject_symlink(path, label=label)
    flags = os.O_RDONLY | _O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        raise TraceTamperError("missing_file", f"{label} not found: {path}") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise TraceTamperError("symlink_refused", f"{label} is a symlink: {path}") from exc
        raise TraceTamperError("read_failed", f"unable to open {label} {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise TraceTamperError("non_regular_file", f"{label} is not a regular file: {path}")
        if st.st_size > _MAX_OBJECT_BYTES:
            raise TraceTamperError("object_too_large", f"{label} exceeds size cap: {path}")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _atomic_write_private(path: Path, data: bytes) -> None:
    """Atomically write ``data`` to ``path`` with ``0o600`` mode and zero symlink following."""
    _ensure_private_dir(path.parent)
    _reject_symlink(path, label="target file")
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}.{uuid4().hex}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW
    fd = os.open(tmp_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    os.close(fd)
    try:
        _reject_symlink(path, label="target file")
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
        _fsync_dir(path.parent)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def detect_secret_tokens(text: str) -> list[str]:
    """Return rule identifiers for any raw secret or credential tokens found in ``text``."""
    hits: list[str] = []
    for rule_id, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            hits.append(rule_id)
    return hits


def strip_secret_tokens(text: str, *, replacement: str = "[REDACTED_SECRET]") -> tuple[str, list[str]]:
    """Strip detected raw secret tokens from ``text``, returning ``(sanitized, matched_rules)``."""
    matched: list[str] = []
    updated = text
    for rule_id, pattern in _SECRET_PATTERNS:
        new_text, count = pattern.subn(replacement, updated)
        if count > 0:
            matched.append(rule_id)
            updated = new_text
    return updated, matched


def _decode_for_secret_scan(raw: bytes) -> tuple[str | None, bool]:
    """Decode raw or gzip-compressed UTF-8 text for secret scanning."""
    was_gzip = raw.startswith(_GZIP_MAGIC)
    payload = raw
    if was_gzip:
        try:
            payload = gzip.decompress(raw)
        except OSError:
            return None, True
    try:
        return payload.decode("utf-8"), was_gzip
    except UnicodeDecodeError:
        return None, was_gzip


# ---------------------------------------------------------------- content-addressed store


class TraceObjectStore:
    """Content-addressed object store under ``<bundle_dir>/objects/<lowercase-sha256>``."""

    def __init__(self, objects_dir: Path) -> None:
        self.root = Path(objects_dir)

    def ensure_initialized(self) -> None:
        _ensure_private_dir(self.root.parent)
        _ensure_private_dir(self.root)

    def object_path(self, digest: str) -> Path:
        if not _is_sha256(digest):
            raise TraceValidationError("invalid_sha256", f"expected 64-hex lowercase sha256, got {digest!r}")
        return self.root / digest

    def put_bytes(self, data: bytes) -> str:
        """Persist exact ``data`` bytes atomically (``0o600``) and return its SHA-256."""
        if not isinstance(data, (bytes, bytearray)):
            raise TraceValidationError("invalid_object_bytes", "object payload must be bytes")
        raw = bytes(data)
        digest = sha256_bytes(raw)
        self.ensure_initialized()
        target = self.object_path(digest)
        _reject_symlink(target, label=f"object {digest}")
        if target.exists():
            existing = _read_regular_bytes_nofollow(target, label=f"object {digest}")
            actual = sha256_bytes(existing)
            if actual != digest:
                raise TraceTamperError(
                    "object_digest_mismatch",
                    f"existing object {digest} tampered on disk (actual {actual})",
                )
            os.chmod(target, 0o600)
            return digest
        _atomic_write_private(target, raw)
        return digest

    def put_text(self, text: str, *, encoding: str = "utf-8") -> str:
        """Encode ``text`` without modifying line endings and store exact bytes."""
        if not isinstance(text, str):
            raise TraceValidationError("invalid_object_text", "text payload must be str")
        return self.put_bytes(text.encode(encoding))

    def put_json(self, value: object) -> str:
        """Persist canonical UTF-8 JSON bytes and return their SHA-256."""
        return self.put_bytes(_encode_json(value))

    def put_file(self, source: Path, *, allow_symlink: bool = False) -> str:
        """Store exact bytes of ``source`` (preserving line endings and compression)."""
        src = Path(source)
        if allow_symlink:
            raw = src.read_bytes()
        else:
            raw = _read_regular_bytes_nofollow(src, label=f"source file {src}")
        return self.put_bytes(raw)

    def get_bytes(self, digest: str) -> bytes:
        """Read ``digest`` without following symlinks and verify exact SHA-256 on every read."""
        target = self.object_path(digest)
        _reject_symlink(self.root, label="objects directory")
        try:
            raw = _read_regular_bytes_nofollow(target, label=f"object {digest}")
        except TraceTamperError as exc:
            if exc.code == "missing_file":
                raise TraceTamperError("missing_object", f"referenced object missing: {digest}") from exc
            raise
        actual = sha256_bytes(raw)
        if actual != digest:
            raise TraceTamperError(
                "object_digest_mismatch",
                f"object {digest} failed integrity check (actual {actual})",
            )
        return raw

    def get_text(self, digest: str, *, encoding: str = "utf-8") -> str:
        return self.get_bytes(digest).decode(encoding)

    def get_json(self, digest: str) -> Any:
        try:
            return json.loads(self.get_bytes(digest).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TraceValidationError("invalid_json_object", f"object {digest} is not valid JSON: {exc}") from exc

    def verify(self, digest: str) -> int:
        return len(self.get_bytes(digest))

    def has(self, digest: str) -> bool:
        if not _is_sha256(digest):
            return False
        target = self.root / digest
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            return False
        return stat.S_ISREG(st.st_mode)

    def list_digests(self) -> list[str]:
        if not self.root.exists():
            return []
        _reject_symlink(self.root, label="objects directory")
        digests: list[str] = []
        for entry in sorted(self.root.iterdir(), key=lambda p: p.name):
            if _is_sha256(entry.name) and not entry.is_symlink() and entry.is_file():
                digests.append(entry.name)
        return digests


# ---------------------------------------------------------------- trace data model


@dataclass(frozen=True, slots=True)
class TracePart:
    """One ordered message part within a model call."""

    role: str
    origin: str
    text: str | None = None
    attachments: tuple[str, ...] = ()

    def to_manifest_dict(self) -> dict[str, Any]:
        return {
            "role": str(self.role),
            "origin": str(self.origin),
            "text": self.text,
            "attachments": list(self.attachments),
        }

    @classmethod
    def from_manifest_dict(cls, data: Mapping[str, Any]) -> TracePart:
        return cls(
            role=str(data["role"]),
            origin=str(data["origin"]),
            text=data.get("text"),
            attachments=tuple(data.get("attachments", ())),
        )


@dataclass(frozen=True, slots=True)
class TraceParent:
    """Directed lineage edge from a child run to an earlier local or external run."""

    run: str
    artifact: str | None = None
    manifest: str | None = None

    def to_manifest_dict(self) -> dict[str, Any]:
        return {
            "manifest": self.manifest,
            "run": self.run,
            "artifact": self.artifact,
        }

    @classmethod
    def from_manifest_dict(cls, data: Mapping[str, Any]) -> TraceParent:
        return cls(
            manifest=data.get("manifest"),
            run=str(data["run"]),
            artifact=data.get("artifact"),
        )


@dataclass(frozen=True, slots=True)
class TraceCall:
    """One model invocation within a run, preserving exact digests and optional call metadata."""

    id: str
    model: str
    parts: tuple[TracePart, ...] = ()
    request: str | None = None
    config: str | None = None
    events: str | None = None
    answer: str | None = None
    failure: str | None = None
    status: str = CallStatus.COMPLETED.value
    # Rich metadata persisted alongside manifest in companion trace_meta.json and evidence
    usage: dict[str, Any] | None = None
    outcome: dict[str, Any] | None = None
    branch_id: str | None = None
    dispatch_seq: int | None = None
    started_at: str | None = None
    ended_at: str | None = None
    duration_ms: float | None = None
    budget: dict[str, Any] | None = None
    tool_calls: tuple[dict[str, Any], ...] = ()
    tool_outputs: tuple[dict[str, Any], ...] = ()

    @property
    def rendered(self) -> str | None:
        """Alias for ``request`` (rendered request digest)."""
        return self.request

    @property
    def response(self) -> str | None:
        """Alias for ``answer`` (model response digest)."""
        return self.answer

    def to_manifest_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "model": self.model,
            "parts": [part.to_manifest_dict() for part in self.parts],
            "request": self.request,
            "config": self.config,
            "events": self.events,
            "answer": self.answer,
            "failure": self.failure,
            "status": str(self.status),
        }

    def to_meta_dict(self) -> dict[str, Any]:
        meta: dict[str, Any] = {"id": self.id}
        if self.usage is not None:
            meta["usage"] = dict(self.usage)
        if self.outcome is not None:
            meta["outcome"] = dict(self.outcome)
        if self.branch_id is not None:
            meta["branch_id"] = self.branch_id
        if self.dispatch_seq is not None:
            meta["dispatch_seq"] = self.dispatch_seq
        if self.started_at is not None:
            meta["started_at"] = self.started_at
        if self.ended_at is not None:
            meta["ended_at"] = self.ended_at
        if self.duration_ms is not None:
            meta["duration_ms"] = self.duration_ms
        if self.budget is not None:
            meta["budget"] = dict(self.budget)
        if self.tool_calls:
            meta["tool_calls"] = [dict(tc) for tc in self.tool_calls]
        if self.tool_outputs:
            meta["tool_outputs"] = [dict(to) for to in self.tool_outputs]
        return meta

    @classmethod
    def from_manifest_dict(
        cls, data: Mapping[str, Any], meta: Mapping[str, Any] | None = None
    ) -> TraceCall:
        extra = meta or {}
        return cls(
            id=str(data["id"]),
            model=str(data["model"]),
            parts=tuple(TracePart.from_manifest_dict(p) for p in data.get("parts", ())),
            request=data.get("request"),
            config=data.get("config"),
            events=data.get("events"),
            answer=data.get("answer"),
            failure=data.get("failure"),
            status=str(data["status"]),
            usage=dict(extra["usage"]) if isinstance(extra.get("usage"), Mapping) else None,
            outcome=dict(extra["outcome"]) if isinstance(extra.get("outcome"), Mapping) else None,
            branch_id=extra.get("branch_id"),
            dispatch_seq=extra.get("dispatch_seq"),
            started_at=extra.get("started_at"),
            ended_at=extra.get("ended_at"),
            duration_ms=extra.get("duration_ms"),
            budget=dict(extra["budget"]) if isinstance(extra.get("budget"), Mapping) else None,
            tool_calls=tuple(extra.get("tool_calls", ())),
            tool_outputs=tuple(extra.get("tool_outputs", ())),
        )


@dataclass(frozen=True, slots=True)
class TraceRun:
    """One execution run in topological order."""

    id: str
    runner: str
    stage: str
    kind: str = RunKind.ROOT.value
    parents: tuple[TraceParent, ...] = ()
    calls: tuple[TraceCall, ...] = ()
    evidence: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()

    def to_manifest_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "runner": self.runner,
            "stage": self.stage,
            "kind": str(self.kind),
            "parents": [parent.to_manifest_dict() for parent in self.parents],
            "calls": [call.to_manifest_dict() for call in self.calls],
            "evidence": list(self.evidence),
            "outputs": list(self.outputs),
        }

    @classmethod
    def from_manifest_dict(
        cls,
        data: Mapping[str, Any],
        call_meta_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> TraceRun:
        meta_map = call_meta_by_id or {}
        return cls(
            id=str(data["id"]),
            runner=str(data["runner"]),
            stage=str(data["stage"]),
            kind=str(data["kind"]),
            parents=tuple(TraceParent.from_manifest_dict(p) for p in data.get("parents", ())),
            calls=tuple(
                TraceCall.from_manifest_dict(c, meta_map.get(str(c["id"])))
                for c in data.get("calls", ())
            ),
            evidence=tuple(data.get("evidence", ())),
            outputs=tuple(data.get("outputs", ())),
        )


@dataclass(frozen=True, slots=True)
class GapRecord:
    """Structured gap entry distinguishing missing data from intentional redactions."""

    kind: str  # "missing" | "redacted"
    description: str
    affected_stage: str | None = None
    run_id: str | None = None
    category: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in (GapKind.MISSING.value, GapKind.REDACTED.value):
            raise TraceValidationError(
                "invalid_gap_kind", f"gap kind must be 'missing' or 'redacted', got {self.kind!r}"
            )
        if not _is_nonempty_str(self.description):
            raise TraceValidationError("invalid_gap_description", "gap description must be non-empty")
        if self.kind == GapKind.REDACTED.value:
            if not _is_nonempty_str(self.category):
                raise TraceValidationError("redaction_missing_category", "redacted gap requires category")
            if not _is_nonempty_str(self.reason):
                raise TraceValidationError("redaction_missing_reason", "redacted gap requires reason")
            if not _is_nonempty_str(self.affected_stage):
                raise TraceValidationError(
                    "redaction_missing_stage", "redacted gap requires affected_stage"
                )

    def to_manifest_gap(self) -> str:
        stage_part = f" [stage={self.affected_stage}]" if self.affected_stage else ""
        if self.kind == GapKind.REDACTED.value:
            return (
                f"redacted ({self.category}){stage_part}: {self.reason} — {self.description}"
            )
        return f"missing{stage_part}: {self.description}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "description": self.description,
            "affected_stage": self.affected_stage,
            "run_id": self.run_id,
            "category": self.category,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GapRecord:
        return cls(
            kind=str(data["kind"]),
            description=str(data["description"]),
            affected_stage=data.get("affected_stage"),
            run_id=data.get("run_id"),
            category=data.get("category"),
            reason=data.get("reason"),
        )


@dataclass(frozen=True, slots=True)
class RedactionRecord:
    """Audit record for an intentional redaction or omission by category, reason, and stage."""

    category: str
    reason: str
    affected_stage: str
    run_id: str | None = None
    field_name: str | None = None
    original_sha256: str | None = None
    redacted_sha256: str | None = None

    def __post_init__(self) -> None:
        if not _is_nonempty_str(self.category):
            raise TraceValidationError("redaction_missing_category", "redaction requires category")
        if not _is_nonempty_str(self.reason):
            raise TraceValidationError("redaction_missing_reason", "redaction requires reason")
        if not _is_nonempty_str(self.affected_stage):
            raise TraceValidationError(
                "redaction_missing_stage", "redaction requires affected_stage"
            )
        if self.original_sha256 is not None and not _is_sha256(self.original_sha256):
            raise TraceValidationError("invalid_sha256", f"bad original_sha256: {self.original_sha256!r}")
        if self.redacted_sha256 is not None and not _is_sha256(self.redacted_sha256):
            raise TraceValidationError("invalid_sha256", f"bad redacted_sha256: {self.redacted_sha256!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "reason": self.reason,
            "affected_stage": self.affected_stage,
            "run_id": self.run_id,
            "field_name": self.field_name,
            "original_sha256": self.original_sha256,
            "redacted_sha256": self.redacted_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RedactionRecord:
        return cls(
            category=str(data["category"]),
            reason=str(data["reason"]),
            affected_stage=str(data["affected_stage"]),
            run_id=data.get("run_id"),
            field_name=data.get("field_name"),
            original_sha256=data.get("original_sha256"),
            redacted_sha256=data.get("redacted_sha256"),
        )


@dataclass(frozen=True, slots=True)
class TimedAttempt:
    """Immutable original timing & spend record; follow-ups may never replace a timed attempt."""

    attempt_id: str
    run_id: str
    stage: str
    status: str = CallStatus.COMPLETED.value
    wall_seconds: float | None = None
    cost_usd: float | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    result_artifact: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    evidence_sha256: str | None = None

    def __post_init__(self) -> None:
        if not _is_nonempty_str(self.attempt_id):
            raise TraceValidationError("invalid_timed_attempt", "attempt_id must be non-empty")
        if not _is_nonempty_str(self.run_id):
            raise TraceValidationError("invalid_timed_attempt", "run_id must be non-empty")
        if not _is_nonempty_str(self.stage):
            raise TraceValidationError("invalid_timed_attempt", "stage must be non-empty")
        if self.result_artifact is not None and not _is_sha256(self.result_artifact):
            raise TraceValidationError(
                "invalid_sha256", f"bad timed attempt result_artifact: {self.result_artifact!r}"
            )
        if self.evidence_sha256 is not None and not _is_sha256(self.evidence_sha256):
            raise TraceValidationError(
                "invalid_sha256", f"bad timed attempt evidence_sha256: {self.evidence_sha256!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "run_id": self.run_id,
            "stage": self.stage,
            "status": self.status,
            "wall_seconds": self.wall_seconds,
            "cost_usd": self.cost_usd,
            "usage": dict(self.usage),
            "result_artifact": self.result_artifact,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "evidence_sha256": self.evidence_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TimedAttempt:
        return cls(
            attempt_id=str(data["attempt_id"]),
            run_id=str(data["run_id"]),
            stage=str(data["stage"]),
            status=str(data.get("status", CallStatus.COMPLETED.value)),
            wall_seconds=data.get("wall_seconds"),
            cost_usd=data.get("cost_usd"),
            usage=dict(data.get("usage", {})),
            result_artifact=data.get("result_artifact"),
            started_at=data.get("started_at"),
            ended_at=data.get("ended_at"),
            evidence_sha256=data.get("evidence_sha256"),
        )


@dataclass(frozen=True, slots=True)
class ValidationReport:
    """Result returned by ``validate_trace_bundle`` on a valid ``econ-trace/1`` bundle."""

    ok: bool
    version: str
    problem: str
    coverage: str
    visibility: str
    manifest_sha256: str
    run_count: int
    call_count: int
    object_count: int
    gap_count: int
    verified_digests: tuple[str, ...]
    journal_checked: bool = False


# ---------------------------------------------------------------- incremental store


class EconTraceStore:
    """Incremental, crash-safe ``econ-trace/1`` bundle builder and persistence engine."""

    def __init__(
        self,
        bundle_dir: Path,
        *,
        problem: str,
        question_sha256: str,
        coverage: str = Coverage.PARTIAL.value,
        visibility: str = Visibility.PRIVATE.value,
        gaps: Sequence[str] = (),
        gap_records: Sequence[GapRecord] = (),
        runs: Sequence[TraceRun] = (),
        selected: Mapping[str, str] | None = None,
        redactions: Sequence[RedactionRecord] = (),
        timed_attempts: Sequence[TimedAttempt] = (),
    ) -> None:
        if not _is_nonempty_str(problem):
            raise TraceValidationError("invalid_problem", "problem must be a non-empty string")
        if not _is_sha256(question_sha256):
            raise TraceValidationError("invalid_question", f"question must be 64-hex sha256, got {question_sha256!r}")
        if str(coverage) not in _VALID_COVERAGES:
            raise TraceValidationError("invalid_coverage", f"unsupported coverage: {coverage!r}")
        if str(visibility) not in _VALID_VISIBILITIES:
            raise TraceValidationError("invalid_visibility", f"unsupported visibility: {visibility!r}")

        self.root = Path(bundle_dir)
        self.objects = TraceObjectStore(self.root / "objects")
        self.problem = problem
        self.question = question_sha256
        self.coverage = str(coverage)
        self.visibility = str(visibility)
        self.gaps: list[str] = list(gaps)
        self.gap_records: list[GapRecord] = list(gap_records)
        self.runs: list[TraceRun] = list(runs)
        self.selected: dict[str, str] | None = (
            {"run": str(selected["run"]), "artifact": str(selected["artifact"])}
            if selected is not None
            else None
        )
        self.redactions: list[RedactionRecord] = list(redactions)
        self.timed_attempts: list[TimedAttempt] = list(timed_attempts)

    @property
    def manifest_path(self) -> Path:
        return self.root / "manifest.json"

    @property
    def meta_path(self) -> Path:
        return self.root / "trace_meta.json"

    @classmethod
    def create(
        cls,
        bundle_dir: Path,
        *,
        problem: str,
        question: str | bytes | Path,
        coverage: str = Coverage.PARTIAL.value,
        visibility: str = Visibility.PRIVATE.value,
        gaps: Sequence[str | GapRecord] = (),
    ) -> EconTraceStore:
        """Create a fresh ``econ-trace/1`` bundle directory and store the exact question bytes."""
        root = Path(bundle_dir)
        _ensure_private_dir(root)
        objects = TraceObjectStore(root / "objects")
        objects.ensure_initialized()
        if isinstance(question, Path):
            question_sha = objects.put_file(question)
        elif isinstance(question, (bytes, bytearray)):
            question_sha = objects.put_bytes(bytes(question))
        elif isinstance(question, str):
            question_sha = objects.put_text(question)
        else:
            raise TraceValidationError("invalid_question", "question must be str, bytes, or Path")

        gap_strings: list[str] = []
        gap_records: list[GapRecord] = []
        for entry in gaps:
            if isinstance(entry, GapRecord):
                gap_records.append(entry)
                gap_strings.append(entry.to_manifest_gap())
            elif _is_nonempty_str(entry):
                gap_strings.append(entry)
                gap_records.append(GapRecord(kind=GapKind.MISSING.value, description=entry))
            else:
                raise TraceValidationError("invalid_gap", f"gap entry must be non-empty str or GapRecord: {entry!r}")

        store = cls(
            root,
            problem=problem,
            question_sha256=question_sha,
            coverage=coverage,
            visibility=visibility,
            gaps=gap_strings,
            gap_records=gap_records,
        )
        store._persist_meta()
        return store

    @classmethod
    def open(cls, bundle_dir: Path) -> EconTraceStore:
        """Reload an existing bundle from disk (e.g., resuming after a mid-campaign crash)."""
        root = Path(bundle_dir)
        _reject_symlink(root, label="bundle directory")
        manifest_raw = _read_regular_bytes_nofollow(root / "manifest.json", label="manifest.json")
        try:
            manifest = json.loads(manifest_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TraceValidationError("invalid_manifest_json", f"cannot parse manifest.json: {exc}") from exc
        if not isinstance(manifest, dict):
            raise TraceValidationError("invalid_manifest", "manifest.json root must be an object")

        meta: dict[str, Any] = {}
        meta_file = root / "trace_meta.json"
        if meta_file.exists():
            meta_raw = _read_regular_bytes_nofollow(meta_file, label="trace_meta.json")
            try:
                loaded_meta = json.loads(meta_raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise TraceValidationError("invalid_meta_json", f"cannot parse trace_meta.json: {exc}") from exc
            if isinstance(loaded_meta, dict):
                meta = loaded_meta

        call_meta_by_id = meta.get("calls", {}) if isinstance(meta.get("calls"), Mapping) else {}
        runs = [TraceRun.from_manifest_dict(r, call_meta_by_id) for r in manifest.get("runs", ())]
        gap_records = [
            GapRecord.from_dict(g) for g in meta.get("gap_records", ()) if isinstance(g, Mapping)
        ]
        redactions = [
            RedactionRecord.from_dict(r) for r in meta.get("redactions", ()) if isinstance(r, Mapping)
        ]
        timed_attempts = [
            TimedAttempt.from_dict(t)
            for t in meta.get("timed_attempts", ())
            if isinstance(t, Mapping)
        ]

        return cls(
            root,
            problem=str(manifest["problem"]),
            question_sha256=str(manifest["question"]),
            coverage=str(manifest["coverage"]),
            visibility=str(manifest["visibility"]),
            gaps=list(manifest.get("gaps", ())),
            gap_records=gap_records,
            runs=runs,
            selected=manifest.get("selected"),
            redactions=redactions,
            timed_attempts=timed_attempts,
        )

    # ---- content storage convenience ----

    def put_bytes(self, data: bytes) -> str:
        return self.objects.put_bytes(data)

    def put_text(self, text: str) -> str:
        return self.objects.put_text(text)

    def put_json(self, value: object) -> str:
        return self.objects.put_json(value)

    def put_file(self, source: Path, *, allow_symlink: bool = False) -> str:
        return self.objects.put_file(source, allow_symlink=allow_symlink)

    # ---- gap, redaction & timed-attempt recording ----

    def record_gap(self, gap: str | GapRecord, *, persist: bool = True) -> None:
        """Record a gap (either missing data or redaction) and update persisted state."""
        if isinstance(gap, GapRecord):
            record = gap
            text = gap.to_manifest_gap()
        elif _is_nonempty_str(gap):
            record = GapRecord(kind=GapKind.MISSING.value, description=gap)
            text = gap
        else:
            raise TraceValidationError("invalid_gap", f"invalid gap: {gap!r}")
        if text not in self.gaps:
            self.gaps.append(text)
        self.gap_records.append(record)
        if persist and self.runs and self.selected is not None:
            self.persist()
        elif persist:
            self._persist_meta()

    def record_redaction(
        self,
        redaction: RedactionRecord,
        *,
        description: str | None = None,
        persist: bool = True,
    ) -> str:
        """Record an intentional redaction by category/reason/stage and store its audit object."""
        receipt_sha = self.objects.put_json(
            {"schema": "econ-trace.redaction/1", **redaction.to_dict()}
        )
        self.redactions.append(redaction)
        gap = GapRecord(
            kind=GapKind.REDACTED.value,
            description=description or f"Redacted {redaction.field_name or 'artifact'}",
            affected_stage=redaction.affected_stage,
            run_id=redaction.run_id,
            category=redaction.category,
            reason=redaction.reason,
        )
        self.record_gap(gap, persist=persist)
        return receipt_sha

    def record_timed_attempt(self, attempt: TimedAttempt, *, persist: bool = True) -> str:
        """Append an immutable timed attempt record. Existing timed attempts cannot be replaced."""
        for existing in self.timed_attempts:
            if existing.attempt_id == attempt.attempt_id:
                raise TraceValidationError(
                    "timed_attempt_immutable",
                    f"timed attempt {attempt.attempt_id!r} already exists and cannot be replaced",
                )
        receipt_payload = {"schema": "econ-trace.timed-attempt/1", **attempt.to_dict()}
        receipt_sha = self.objects.put_json(receipt_payload)
        stored = TimedAttempt(
            attempt_id=attempt.attempt_id,
            run_id=attempt.run_id,
            stage=attempt.stage,
            status=attempt.status,
            wall_seconds=attempt.wall_seconds,
            cost_usd=attempt.cost_usd,
            usage=dict(attempt.usage),
            result_artifact=attempt.result_artifact,
            started_at=attempt.started_at,
            ended_at=attempt.ended_at,
            evidence_sha256=receipt_sha,
        )
        self.timed_attempts.append(stored)
        if persist and self.runs and self.selected is not None:
            self.persist()
        elif persist:
            self._persist_meta()
        return receipt_sha

    # ---- incremental run appending ----

    def append_run(
        self,
        run: TraceRun,
        *,
        select_artifact: str | None = None,
        timed_attempt: TimedAttempt | None = None,
        auto_persist: bool = True,
    ) -> dict[str, Any]:
        """Append one run in topological order and atomically persist ``manifest.json`` (``0o600``)."""
        if not _is_nonempty_str(run.id):
            raise TraceValidationError("invalid_run_id", "run.id must be a non-empty string")
        if any(existing.id == run.id for existing in self.runs):
            raise TraceValidationError("duplicate_run_id", f"duplicate run id: {run.id!r}")
        if str(run.kind) not in _VALID_RUN_KINDS:
            raise TraceValidationError("invalid_run_kind", f"invalid run kind: {run.kind!r}")

        existing_call_ids = {c.id for existing in self.runs for c in existing.calls}
        seen_in_run: set[str] = set()
        for call in run.calls:
            if not _is_nonempty_str(call.id):
                raise TraceValidationError("invalid_call_id", "call.id must be a non-empty string")
            if call.id in existing_call_ids or call.id in seen_in_run:
                raise TraceValidationError("duplicate_call_id", f"duplicate call id: {call.id!r}")
            seen_in_run.add(call.id)
            if call.failure is not None and str(call.status) == CallStatus.COMPLETED.value:
                raise TraceValidationError(
                    "failure_precedence_violation",
                    f"call {call.id!r} has failure digest {call.failure} and cannot have status='completed'",
                )

        # Enforce root vs non-root parent rules and local topological ancestry
        if run.kind == RunKind.ROOT.value and run.parents:
            raise TraceAncestryError("root_has_parents", f"root run {run.id!r} must not declare parents")
        if run.kind != RunKind.ROOT.value and not run.parents:
            raise TraceAncestryError(
                "non_root_missing_parents", f"run {run.id!r} ({run.kind}) requires at least one parent"
            )

        runs_by_id = {existing.id: existing for existing in self.runs}
        for parent in run.parents:
            if run.kind in _ARTIFACT_REQUIRED_KINDS and not _is_sha256(parent.artifact):
                raise TraceAncestryError(
                    "parent_artifact_required",
                    f"run {run.id!r} ({run.kind}) must pin parent artifact sha256",
                )
            if parent.manifest is None:
                if parent.run == run.id:
                    raise TraceCycleError("self_cycle", f"run {run.id!r} cannot be its own parent")
                parent_run = runs_by_id.get(parent.run)
                if parent_run is None:
                    raise TraceAncestryError(
                        "missing_parent_run",
                        f"run {run.id!r} references unknown or later parent run {parent.run!r}",
                    )
                if parent.artifact is not None and parent.artifact not in parent_run.outputs:
                    raise TraceAncestryError(
                        "parent_artifact_not_in_outputs",
                        f"run {run.id!r} references artifact {parent.artifact} which is not an output of {parent.run!r}",
                    )
            else:
                if not _is_sha256(parent.manifest):
                    raise TraceAncestryError(
                        "invalid_parent_manifest",
                        f"external parent manifest must be 64-hex sha256, got {parent.manifest!r}",
                    )

        evidence_list = list(run.evidence)
        if timed_attempt is not None:
            if timed_attempt.run_id != run.id:
                raise TraceValidationError(
                    "timed_attempt_run_mismatch",
                    f"timed_attempt.run_id {timed_attempt.run_id!r} != run.id {run.id!r}",
                )
            receipt_sha = self.record_timed_attempt(timed_attempt, persist=False)
            if receipt_sha not in evidence_list:
                evidence_list.append(receipt_sha)

        final_run = TraceRun(
            id=run.id,
            runner=run.runner,
            stage=run.stage,
            kind=str(run.kind),
            parents=tuple(run.parents),
            calls=tuple(run.calls),
            evidence=tuple(evidence_list),
            outputs=tuple(run.outputs),
        )
        self.runs.append(final_run)

        if select_artifact is not None:
            if select_artifact not in final_run.outputs:
                raise TraceValidationError(
                    "selected_artifact_not_in_outputs",
                    f"selected artifact {select_artifact} is not in outputs of run {final_run.id!r}",
                )
            self.selected = {"run": final_run.id, "artifact": select_artifact}
        elif self.selected is None and final_run.outputs:
            self.selected = {"run": final_run.id, "artifact": final_run.outputs[-1]}

        if auto_persist and self.selected is not None:
            self.persist()
        elif auto_persist:
            self._persist_meta()
        return final_run.to_manifest_dict()

    def set_selected(self, run_id: str, artifact_sha256: str, *, persist: bool = True) -> None:
        runs_by_id = {run.id: run for run in self.runs}
        target_run = runs_by_id.get(run_id)
        if target_run is None:
            raise TraceValidationError("selected_run_missing", f"unknown selected run: {run_id!r}")
        if artifact_sha256 not in target_run.outputs:
            raise TraceValidationError(
                "selected_artifact_not_in_outputs",
                f"artifact {artifact_sha256} is not in outputs of run {run_id!r}",
            )
        self.selected = {"run": run_id, "artifact": artifact_sha256}
        if persist:
            self.persist()

    def set_coverage(self, coverage: str, *, persist: bool = True) -> None:
        if str(coverage) not in _VALID_COVERAGES:
            raise TraceValidationError("invalid_coverage", f"unsupported coverage: {coverage!r}")
        if str(coverage) == Coverage.COMPLETE.value and (self.gaps or self.gap_records or self.redactions):
            raise TraceCoverageError(
                "complete_with_gaps",
                "cannot mark coverage='complete' when gaps or redactions are present",
            )
        self.coverage = str(coverage)
        if persist and self.runs and self.selected is not None:
            self.persist()

    def set_visibility(self, visibility: str, *, persist: bool = True) -> None:
        if str(visibility) not in _VALID_VISIBILITIES:
            raise TraceValidationError("invalid_visibility", f"unsupported visibility: {visibility!r}")
        self.visibility = str(visibility)
        if persist and self.runs and self.selected is not None:
            self.persist()

    def build_manifest(self) -> dict[str, Any]:
        """Build the strict ``econ-trace/1`` manifest dict conforming to ``manifest.schema.json``."""
        if not self.runs:
            raise TraceValidationError("empty_runs", "manifest requires at least one run")
        if self.selected is None:
            raise TraceValidationError(
                "missing_selected", "manifest requires selected {'run', 'artifact'}"
            )
        return {
            "version": TRACE_VERSION,
            "problem": self.problem,
            "question": self.question,
            "coverage": self.coverage,
            "visibility": self.visibility,
            "gaps": list(self.gaps),
            "runs": [run.to_manifest_dict() for run in self.runs],
            "selected": {"run": self.selected["run"], "artifact": self.selected["artifact"]},
        }

    def _build_meta(self) -> dict[str, Any]:
        calls_meta: dict[str, dict[str, Any]] = {}
        for run in self.runs:
            for call in run.calls:
                entry = call.to_meta_dict()
                if len(entry) > 1:
                    calls_meta[call.id] = entry
        return {
            "schema": TRACE_META_SCHEMA,
            "updated_at": _now_iso(),
            "gap_records": [g.to_dict() for g in self.gap_records],
            "redactions": [r.to_dict() for r in self.redactions],
            "timed_attempts": [t.to_dict() for t in self.timed_attempts],
            "calls": calls_meta,
        }

    def _persist_meta(self) -> None:
        _ensure_private_dir(self.root)
        _atomic_write_private(self.meta_path, _encode_json(self._build_meta()))

    def persist(self) -> str:
        """Atomically persist ``manifest.json`` and ``trace_meta.json`` with ``0o600`` mode."""
        _ensure_private_dir(self.root)
        manifest_bytes = _encode_json(self.build_manifest())
        _atomic_write_private(self.manifest_path, manifest_bytes)
        self._persist_meta()
        return sha256_bytes(manifest_bytes)

    def manifest_digest(self) -> str:
        """Return exact SHA-256 of the persisted ``manifest.json`` bytes on disk."""
        raw = _read_regular_bytes_nofollow(self.manifest_path, label="manifest.json")
        return sha256_bytes(raw)

    def export_bundle(
        self,
        dest_dir: Path,
        *,
        visibility: str = Visibility.PUBLIC.value,
        strip_secrets: bool = False,
        additional_redactions: Sequence[RedactionRecord] = (),
    ) -> dict[str, Any]:
        """Generate a separate reviewed public or redacted bundle copy with its own hashes.

        Never requires hidden reasoning or provider secrets. When ``visibility`` is
        ``"public"`` or ``"redacted"``:
        - If ``strip_secrets=False`` (default), any detected raw secret token causes a
          typed ``TraceSecretLeakError``.
        - If ``strip_secrets=True``, detected secret tokens are stripped, affected objects
          are re-hashed into ``dest_dir/objects/``, ``visibility`` becomes ``"redacted"``,
          ``coverage`` becomes ``"partial"``, and each redaction is logged by category,
          reason, and affected stage.
        """
        if str(visibility) not in (Visibility.PUBLIC.value, Visibility.REDACTED.value):
            raise TraceValidationError(
                "invalid_export_visibility",
                f"export visibility must be 'public' or 'redacted', got {visibility!r}",
            )
        dest = Path(dest_dir)
        if dest.exists() and any(dest.iterdir()):
            raise TraceValidationError("export_dir_not_empty", f"export target is not empty: {dest}")
        _ensure_private_dir(dest)
        dest_objects = TraceObjectStore(dest / "objects")
        dest_objects.ensure_initialized()

        manifest = self.build_manifest()
        old_digests = _collect_manifest_object_digests(manifest)
        digest_stage = _map_digest_to_stage(manifest)
        remap: dict[str, str] = {}
        new_redactions: list[RedactionRecord] = [*self.redactions, *additional_redactions]
        new_gap_records: list[GapRecord] = list(self.gap_records)
        new_gaps: list[str] = list(self.gaps)
        redacted_any = bool(additional_redactions)

        for digest in sorted(old_digests):
            raw = self.objects.get_bytes(digest)
            decoded, was_gzip = _decode_for_secret_scan(raw)
            if decoded is not None:
                hits = detect_secret_tokens(decoded)
                if hits:
                    if not strip_secrets:
                        raise TraceSecretLeakError(
                            "secret_token_detected",
                            f"raw secret token ({', '.join(hits)}) detected in object {digest} during {visibility} export",
                        )
                    cleaned, matched_rules = strip_secret_tokens(decoded)
                    cleaned_bytes = cleaned.encode("utf-8")
                    if was_gzip:
                        cleaned_bytes = gzip.compress(cleaned_bytes, mtime=0)
                    new_digest = dest_objects.put_bytes(cleaned_bytes)
                    remap[digest] = new_digest
                    redacted_any = True
                    stage = digest_stage.get(digest, "unknown")
                    rec = RedactionRecord(
                        category="credentials",
                        reason=f"stripped secret tokens ({', '.join(matched_rules)}) for export",
                        affected_stage=stage,
                        original_sha256=digest,
                        redacted_sha256=new_digest,
                    )
                    new_redactions.append(rec)
                    gap = GapRecord(
                        kind=GapKind.REDACTED.value,
                        description=f"Redacted credential token(s) in object {new_digest[:12]}",
                        affected_stage=stage,
                        category=rec.category,
                        reason=rec.reason,
                    )
                    new_gap_records.append(gap)
                    gap_line = gap.to_manifest_gap()
                    if gap_line not in new_gaps:
                        new_gaps.append(gap_line)
                    continue
            new_digest = dest_objects.put_bytes(raw)
            remap[digest] = new_digest

        for extra_red in additional_redactions:
            gap = GapRecord(
                kind=GapKind.REDACTED.value,
                description=f"Redacted {extra_red.field_name or 'content'}",
                affected_stage=extra_red.affected_stage,
                run_id=extra_red.run_id,
                category=extra_red.category,
                reason=extra_red.reason,
            )
            new_gap_records.append(gap)
            gap_line = gap.to_manifest_gap()
            if gap_line not in new_gaps:
                new_gaps.append(gap_line)

        exported_manifest = _remap_manifest_digests(manifest, remap)
        exported_visibility = Visibility.REDACTED.value if redacted_any else str(visibility)
        exported_manifest["visibility"] = exported_visibility
        exported_manifest["gaps"] = new_gaps
        if new_gaps and exported_manifest["coverage"] == Coverage.COMPLETE.value:
            exported_manifest["coverage"] = Coverage.PARTIAL.value

        # Persist redaction audit receipts into exported objects & evidence if any
        if redacted_any and exported_manifest["runs"]:
            audit_sha = dest_objects.put_json(
                {
                    "schema": "econ-trace.redaction-log/1",
                    "redactions": [r.to_dict() for r in new_redactions],
                }
            )
            last_ev = exported_manifest["runs"][-1]["evidence"]
            if audit_sha not in last_ev:
                last_ev.append(audit_sha)

        manifest_bytes = _encode_json(exported_manifest)
        _atomic_write_private(dest / "manifest.json", manifest_bytes)

        meta = self._build_meta()
        meta["gap_records"] = [g.to_dict() for g in new_gap_records]
        meta["redactions"] = [r.to_dict() for r in new_redactions]
        remapped_attempts: list[dict[str, Any]] = []
        for attempt in self.timed_attempts:
            d = attempt.to_dict()
            if d.get("result_artifact") in remap:
                d["result_artifact"] = remap[d["result_artifact"]]
            if d.get("evidence_sha256") in remap:
                d["evidence_sha256"] = remap[d["evidence_sha256"]]
            remapped_attempts.append(d)
        meta["timed_attempts"] = remapped_attempts
        _atomic_write_private(dest / "trace_meta.json", _encode_json(meta))

        return {
            "dest": str(dest),
            "visibility": exported_visibility,
            "coverage": exported_manifest["coverage"],
            "manifest_sha256": sha256_bytes(manifest_bytes),
            "redaction_count": len(new_redactions),
            "remapped_objects": sum(1 for k, v in remap.items() if k != v),
        }


def _collect_manifest_object_digests(manifest: Mapping[str, Any]) -> set[str]:
    digests: set[str] = set()
    q = manifest.get("question")
    if _is_sha256(q):
        digests.add(q)
    selected = manifest.get("selected")
    if isinstance(selected, Mapping) and _is_sha256(selected.get("artifact")):
        digests.add(selected["artifact"])
    for run in manifest.get("runs", ()):
        if not isinstance(run, Mapping):
            continue
        for parent in run.get("parents", ()):
            # External artifacts may live either locally or in external bundles;
            # local store exports always include all referenced local artifacts.
            if (
                isinstance(parent, Mapping)
                and _is_sha256(parent.get("artifact"))
                and parent.get("manifest") is None
            ):
                digests.add(parent["artifact"])
        for call in run.get("calls", ()):
            if not isinstance(call, Mapping):
                continue
            for field_name in ("request", "config", "events", "answer", "failure"):
                val = call.get(field_name)
                if _is_sha256(val):
                    digests.add(val)
            for part in call.get("parts", ()):
                if not isinstance(part, Mapping):
                    continue
                if _is_sha256(part.get("text")):
                    digests.add(part["text"])
                for att in part.get("attachments", ()):
                    if _is_sha256(att):
                        digests.add(att)
        for ev in run.get("evidence", ()):
            if _is_sha256(ev):
                digests.add(ev)
        for out in run.get("outputs", ()):
            if _is_sha256(out):
                digests.add(out)
    return digests


def _map_digest_to_stage(manifest: Mapping[str, Any]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    q = manifest.get("question")
    if _is_sha256(q):
        mapping[q] = "question"
    for run in manifest.get("runs", ()):
        if not isinstance(run, Mapping):
            continue
        stage = str(run.get("stage", "unknown"))
        for ev in run.get("evidence", ()):
            if _is_sha256(ev):
                mapping.setdefault(ev, stage)
        for out in run.get("outputs", ()):
            if _is_sha256(out):
                mapping.setdefault(out, stage)
        for call in run.get("calls", ()):
            if not isinstance(call, Mapping):
                continue
            for field_name in ("request", "config", "events", "answer", "failure"):
                val = call.get(field_name)
                if _is_sha256(val):
                    mapping.setdefault(val, stage)
            for part in call.get("parts", ()):
                if not isinstance(part, Mapping):
                    continue
                if _is_sha256(part.get("text")):
                    mapping.setdefault(part["text"], stage)
                for att in part.get("attachments", ()):
                    if _is_sha256(att):
                        mapping.setdefault(att, stage)
    return mapping


def _remap_manifest_digests(manifest: Mapping[str, Any], remap: Mapping[str, str]) -> dict[str, Any]:
    def r(value: str | None) -> str | None:
        if value is None:
            return None
        return remap.get(value, value)

    runs_out: list[dict[str, Any]] = []
    for run in manifest["runs"]:
        parents_out = [
            {
                "manifest": p["manifest"],
                "run": p["run"],
                "artifact": r(p["artifact"]) if p["manifest"] is None else p["artifact"],
            }
            for p in run["parents"]
        ]
        calls_out = []
        for call in run["calls"]:
            parts_out = [
                {
                    "role": part["role"],
                    "origin": part["origin"],
                    "text": r(part["text"]),
                    "attachments": [r(a) for a in part["attachments"]],
                }
                for part in call["parts"]
            ]
            calls_out.append(
                {
                    "id": call["id"],
                    "model": call["model"],
                    "parts": parts_out,
                    "request": r(call["request"]),
                    "config": r(call["config"]),
                    "events": r(call["events"]),
                    "answer": r(call["answer"]),
                    "failure": r(call["failure"]),
                    "status": call["status"],
                }
            )
        runs_out.append(
            {
                "id": run["id"],
                "runner": run["runner"],
                "stage": run["stage"],
                "kind": run["kind"],
                "parents": parents_out,
                "calls": calls_out,
                "evidence": [r(ev) for ev in run["evidence"]],
                "outputs": [r(out) for out in run["outputs"]],
            }
        )
    return {
        "version": manifest["version"],
        "problem": manifest["problem"],
        "question": r(manifest["question"]),
        "coverage": manifest["coverage"],
        "visibility": manifest["visibility"],
        "gaps": list(manifest["gaps"]),
        "runs": runs_out,
        "selected": {
            "run": manifest["selected"]["run"],
            "artifact": r(manifest["selected"]["artifact"]),
        },
    }


# ---------------------------------------------------------------- strict validator


def _validate_exact_keys(
    obj: object, expected: frozenset[str], *, context: str
) -> Mapping[str, Any]:
    if type(obj) is not dict:
        raise TraceValidationError("schema_type_error", f"{context} must be an object")
    actual = set(obj.keys())
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    if missing or extra:
        raise TraceValidationError(
            "schema_keys_mismatch",
            f"{context} keys invalid (missing={missing}, extra={extra})",
        )
    return obj


def _validate_events_readable(raw: bytes, *, call_id: str, digest: str) -> None:
    payload = raw
    if raw.startswith(_GZIP_MAGIC):
        try:
            payload = gzip.decompress(raw)
        except OSError as exc:
            raise TraceValidationError(
                "unreadable_events",
                f"call {call_id!r} gzip events object {digest} is corrupted: {exc}",
            ) from exc
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TraceValidationError(
            "unreadable_events",
            f"call {call_id!r} events object {digest} is not valid UTF-8: {exc}",
        ) from exc
    stripped = text.strip()
    if not stripped:
        return
    # Accept either a single JSON document (object/array) or JSONL lines.
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, (dict, list)):
            return
    except json.JSONDecodeError:
        pass
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            json.loads(line)
        except json.JSONDecodeError as exc:
            raise TraceValidationError(
                "unreadable_events",
                f"call {call_id!r} events object {digest} invalid JSONL at line {lineno}: {exc}",
            ) from exc


def _detect_local_cycles(runs: Sequence[Mapping[str, Any]]) -> None:
    """Detect any cycle (including self-loops) among local parent edges via 3-color DFS."""
    adj: dict[str, list[str]] = {str(r["id"]): [] for r in runs}
    for run in runs:
        run_id = str(run["id"])
        for parent in run["parents"]:
            if parent["manifest"] is None:
                parent_id = str(parent["run"])
                if parent_id == run_id:
                    raise TraceCycleError("self_cycle", f"run {run_id!r} references itself as parent")
                if parent_id in adj:
                    adj[run_id].append(parent_id)

    # 0 = unvisited, 1 = visiting, 2 = visited
    state: dict[str, int] = {rid: 0 for rid in adj}
    stack: list[str] = []

    def dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in adj[node]:
            if state[nxt] == 1:
                cycle_start = stack.index(nxt)
                cycle_path = " -> ".join([*stack[cycle_start:], nxt])
                raise TraceCycleError("parent_cycle", f"cycle in run parentage: {cycle_path}")
            if state[nxt] == 0:
                dfs(nxt)
        stack.pop()
        state[node] = 2

    for rid in adj:
        if state[rid] == 0:
            dfs(rid)


def _load_external_manifest_bytes(
    source: Path | bytes | Mapping[str, Any],
) -> tuple[bytes, dict[str, Any]]:
    if isinstance(source, Path):
        target = source / "manifest.json" if source.is_dir() else source
        raw = _read_regular_bytes_nofollow(target, label=f"external manifest {target}")
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise TraceAncestryError("invalid_external_manifest", f"external manifest {target} is not an object")
        return raw, parsed
    if isinstance(source, (bytes, bytearray)):
        raw = bytes(source)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise TraceAncestryError("invalid_external_manifest", "external manifest bytes must decode to object")
        return raw, parsed
    if isinstance(source, Mapping):
        raw = _encode_json(dict(source))
        return raw, dict(source)
    raise TraceAncestryError("invalid_external_manifest", f"unsupported external manifest source: {type(source)!r}")


def _normalize_controller_journal(
    journal: Path | Sequence[Any] | Mapping[str, Any],
) -> list[dict[str, Any]]:
    raw_entries: list[Any]
    if isinstance(journal, Path):
        data = _read_regular_bytes_nofollow(journal, label="controller journal").decode("utf-8")
        stripped = data.strip()
        if not stripped:
            raw_entries = []
        else:
            try:
                loaded = json.loads(stripped)
            except json.JSONDecodeError:
                loaded = [json.loads(line) for line in data.splitlines() if line.strip()]
            if isinstance(loaded, Mapping):
                raw_entries = list(loaded.get("calls", loaded.get("entries", [])))
            elif isinstance(loaded, list):
                raw_entries = loaded
            else:
                raise TraceJournalMismatchError("invalid_journal", "controller journal must be list or mapping")
    elif isinstance(journal, Mapping):
        if "calls" in journal and isinstance(journal["calls"], Sequence):
            raw_entries = list(journal["calls"])
        elif "entries" in journal and isinstance(journal["entries"], Sequence):
            raw_entries = list(journal["entries"])
        else:
            raise TraceJournalMismatchError("invalid_journal", "controller journal mapping requires 'calls' or 'entries'")
    elif isinstance(journal, Sequence) and not isinstance(journal, (str, bytes)):
        raw_entries = list(journal)
    else:
        raise TraceJournalMismatchError("invalid_journal", f"unsupported controller_journal type: {type(journal)!r}")

    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_entries):
        if isinstance(item, str):
            normalized.append(
                {
                    "call_id": item,
                    "run_id": None,
                    "model": None,
                    "dispatch_seq": idx,
                    "_pos": idx,
                }
            )
        elif isinstance(item, Mapping):
            cid = item.get("call_id", item.get("id"))
            if not _is_nonempty_str(cid):
                raise TraceJournalMismatchError(
                    "invalid_journal_entry", f"journal entry {idx} missing call_id/id"
                )
            normalized.append(
                {
                    "call_id": str(cid),
                    "run_id": str(item["run_id"])
                    if _is_nonempty_str(item.get("run_id"))
                    else (str(item["run"]) if _is_nonempty_str(item.get("run")) else None),
                    "model": str(item["model"]) if _is_nonempty_str(item.get("model")) else None,
                    "dispatch_seq": item.get("dispatch_seq"),
                    "_pos": idx,
                }
            )
        else:
            raise TraceJournalMismatchError("invalid_journal_entry", f"journal entry {idx} must be str or mapping")

    if normalized and all(
        type(e.get("dispatch_seq")) is int for e in normalized
    ):
        normalized.sort(key=lambda e: (e["dispatch_seq"], e.get("_pos", 0)))
    return normalized


def validate_trace_bundle(
    bundle_dir: Path,
    *,
    controller_journal: Path | Sequence[Any] | Mapping[str, Any] | None = None,
    external_manifests: Mapping[str, Path | bytes | Mapping[str, Any]] | None = None,
) -> ValidationReport:
    """Strictly validate an ``econ-trace/1`` bundle directory against all schema and lineage invariants."""
    root = Path(bundle_dir)
    _reject_symlink(root, label="bundle directory")
    if not root.is_dir():
        raise TraceValidationError("missing_bundle", f"bundle directory does not exist: {root}")

    manifest_raw = _read_regular_bytes_nofollow(root / "manifest.json", label="manifest.json")
    manifest_sha = sha256_bytes(manifest_raw)
    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TraceValidationError("invalid_manifest_json", f"manifest.json is not valid JSON: {exc}") from exc

    m = _validate_exact_keys(manifest, _MANIFEST_KEYS, context="manifest")
    if m["version"] != TRACE_VERSION:
        raise TraceValidationError(
            "unsupported_version", f"expected version {TRACE_VERSION!r}, got {m['version']!r}"
        )
    if not _is_nonempty_str(m["problem"]):
        raise TraceValidationError("invalid_problem", "manifest.problem must be a non-empty string")
    if not _is_sha256(m["question"]):
        raise TraceValidationError("invalid_question", "manifest.question must be 64-hex sha256")
    coverage = m["coverage"]
    if coverage not in _VALID_COVERAGES:
        raise TraceValidationError("invalid_coverage", f"invalid coverage: {coverage!r}")
    visibility = m["visibility"]
    if visibility not in _VALID_VISIBILITIES:
        raise TraceValidationError("invalid_visibility", f"invalid visibility: {visibility!r}")

    gaps = m["gaps"]
    if type(gaps) is not list or not all(_is_nonempty_str(g) for g in gaps):
        raise TraceValidationError("invalid_gaps", "manifest.gaps must be a list of non-empty strings")

    runs = m["runs"]
    if type(runs) is not list or len(runs) < 1:
        raise TraceValidationError("invalid_runs", "manifest.runs must be a non-empty array")

    selected = _validate_exact_keys(m["selected"], _SELECTED_KEYS, context="manifest.selected")
    if not _is_nonempty_str(selected["run"]):
        raise TraceValidationError("invalid_selected", "manifest.selected.run must be non-empty string")
    if not _is_sha256(selected["artifact"]):
        raise TraceValidationError("invalid_selected", "manifest.selected.artifact must be 64-hex sha256")

    # Coverage vs gaps checks
    if coverage == Coverage.PARTIAL.value and len(gaps) < 1:
        raise TraceCoverageError("partial_missing_gaps", "coverage='partial' requires at least one gap")
    if coverage == Coverage.COMPLETE.value and len(gaps) > 0:
        raise TraceCoverageError("complete_with_gaps", "coverage='complete' must have zero gaps")

    # Optional companion metadata consistency check
    meta_file = root / "trace_meta.json"
    if meta_file.exists():
        meta_raw = _read_regular_bytes_nofollow(meta_file, label="trace_meta.json")
        try:
            meta = json.loads(meta_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TraceValidationError("invalid_meta_json", f"trace_meta.json invalid JSON: {exc}") from exc
        if (
            isinstance(meta, dict)
            and coverage == Coverage.COMPLETE.value
            and (meta.get("gap_records") or meta.get("redactions"))
        ):
            raise TraceCoverageError(
                "complete_with_meta_gaps",
                "coverage='complete' conflicts with recorded gap_records or redactions in trace_meta.json",
            )

    # Validate each run & call structure, unique IDs, failure precedence, and coverage constraints
    seen_run_ids: set[str] = set()
    seen_call_ids: set[str] = set()
    runs_by_id: dict[str, Mapping[str, Any]] = {}
    run_index: dict[str, int] = {}
    ordered_calls: list[tuple[str, Mapping[str, Any]]] = []
    any_run_has_calls = False

    for r_idx, raw_run in enumerate(runs):
        run = _validate_exact_keys(raw_run, _RUN_KEYS, context=f"runs[{r_idx}]")
        run_id = run["id"]
        if not _is_nonempty_str(run_id):
            raise TraceValidationError("invalid_run_id", f"runs[{r_idx}].id must be non-empty string")
        if run_id in seen_run_ids:
            raise TraceValidationError("duplicate_run_id", f"duplicate run id: {run_id!r}")
        seen_run_ids.add(run_id)
        runs_by_id[run_id] = run
        run_index[run_id] = r_idx

        if not _is_nonempty_str(run["runner"]):
            raise TraceValidationError("invalid_runner", f"run {run_id!r} runner must be non-empty")
        if not _is_nonempty_str(run["stage"]):
            raise TraceValidationError("invalid_stage", f"run {run_id!r} stage must be non-empty")
        kind = run["kind"]
        if kind not in _VALID_RUN_KINDS:
            raise TraceValidationError("invalid_run_kind", f"run {run_id!r} invalid kind {kind!r}")

        parents = run["parents"]
        if type(parents) is not list:
            raise TraceValidationError("invalid_parents", f"run {run_id!r} parents must be array")
        if kind == RunKind.ROOT.value and len(parents) > 0:
            raise TraceAncestryError("root_has_parents", f"root run {run_id!r} must have 0 parents")
        if kind != RunKind.ROOT.value and len(parents) < 1:
            raise TraceAncestryError(
                "non_root_missing_parents", f"run {run_id!r} ({kind}) must have at least 1 parent"
            )
        for p_idx, raw_parent in enumerate(parents):
            parent = _validate_exact_keys(
                raw_parent, _PARENT_KEYS, context=f"run[{run_id}].parents[{p_idx}]"
            )
            if parent["manifest"] is not None and not _is_sha256(parent["manifest"]):
                raise TraceAncestryError(
                    "invalid_parent_manifest",
                    f"run {run_id!r} parent[{p_idx}].manifest must be 64-hex or null",
                )
            if not _is_nonempty_str(parent["run"]):
                raise TraceAncestryError(
                    "invalid_parent_run",
                    f"run {run_id!r} parent[{p_idx}].run must be non-empty string",
                )
            if parent["artifact"] is not None and not _is_sha256(parent["artifact"]):
                raise TraceAncestryError(
                    "invalid_parent_artifact",
                    f"run {run_id!r} parent[{p_idx}].artifact must be 64-hex or null",
                )
            if kind in _ARTIFACT_REQUIRED_KINDS and parent["artifact"] is None:
                raise TraceAncestryError(
                    "parent_artifact_required",
                    f"run {run_id!r} ({kind}) parent[{p_idx}].artifact must be 64-hex",
                )

        evidence = run["evidence"]
        if type(evidence) is not list or not all(_is_sha256(e) for e in evidence):
            raise TraceValidationError("invalid_evidence", f"run {run_id!r} evidence must be 64-hex list")
        if coverage == Coverage.COMPLETE.value and len(evidence) < 1:
            raise TraceCoverageError(
                "complete_missing_evidence",
                f"coverage='complete' requires non-empty evidence on run {run_id!r}",
            )

        outputs = run["outputs"]
        if type(outputs) is not list or not all(_is_sha256(o) for o in outputs):
            raise TraceValidationError("invalid_outputs", f"run {run_id!r} outputs must be 64-hex list")

        calls = run["calls"]
        if type(calls) is not list:
            raise TraceValidationError("invalid_calls", f"run {run_id!r} calls must be array")
        if coverage == Coverage.HUMAN_ONLY.value and len(calls) > 0:
            raise TraceCoverageError(
                "human_only_has_calls",
                f"coverage='human-only' forbids calls (found {len(calls)} in run {run_id!r})",
            )
        if len(calls) > 0:
            any_run_has_calls = True

        for c_idx, raw_call in enumerate(calls):
            call = _validate_exact_keys(
                raw_call, _CALL_KEYS, context=f"run[{run_id}].calls[{c_idx}]"
            )
            call_id = call["id"]
            if not _is_nonempty_str(call_id):
                raise TraceValidationError("invalid_call_id", f"run {run_id!r} call[{c_idx}].id empty")
            if call_id in seen_call_ids:
                raise TraceValidationError("duplicate_call_id", f"duplicate call id: {call_id!r}")
            seen_call_ids.add(call_id)
            ordered_calls.append((run_id, call))

            if not _is_nonempty_str(call["model"]):
                raise TraceValidationError("invalid_model", f"call {call_id!r} model must be non-empty")
            status = call["status"]
            if status not in _VALID_CALL_STATUSES:
                raise TraceValidationError("invalid_status", f"call {call_id!r} invalid status {status!r}")

            parts = call["parts"]
            if type(parts) is not list:
                raise TraceValidationError("invalid_parts", f"call {call_id!r} parts must be array")
            for part_idx, raw_part in enumerate(parts):
                part = _validate_exact_keys(
                    raw_part, _PART_KEYS, context=f"call[{call_id}].parts[{part_idx}]"
                )
                if part["role"] not in _VALID_PART_ROLES:
                    raise TraceValidationError(
                        "invalid_part_role", f"call {call_id!r} invalid role {part['role']!r}"
                    )
                if part["origin"] not in _VALID_PART_ORIGINS:
                    raise TraceValidationError(
                        "invalid_part_origin", f"call {call_id!r} invalid origin {part['origin']!r}"
                    )
                if part["text"] is not None and not _is_sha256(part["text"]):
                    raise TraceValidationError(
                        "invalid_part_text", f"call {call_id!r} part text must be 64-hex or null"
                    )
                attachments = part["attachments"]
                if type(attachments) is not list or not all(_is_sha256(a) for a in attachments):
                    raise TraceValidationError(
                        "invalid_part_attachments",
                        f"call {call_id!r} part attachments must be 64-hex list",
                    )
                if part["text"] is None and len(attachments) == 0:
                    raise TraceValidationError(
                        "empty_part",
                        f"call {call_id!r} part[{part_idx}] must provide text or at least one attachment",
                    )

            for field_name in ("request", "config", "events", "answer", "failure"):
                val = call[field_name]
                if val is not None and not _is_sha256(val):
                    raise TraceValidationError(
                        f"invalid_call_{field_name}",
                        f"call {call_id!r}.{field_name} must be 64-hex or null",
                    )

            # Failure precedence: failure ALWAYS overrides leftover answer
            if call["failure"] is not None and status == CallStatus.COMPLETED.value:
                raise TraceValidationError(
                    "failure_precedence_violation",
                    f"call {call_id!r} has failure digest {call['failure']} so status cannot be 'completed'",
                )

            if coverage == Coverage.COMPLETE.value:
                if len(parts) < 1:
                    raise TraceCoverageError(
                        "complete_missing_parts",
                        f"coverage='complete' requires non-empty parts on call {call_id!r}",
                    )
                for req_field in ("request", "config", "events"):
                    if call[req_field] is None:
                        raise TraceCoverageError(
                            f"complete_missing_{req_field}",
                            f"coverage='complete' requires call {call_id!r}.{req_field}",
                        )
                if status == CallStatus.COMPLETED.value:
                    if call["answer"] is None or call["failure"] is not None:
                        raise TraceCoverageError(
                            "complete_completed_outcome_invalid",
                            f"completed call {call_id!r} must have answer and null failure",
                        )
                else:
                    if call["failure"] is None:
                        raise TraceCoverageError(
                            "complete_failed_missing_failure",
                            f"non-completed call {call_id!r} ({status}) must have failure object",
                        )

    if coverage != Coverage.HUMAN_ONLY.value and not any_run_has_calls:
        raise TraceCoverageError(
            "non_human_only_without_calls",
            f"coverage={coverage!r} requires at least one run with at least one call",
        )

    # DAG cycle detection first, then topological & ancestry verification
    _detect_local_cycles(runs)

    objects = TraceObjectStore(root / "objects")
    ext_map = external_manifests or {}

    for r_idx, run in enumerate(runs):
        run_id = run["id"]
        for parent in run["parents"]:
            if parent["manifest"] is None:
                parent_id = parent["run"]
                parent_run = runs_by_id.get(parent_id)
                if parent_run is None:
                    raise TraceAncestryError(
                        "missing_parent_run",
                        f"run {run_id!r} references missing parent run {parent_id!r}",
                    )
                if run_index[parent_id] >= r_idx:
                    raise TraceAncestryError(
                        "non_topological_order",
                        f"run {run_id!r} appears before or at its parent {parent_id!r}",
                    )
                if parent["artifact"] is not None and parent["artifact"] not in parent_run["outputs"]:
                    raise TraceAncestryError(
                        "changed_parent_artifact",
                        f"run {run_id!r} inherits artifact {parent['artifact']} which is not in outputs of {parent_id!r}",
                    )
            else:
                expected_manifest_sha = parent["manifest"]
                ext_source = ext_map.get(expected_manifest_sha) or ext_map.get(parent["run"])
                if ext_source is None and objects.has(expected_manifest_sha):
                    ext_source = objects.get_bytes(expected_manifest_sha)
                if ext_source is not None:
                    ext_raw, ext_manifest = _load_external_manifest_bytes(ext_source)
                    actual_ext_sha = sha256_bytes(ext_raw)
                    if actual_ext_sha != expected_manifest_sha:
                        raise TraceAncestryError(
                            "changed_parent_manifest",
                            f"external parent manifest digest mismatch for run {parent['run']!r}: "
                            f"expected {expected_manifest_sha}, actual {actual_ext_sha}",
                        )
                    ext_runs = {
                        str(er["id"]): er
                        for er in ext_manifest.get("runs", ())
                        if isinstance(er, Mapping) and _is_nonempty_str(er.get("id"))
                    }
                    ext_run = ext_runs.get(parent["run"])
                    if ext_run is None:
                        raise TraceAncestryError(
                            "missing_external_parent_run",
                            f"external manifest {expected_manifest_sha} has no run {parent['run']!r}",
                        )
                    if parent["artifact"] is not None and parent["artifact"] not in ext_run.get(
                        "outputs", ()
                    ):
                        raise TraceAncestryError(
                            "changed_parent_artifact",
                            f"artifact {parent['artifact']} is not an output of external run {parent['run']!r}",
                        )

    # Selected run & output verification
    sel_run = runs_by_id.get(selected["run"])
    if sel_run is None:
        raise TraceValidationError(
            "selected_run_missing", f"selected.run {selected['run']!r} not found in runs"
        )
    if selected["artifact"] not in sel_run["outputs"]:
        raise TraceValidationError(
            "selected_artifact_not_in_outputs",
            f"selected.artifact {selected['artifact']} is not in outputs of run {selected['run']!r}",
        )

    # Verify every referenced object exists & matches exact SHA-256; check event readability & public secrets
    referenced_digests = _collect_manifest_object_digests(m)
    # Include external parent artifacts if present in local objects (or require them if no external bundle)
    for run in runs:
        for parent in run["parents"]:
            if parent["manifest"] is not None and parent["artifact"] is not None:
                if objects.has(parent["artifact"]):
                    referenced_digests.add(parent["artifact"])
                else:
                    # Verify against external bundle objects if provided as directory
                    ext_src = ext_map.get(parent["manifest"]) or ext_map.get(parent["run"])
                    if isinstance(ext_src, Path) and ext_src.is_dir():
                        TraceObjectStore(ext_src / "objects").verify(parent["artifact"])
                    else:
                        referenced_digests.add(parent["artifact"])

    verified: dict[str, bytes] = {}
    for digest in sorted(referenced_digests):
        raw = objects.get_bytes(digest)
        verified[digest] = raw
        if visibility in (Visibility.PUBLIC.value, Visibility.REDACTED.value):
            decoded, _ = _decode_for_secret_scan(raw)
            if decoded is not None:
                hits = detect_secret_tokens(decoded)
                if hits:
                    raise TraceSecretLeakError(
                        "secret_token_detected",
                        f"raw secret token ({', '.join(hits)}) found in {visibility} bundle object {digest}",
                    )

    for _, call in ordered_calls:
        ev_digest = call["events"]
        if ev_digest is not None:
            _validate_events_readable(verified[ev_digest], call_id=call["id"], digest=ev_digest)

    # Optional controller journal cross-check (count and exact order)
    journal_checked = False
    if controller_journal is not None:
        journal_checked = True
        expected_entries = _normalize_controller_journal(controller_journal)
        if len(expected_entries) != len(ordered_calls):
            raise TraceJournalMismatchError(
                "call_count_mismatch",
                f"controller journal recorded {len(expected_entries)} calls, manifest has {len(ordered_calls)}",
            )
        for idx, (expected, (actual_run_id, actual_call)) in enumerate(
            zip(expected_entries, ordered_calls, strict=True)
        ):
            if expected["call_id"] != actual_call["id"]:
                raise TraceJournalMismatchError(
                    "call_order_mismatch",
                    f"at position {idx}: controller journal expected call {expected['call_id']!r}, "
                    f"manifest has {actual_call['id']!r}",
                )
            if expected["run_id"] is not None and expected["run_id"] != actual_run_id:
                raise TraceJournalMismatchError(
                    "call_run_mismatch",
                    f"at position {idx}: call {actual_call['id']!r} expected in run {expected['run_id']!r}, "
                    f"manifest has {actual_run_id!r}",
                )
            if expected["model"] is not None and expected["model"] != actual_call["model"]:
                raise TraceJournalMismatchError(
                    "call_model_mismatch",
                    f"at position {idx}: call {actual_call['id']!r} expected model {expected['model']!r}, "
                    f"manifest has {actual_call['model']!r}",
                )

    return ValidationReport(
        ok=True,
        version=TRACE_VERSION,
        problem=m["problem"],
        coverage=coverage,
        visibility=visibility,
        manifest_sha256=manifest_sha,
        run_count=len(runs),
        call_count=len(ordered_calls),
        object_count=len(verified),
        gap_count=len(gaps),
        verified_digests=tuple(sorted(verified)),
        journal_checked=journal_checked,
    )


# ---------------------------------------------------------------- ATIF v2 interchange


def validate_atif_trajectory(payload: Mapping[str, Any]) -> tuple[int, int]:
    """Validate an ATIF v1.x / v2.x trajectory document and return ``(major, minor)`` version."""
    if not isinstance(payload, Mapping):
        raise AtifFormatError("atif_not_object", "ATIF trajectory must be a JSON object")
    schema_version = payload.get("schema_version")
    if not _is_nonempty_str(schema_version):
        raise AtifFormatError("atif_missing_version", "ATIF trajectory missing schema_version")
    match = _ATIF_SUPPORTED_RE.fullmatch(schema_version)
    if match is None:
        raise AtifFormatError(
            "atif_unsupported_version",
            f"unsupported ATIF schema_version {schema_version!r} (expected ATIF-v1.x or ATIF-v2.x)",
        )
    major = int(match.group("major"))
    minor = int(match.group("minor"))

    steps = payload.get("steps")
    if not isinstance(steps, list):
        raise AtifFormatError("atif_missing_steps", "ATIF trajectory requires a 'steps' array")
    seen_step_ids: set[Any] = set()
    for idx, step in enumerate(steps):
        if not isinstance(step, Mapping):
            raise AtifFormatError("atif_invalid_step", f"ATIF steps[{idx}] must be an object")
        step_id = step.get("step_id")
        if step_id is not None:
            if step_id in seen_step_ids:
                raise AtifFormatError("atif_duplicate_step_id", f"duplicate ATIF step_id: {step_id!r}")
            seen_step_ids.add(step_id)
        source = step.get("source")
        if source is not None and not _is_nonempty_str(source):
            raise AtifFormatError("atif_invalid_source", f"ATIF steps[{idx}].source must be non-empty str")
        if "tool_calls" in step and step["tool_calls"] is not None and not isinstance(step["tool_calls"], list):
            raise AtifFormatError("atif_invalid_tool_calls", f"ATIF steps[{idx}].tool_calls must be list")
        if "usage" in step and step["usage"] is not None and not isinstance(step["usage"], Mapping):
            raise AtifFormatError("atif_invalid_usage", f"ATIF steps[{idx}].usage must be object")

    for dict_field in ("agent", "runtime", "budget", "usage"):
        if dict_field in payload and payload[dict_field] is not None and not isinstance(
            payload[dict_field], Mapping
        ):
            raise AtifFormatError(f"atif_invalid_{dict_field}", f"ATIF '{dict_field}' must be an object")
    if "branches" in payload and payload["branches"] is not None and not isinstance(
        payload["branches"], list
    ):
        raise AtifFormatError("atif_invalid_branches", "ATIF 'branches' must be an array")
    return major, minor


def _normalize_atif_role_origin(step: Mapping[str, Any]) -> tuple[str, str]:
    extra = step.get("extra") if isinstance(step.get("extra"), Mapping) else {}
    raw_role = str(step.get("role") or step.get("source") or extra.get("role") or "user").lower()
    role_map = {
        "system": PartRole.SYSTEM.value,
        "developer": PartRole.DEVELOPER.value,
        "user": PartRole.USER.value,
        "human": PartRole.USER.value,
        "agent": PartRole.ASSISTANT.value,
        "assistant": PartRole.ASSISTANT.value,
        "model": PartRole.ASSISTANT.value,
        "tool": PartRole.TOOL.value,
    }
    role = role_map.get(raw_role, PartRole.USER.value)

    raw_origin = step.get("origin") or extra.get("origin")
    if isinstance(raw_origin, str) and raw_origin.lower() in _VALID_PART_ORIGINS:
        origin = raw_origin.lower()
    elif role == PartRole.ASSISTANT.value:
        origin = PartOrigin.MODEL.value
    elif role == PartRole.TOOL.value:
        origin = PartOrigin.TOOL.value
    elif role in (PartRole.SYSTEM.value, PartRole.DEVELOPER.value):
        origin = PartOrigin.RUNNER.value
    else:
        origin = PartOrigin.HUMAN.value
    return role, origin


def _normalize_call_status(
    raw_status: object, *, has_failure: bool
) -> str:
    if isinstance(raw_status, str):
        lower = raw_status.strip().lower()
        if lower in ("interrupted", "cancelled", "canceled", "timeout", "timed_out"):
            return CallStatus.INTERRUPTED.value
        if lower in ("failed", "error", "errored", "exception"):
            return CallStatus.FAILED.value
        if lower in ("completed", "ok", "success", "succeeded"):
            return CallStatus.FAILED.value if has_failure else CallStatus.COMPLETED.value
    return CallStatus.FAILED.value if has_failure else CallStatus.COMPLETED.value


def _extract_step_text(message: object) -> str:
    if isinstance(message, str):
        return message
    if isinstance(message, list):
        chunks: list[str] = []
        for item in message:
            if isinstance(item, str):
                chunks.append(item)
            elif isinstance(item, Mapping):
                text = item.get("text") or item.get("content")
                if isinstance(text, str):
                    chunks.append(text)
        return "\n".join(chunks)
    if isinstance(message, Mapping):
        text = message.get("text") or message.get("content")
        if isinstance(text, str):
            return text
        return json.dumps(dict(message), sort_keys=True, ensure_ascii=False)
    if message is None:
        return ""
    return str(message)


def _extract_tool_outputs(step: Mapping[str, Any]) -> list[dict[str, Any]]:
    outputs: list[dict[str, Any]] = []
    if isinstance(step.get("tool_outputs"), list):
        for item in step["tool_outputs"]:
            if isinstance(item, Mapping):
                outputs.append(dict(item))
    obs = step.get("observation")
    if isinstance(obs, Mapping) and isinstance(obs.get("results"), list):
        for res in obs["results"]:
            if isinstance(res, Mapping):
                outputs.append(dict(res))
    return outputs


def _build_call_from_atif_group(
    group: Sequence[Mapping[str, Any]],
    *,
    call_index: int,
    run_id: str,
    store: EconTraceStore,
    default_model: str,
    run_runtime: Mapping[str, Any],
    run_budget: Mapping[str, Any],
    default_branch: str,
) -> TraceCall:
    # Identify primary agent/response step (last agent step, else last step in group)
    agent_step: Mapping[str, Any] = group[-1]
    for step in reversed(group):
        source = str(step.get("source") or step.get("role") or "").lower()
        if source in ("agent", "assistant", "model"):
            agent_step = step
            break

    extra = agent_step.get("extra") if isinstance(agent_step.get("extra"), Mapping) else {}
    call_id = str(
        agent_step.get("call_id")
        or extra.get("call_id")
        or f"{run_id}-call-{call_index:03d}"
    )
    model = str(agent_step.get("model") or extra.get("model") or default_model)
    branch_id = str(
        agent_step.get("branch_id")
        or extra.get("branch_id")
        or default_branch
    )
    raw_dispatch = agent_step.get("dispatch_seq", extra.get("dispatch_seq"))
    dispatch_seq = raw_dispatch if type(raw_dispatch) is int else call_index

    parts: list[TracePart] = []
    rendered_segments: list[str] = []
    events_lines: list[dict[str, Any]] = []
    all_tool_calls: list[dict[str, Any]] = []
    all_tool_outputs: list[dict[str, Any]] = []

    for step in group:
        role, origin = _normalize_atif_role_origin(step)
        step_text = _extract_step_text(step.get("message"))
        events_lines.append({"kind": "atif.step", "step": dict(step)})

        step_tcs = [dict(tc) for tc in step.get("tool_calls", ()) if isinstance(tc, Mapping)]
        step_tos = _extract_tool_outputs(step)
        all_tool_calls.extend(step_tcs)
        all_tool_outputs.extend(step_tos)

        is_primary_agent = step is agent_step and role == PartRole.ASSISTANT.value
        if is_primary_agent:
            # If the agent step carries explicit input parts (e.g. from ATIF-v2 export), restore them
            step_parts = step.get("parts")
            if isinstance(step_parts, list):
                for sp in step_parts:
                    if not isinstance(sp, Mapping):
                        continue
                    sp_role = str(sp.get("role", PartRole.USER.value))
                    sp_origin = str(sp.get("origin", PartOrigin.HUMAN.value))
                    sp_text = sp.get("text")
                    sp_text_sha = (
                        store.put_text(sp_text)
                        if isinstance(sp_text, str)
                        else (sp_text if _is_sha256(sp_text) else None)
                    )
                    sp_atts: list[str] = []
                    for att in sp.get("attachments", ()):
                        if _is_sha256(att) and store.objects.has(att):
                            sp_atts.append(att)
                        elif isinstance(att, str):
                            sp_atts.append(store.put_text(att))
                    if sp_text_sha is not None or sp_atts:
                        parts.append(
                            TracePart(
                                role=sp_role if sp_role in _VALID_PART_ROLES else PartRole.USER.value,
                                origin=sp_origin if sp_origin in _VALID_PART_ORIGINS else PartOrigin.UNKNOWN.value,
                                text=sp_text_sha,
                                attachments=tuple(sp_atts),
                            )
                        )
                        if isinstance(sp_text, str):
                            rendered_segments.append(f"[{sp_role}] {sp_text}")
            elif not parts and isinstance(step.get("prompt"), str):
                prompt_sha = store.put_text(step["prompt"])
                parts.append(TracePart(role=PartRole.USER.value, origin=PartOrigin.RUNNER.value, text=prompt_sha))
                rendered_segments.append(step["prompt"])
            continue

        if step_text:
            text_sha = store.put_text(step_text)
            parts.append(TracePart(role=role, origin=origin, text=text_sha))
            rendered_segments.append(f"[{role}] {step_text}")

    # Preserve tool outputs as explicit tool parts if no explicit parts already captured them
    for to in all_tool_outputs:
        events_lines.append({"kind": "atif.tool_output", "result": to})

    if not parts:
        # Ensure at least one part capturing the rendered prompt or agent invocation context
        fallback_prompt = (
            agent_step.get("prompt")
            if isinstance(agent_step.get("prompt"), str)
            else _extract_step_text(agent_step.get("message")) or f"ATIF step {call_id}"
        )
        parts.append(
            TracePart(
                role=PartRole.USER.value,
                origin=PartOrigin.RUNNER.value,
                text=store.put_text(fallback_prompt),
            )
        )
        rendered_segments.append(fallback_prompt)

    rendered_text = (
        agent_step["prompt"]
        if isinstance(agent_step.get("prompt"), str)
        else "\n\n".join(rendered_segments)
    )
    request_sha = store.put_text(rendered_text)

    step_budget = (
        dict(agent_step["budget"])
        if isinstance(agent_step.get("budget"), Mapping)
        else (dict(run_budget) if run_budget else None)
    )
    step_usage = (
        dict(agent_step["usage"]) if isinstance(agent_step.get("usage"), Mapping) else None
    )
    duration_ms = agent_step.get("duration_ms")
    if duration_ms is not None and not isinstance(duration_ms, (int, float)):
        duration_ms = None

    config_payload: dict[str, Any] = {
        "call_id": call_id,
        "model": model,
        "branch_id": branch_id,
        "dispatch_seq": dispatch_seq,
        "runtime": dict(run_runtime),
    }
    if step_budget is not None:
        config_payload["budget"] = step_budget
    if step_usage is not None:
        config_payload["usage"] = step_usage
    if duration_ms is not None:
        config_payload["duration_ms"] = float(duration_ms)
    config_sha = store.put_json(config_payload)

    events_jsonl = "\n".join(
        json.dumps(ev, sort_keys=True, ensure_ascii=False) for ev in events_lines
    ) + "\n"
    events_sha = store.put_bytes(gzip.compress(events_jsonl.encode("utf-8"), mtime=0))

    raw_error = agent_step.get("error") or agent_step.get("failure") or extra.get("error")
    has_failure = raw_error is not None
    status = _normalize_call_status(
        agent_step.get("status") or extra.get("status"), has_failure=has_failure
    )

    response_text = _extract_step_text(agent_step.get("message"))
    answer_sha: str | None = None
    if response_text or all_tool_calls or status == CallStatus.COMPLETED.value:
        answer_payload: dict[str, Any] = {
            "call_id": call_id,
            "model": model,
            "message": response_text,
            "tool_calls": all_tool_calls,
            "tool_outputs": all_tool_outputs,
        }
        if step_usage is not None:
            answer_payload["usage"] = step_usage
        answer_sha = store.put_json(answer_payload)

    failure_sha: str | None = None
    if has_failure or status != CallStatus.COMPLETED.value:
        failure_payload = (
            dict(raw_error)
            if isinstance(raw_error, Mapping)
            else {
                "error": str(raw_error) if raw_error is not None else f"call {status}",
                "status": status,
                "call_id": call_id,
                "branch_id": branch_id,
            }
        )
        failure_sha = store.put_json(failure_payload)

    outcome: dict[str, Any] = {
        "status": status,
        "failure_precedence": bool(answer_sha is not None and failure_sha is not None),
    }
    if raw_error is not None:
        outcome["error"] = raw_error

    return TraceCall(
        id=call_id,
        model=model,
        parts=tuple(parts),
        request=request_sha,
        config=config_sha,
        events=events_sha,
        answer=answer_sha,
        failure=failure_sha,
        status=status,
        usage=step_usage,
        outcome=outcome,
        branch_id=branch_id,
        dispatch_seq=dispatch_seq,
        started_at=agent_step.get("started_at") or agent_step.get("timestamp"),
        ended_at=agent_step.get("ended_at"),
        duration_ms=float(duration_ms) if duration_ms is not None else None,
        budget=step_budget,
        tool_calls=tuple(all_tool_calls),
        tool_outputs=tuple(all_tool_outputs),
    )


def import_atif_trajectory(
    source: Path | Mapping[str, Any],
    store: EconTraceStore,
    *,
    run_id: str,
    stage: str = "discovery",
    kind: str = RunKind.ROOT.value,
    parents: Sequence[TraceParent] = (),
    runner: str = "harbor",
    default_model: str = "unknown",
    append: bool = True,
    select_last_output: bool = False,
) -> TraceRun:
    """Import an ATIF v2 (or v1.x) trajectory into content-addressed objects and a ``TraceRun``."""
    if isinstance(source, Path):
        raw_bytes = _read_regular_bytes_nofollow(source, label="ATIF trajectory")
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AtifFormatError("atif_invalid_json", f"cannot parse ATIF JSON: {exc}") from exc
    elif isinstance(source, Mapping):
        payload = dict(source)
        raw_bytes = _encode_json(payload)
    else:
        raise AtifFormatError("atif_invalid_source", f"expected Path or Mapping, got {type(source)!r}")

    major, minor = validate_atif_trajectory(payload)
    raw_atif_sha = store.put_bytes(raw_bytes)

    agent_info = payload.get("agent") if isinstance(payload.get("agent"), Mapping) else {}
    run_model = str(agent_info.get("model") or default_model)
    run_runtime = dict(payload.get("runtime") or {})
    run_runtime.setdefault("atif_version", f"{major}.{minor}")
    run_runtime.setdefault("session_id", payload.get("session_id"))
    run_runtime.setdefault("agent", dict(agent_info))
    run_budget = dict(payload.get("budget") or {})
    run_usage = dict(payload.get("usage") or {})
    branches = list(payload.get("branches") or [])
    default_branch = (
        str(branches[0]["branch_id"])
        if branches and isinstance(branches[0], Mapping) and _is_nonempty_str(branches[0].get("branch_id"))
        else "main"
    )

    meta_evidence_sha = store.put_json(
        {
            "schema": "econ-trace.atif-envelope/1",
            "schema_version": payload["schema_version"],
            "session_id": payload.get("session_id"),
            "agent": dict(agent_info),
            "runtime": run_runtime,
            "budget": run_budget,
            "usage": run_usage,
            "branches": branches,
        }
    )

    # Group ATIF steps into ordered model calls preserving call_id and branch_id
    steps: list[Mapping[str, Any]] = payload["steps"]
    groups: list[list[Mapping[str, Any]]] = []
    pending: list[Mapping[str, Any]] = []
    pending_call_id: str | None = None

    for step in steps:
        extra = step.get("extra") if isinstance(step.get("extra"), Mapping) else {}
        step_cid = step.get("call_id") or extra.get("call_id")
        role, _ = _normalize_atif_role_origin(step)

        if step_cid is not None:
            if pending and pending_call_id is not None and pending_call_id != step_cid:
                groups.append(pending)
                pending = []
            pending.append(step)
            pending_call_id = str(step_cid)
            if role == PartRole.ASSISTANT.value or step.get("error") is not None or step.get("failure") is not None:
                groups.append(pending)
                pending = []
                pending_call_id = None
        else:
            pending.append(step)
            if role == PartRole.ASSISTANT.value or step.get("error") is not None or step.get("failure") is not None:
                groups.append(pending)
                pending = []
                pending_call_id = None
    if pending:
        groups.append(pending)

    calls: list[TraceCall] = []
    outputs: list[str] = []
    for idx, group in enumerate(groups, 1):
        call = _build_call_from_atif_group(
            group,
            call_index=idx,
            run_id=run_id,
            store=store,
            default_model=run_model,
            run_runtime=run_runtime,
            run_budget=run_budget,
            default_branch=default_branch,
        )
        calls.append(call)
        if call.status == CallStatus.COMPLETED.value and call.answer is not None:
            outputs.append(call.answer)

    if not outputs and calls:
        # Preserve terminal failure or raw trajectory artifact as output if no completed answer
        fallback = calls[-1].failure or calls[-1].answer or raw_atif_sha
        outputs.append(fallback)

    run = TraceRun(
        id=run_id,
        runner=runner,
        stage=stage,
        kind=str(kind),
        parents=tuple(parents),
        calls=tuple(calls),
        evidence=(raw_atif_sha, meta_evidence_sha),
        outputs=tuple(outputs),
    )

    timed_attempt: TimedAttempt | None = None
    wall_s = run_runtime.get("duration_ms")
    if wall_s is not None or run_usage:
        timed_attempt = TimedAttempt(
            attempt_id=f"{run_id}-timed",
            run_id=run_id,
            stage=stage,
            status=(calls[-1].status if calls else CallStatus.COMPLETED.value),
            wall_seconds=(float(wall_s) / 1000.0 if isinstance(wall_s, (int, float)) else None),
            cost_usd=(
                float(run_usage["cost_usd"])
                if isinstance(run_usage.get("cost_usd"), (int, float))
                else None
            ),
            usage=run_usage,
            result_artifact=(outputs[-1] if outputs else None),
            started_at=run_runtime.get("started_at"),
            ended_at=run_runtime.get("ended_at"),
        )

    if append:
        store.append_run(
            run,
            select_artifact=(outputs[-1] if select_last_output and outputs else None),
            timed_attempt=timed_attempt,
        )
    return run


def export_atif_trajectory(
    bundle: Path | EconTraceStore,
    *,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Export an ``econ-trace/1`` bundle (or single run) to canonical ``ATIF-v2.0``."""
    store = EconTraceStore.open(bundle) if isinstance(bundle, Path) else bundle
    # Always verify referenced objects on read!
    target_runs = [r for r in store.runs if run_id is None or r.id == run_id]
    if not target_runs:
        raise TraceValidationError("run_not_found", f"no matching run found for run_id={run_id!r}")

    steps: list[dict[str, Any]] = []
    branches_seen: dict[str, dict[str, Any]] = {}
    total_in = 0
    total_out = 0
    total_cost = 0.0
    has_usage = False
    has_cost = False
    merged_budget: dict[str, Any] = {}
    primary_model = "unknown"
    primary_runner = target_runs[0].runner
    step_counter = 0

    for run in target_runs:
        for call in run.calls:
            if primary_model == "unknown":
                primary_model = call.model
            call_cfg: dict[str, Any] = {}
            if call.config is not None:
                cfg_obj = store.objects.get_json(call.config)
                if isinstance(cfg_obj, dict):
                    call_cfg = cfg_obj

            branch_id = call.branch_id or str(call_cfg.get("branch_id") or "main")
            if branch_id not in branches_seen:
                branches_seen[branch_id] = {
                    "branch_id": branch_id,
                    "run_id": run.id,
                    "status": call.status,
                }
            else:
                branches_seen[branch_id]["status"] = call.status

            # Decode parts
            exported_parts: list[dict[str, Any]] = []
            for part in call.parts:
                text_val = store.objects.get_text(part.text) if part.text is not None else None
                for att in part.attachments:
                    store.objects.verify(att)
                exported_parts.append(
                    {
                        "role": part.role,
                        "origin": part.origin,
                        "text": text_val,
                        "text_sha256": part.text,
                        "attachments": list(part.attachments),
                    }
                )

            prompt_text = store.objects.get_text(call.request) if call.request is not None else None
            if call.events is not None:
                store.objects.verify(call.events)

            answer_message = ""
            tool_calls = list(call.tool_calls)
            tool_outputs = list(call.tool_outputs)
            if call.answer is not None:
                raw_ans = store.objects.get_bytes(call.answer)
                try:
                    ans_json = json.loads(raw_ans.decode("utf-8"))
                    if isinstance(ans_json, dict):
                        answer_message = str(ans_json.get("message", ans_json.get("answer", "")))
                        if not tool_calls and isinstance(ans_json.get("tool_calls"), list):
                            tool_calls = list(ans_json["tool_calls"])
                        if not tool_outputs and isinstance(ans_json.get("tool_outputs"), list):
                            tool_outputs = list(ans_json["tool_outputs"])
                    else:
                        answer_message = raw_ans.decode("utf-8")
                except (UnicodeDecodeError, json.JSONDecodeError):
                    answer_message = raw_ans.decode("utf-8", errors="replace")

            failure_obj: Any = None
            if call.failure is not None:
                raw_fail = store.objects.get_bytes(call.failure)
                try:
                    failure_obj = json.loads(raw_fail.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    failure_obj = raw_fail.decode("utf-8", errors="replace")

            usage = call.usage or (
                call_cfg.get("usage") if isinstance(call_cfg.get("usage"), dict) else None
            )
            if isinstance(usage, dict):
                has_usage = True
                if isinstance(usage.get("input_tokens"), int):
                    total_in += usage["input_tokens"]
                if isinstance(usage.get("output_tokens"), int):
                    total_out += usage["output_tokens"]
                if isinstance(usage.get("cost_usd"), (int, float)):
                    has_cost = True
                    total_cost += float(usage["cost_usd"])

            budget = call.budget or (
                call_cfg.get("budget") if isinstance(call_cfg.get("budget"), dict) else None
            )
            if isinstance(budget, dict):
                merged_budget.update(budget)

            duration_ms = call.duration_ms
            if duration_ms is None and isinstance(call_cfg.get("duration_ms"), (int, float)):
                duration_ms = float(call_cfg["duration_ms"])

            step_counter += 1
            step_entry: dict[str, Any] = {
                "step_id": step_counter,
                "call_id": call.id,
                "run_id": run.id,
                "branch_id": branch_id,
                "dispatch_seq": call.dispatch_seq if call.dispatch_seq is not None else step_counter,
                "source": "agent",
                "role": "assistant",
                "model": call.model,
                "status": call.status,
                "parts": exported_parts,
                "prompt": prompt_text,
                "message": answer_message,
                "tool_calls": tool_calls,
                "observation": {"results": tool_outputs},
                "error": failure_obj,
                "usage": usage,
                "duration_ms": duration_ms,
                "budget": budget,
                "timestamp": call.started_at,
                "extra": {
                    "stage": run.stage,
                    "kind": run.kind,
                    "econ_trace_refs": {
                        "request": call.request,
                        "config": call.config,
                        "events": call.events,
                        "answer": call.answer,
                        "failure": call.failure,
                    },
                },
            }
            steps.append(step_entry)

    agg_usage: dict[str, Any] = {}
    if has_usage:
        agg_usage["input_tokens"] = total_in
        agg_usage["output_tokens"] = total_out
        agg_usage["total_tokens"] = total_in + total_out
    if has_cost:
        agg_usage["cost_usd"] = round(total_cost, 6)

    trajectory: dict[str, Any] = {
        "schema_version": ATIF_V2_SCHEMA,
        "session_id": f"{store.problem}/{run_id}" if run_id else store.problem,
        "agent": {"name": primary_runner, "version": TRACE_VERSION, "model": primary_model},
        "runtime": {
            "runner": primary_runner,
            "problem": store.problem,
            "question_sha256": store.question,
            "coverage": store.coverage,
            "visibility": store.visibility,
            "run_ids": [r.id for r in target_runs],
        },
        "budget": merged_budget,
        "usage": agg_usage,
        "branches": list(branches_seen.values()),
        "steps": steps,
        "extra": {
            "timed_attempts": [t.to_dict() for t in store.timed_attempts],
            "gaps": list(store.gaps),
        },
    }
    validate_atif_trajectory(trajectory)
    return trajectory


# ---------------------------------------------------------------- Harbor trial importer


def _read_json_if_exists(path: Path) -> Any | None:
    if not path.exists():
        return None
    raw = _read_regular_bytes_nofollow(path, label=str(path))
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _extract_pass_sort_key(
    pass_dir: Path,
    *,
    atif_call_meta: Mapping[str, Mapping[str, Any]],
) -> tuple[int, int, str, str, bool]:
    """Return deterministic sort key prioritizing explicit dispatch_seq over timestamps.

    Returns ``(priority_tier, dispatch_seq_or_0, timestamp_str, dir_name, used_timestamp_fallback)``.
    """
    req = _read_json_if_exists(pass_dir / "request.json")
    meta = atif_call_meta.get(pass_dir.name, {})
    req_dict = req if isinstance(req, Mapping) else {}
    call_id = str(req_dict.get("call_id") or meta.get("call_id") or pass_dir.name)
    meta = atif_call_meta.get(call_id, meta)

    dispatch_seq = req_dict.get("dispatch_seq")
    if type(dispatch_seq) is not int:
        dispatch_seq = meta.get("dispatch_seq")
    if type(dispatch_seq) is int:
        return (0, dispatch_seq, "", pass_dir.name, False)

    started_at = req_dict.get("started_at") or meta.get("started_at") or meta.get("timestamp")
    if isinstance(started_at, str) and started_at:
        return (1, 0, started_at, pass_dir.name, True)

    return (2, 0, "", pass_dir.name, True)


def import_harbor_trial(
    trial_dir: Path,
    store: EconTraceStore,
    *,
    run_id: str,
    stage: str = "discovery",
    kind: str = RunKind.ROOT.value,
    parents: Sequence[TraceParent] = (),
    runner: str = "harbor",
    default_model: str = "unknown",
    missing_gaps: Sequence[str | GapRecord] = (),
    redactions: Sequence[RedactionRecord] = (),
    require_complete: bool = False,
    append: bool = True,
    select_last_output: bool = True,
) -> TraceRun:
    """Import a Harbor trial directory into an ``econ-trace/1`` run and content-addressed objects.

    Maps:
    - ``task.toml``, ``instruction.md``, ``result.json``, ``exception.*``, ``verifier/*``,
      ``inputs/*``, ``progress/*``, ``experiments/*``, ``drafts/*``, ``checkpoints/*`` -> ``evidence``
      (and checkpoints/outputs -> ``outputs``)
    - ``agent/trajectory.json`` (ATIF v2/v1.x) -> ``evidence`` + call metadata (or calls when
      no ``agent/codex-pass-*`` directories exist)
    - ``agent/codex-pass-*`` -> ordered ``calls`` (``request.json`` -> ``config``, ``prompt.md`` ->
      ``request``, ``events.jsonl.gz``/``events.jsonl`` -> ``events``, ``answer.json`` -> ``answer``,
      ``failure.json`` -> ``failure`` with failure taking precedence over any leftover answer!)
    """
    tdir = Path(trial_dir)
    _reject_symlink(tdir, label="Harbor trial directory")
    if not tdir.is_dir():
        raise TraceValidationError("missing_trial_dir", f"Harbor trial directory not found: {tdir}")

    evidence: list[str] = []
    outputs: list[str] = []
    detected_gaps: list[GapRecord] = []

    def add_evidence_file(path: Path) -> str | None:
        if path.exists() and path.is_file():
            sha = store.put_file(path)
            if sha not in evidence:
                evidence.append(sha)
            return sha
        return None

    def add_output_file(path: Path) -> str | None:
        if path.exists() and path.is_file():
            sha = store.put_file(path)
            if sha not in outputs:
                outputs.append(sha)
            return sha
        return None

    # Core Harbor trial files
    add_evidence_file(tdir / "task.toml")
    add_evidence_file(tdir / "instruction.md")
    result_sha = add_evidence_file(tdir / "result.json")
    result_data = _read_json_if_exists(tdir / "result.json")

    # Trial exceptions (kept distinct from solver call outcomes!)
    for exc_name in ("exception.txt", "exception.json", "trial_exception.json"):
        add_evidence_file(tdir / exc_name)

    # Supporting artifacts directories
    for ev_dir_name in ("inputs", "progress", "experiments", "drafts"):
        sub = tdir / ev_dir_name
        if sub.is_dir():
            for child in sorted(p for p in sub.rglob("*") if p.is_file()):
                add_evidence_file(child)

    # Checkpoints are both run evidence and outputs (so resume runs can pin them!)
    checkpoints_dir = tdir / "checkpoints"
    if checkpoints_dir.is_dir():
        for child in sorted(p for p in checkpoints_dir.rglob("*") if p.is_file()):
            sha = add_evidence_file(child)
            if sha is not None and sha not in outputs:
                outputs.append(sha)

    # Verifier receipts: missing verifier output is distinct from an unsuccessful solver call
    verifier_dir = tdir / "verifier"
    verifier_files = (
        sorted(p for p in verifier_dir.rglob("*") if p.is_file()) if verifier_dir.is_dir() else []
    )
    if verifier_files:
        for vf in verifier_files:
            add_evidence_file(vf)
    else:
        detected_gaps.append(
            GapRecord(
                kind=GapKind.MISSING.value,
                description="Missing verifier output (distinct from solver call outcome)",
                affected_stage=stage,
                run_id=run_id,
            )
        )

    # Explicit outputs directory
    outputs_dir = tdir / "outputs"
    if outputs_dir.is_dir():
        for child in sorted(p for p in outputs_dir.rglob("*") if p.is_file()):
            add_output_file(child)

    # ATIF trajectory (agent/trajectory.json or trajectory.json)
    atif_path = tdir / "agent" / "trajectory.json"
    if not atif_path.is_file():
        alt_atif = tdir / "trajectory.json"
        atif_path = alt_atif if alt_atif.is_file() else atif_path

    atif_payload: dict[str, Any] | None = None
    atif_call_meta: dict[str, dict[str, Any]] = {}
    if atif_path.is_file():
        raw_atif = _read_regular_bytes_nofollow(atif_path, label="agent/trajectory.json")
        try:
            loaded = json.loads(raw_atif.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AtifFormatError("atif_invalid_json", f"cannot parse {atif_path}: {exc}") from exc
        validate_atif_trajectory(loaded)
        atif_payload = loaded
        atif_sha = store.put_bytes(raw_atif)
        if atif_sha not in evidence:
            evidence.append(atif_sha)
        for step in loaded.get("steps", ()):
            if not isinstance(step, Mapping):
                continue
            extra = step.get("extra") if isinstance(step.get("extra"), Mapping) else {}
            cid = step.get("call_id") or extra.get("call_id")
            if _is_nonempty_str(cid):
                atif_call_meta[str(cid)] = dict(step)

    # Discover agent/codex-pass-* directories
    agent_dir = tdir / "agent"
    pass_dirs = (
        [
            p
            for p in agent_dir.iterdir()
            if p.is_dir() and not p.is_symlink() and p.name.startswith("codex-pass-")
        ]
        if agent_dir.is_dir()
        else []
    )

    calls: list[TraceCall] = []
    if pass_dirs:
        keyed = [
            (_extract_pass_sort_key(pdir, atif_call_meta=atif_call_meta), pdir)
            for pdir in pass_dirs
        ]
        keyed.sort(key=lambda pair: pair[0][:4])

        # Disclose timestamp/missing-dispatch ambiguity if fallback ordering was used with ties/missing keys
        fallback_items = [k for k, _ in keyed if k[4]]
        if len(pass_dirs) > 1 and fallback_items:
            timestamps = [k[2] for k in fallback_items]
            if any(k[0] == 2 for k in fallback_items) or len(set(timestamps)) < len(timestamps):
                detected_gaps.append(
                    GapRecord(
                        kind=GapKind.MISSING.value,
                        description="Call dispatch order inferred without unique explicit dispatch_seq",
                        affected_stage=stage,
                        run_id=run_id,
                    )
                )

        atif_agent_model = (
            str(atif_payload.get("agent", {}).get("model"))
            if isinstance(atif_payload, Mapping)
            and isinstance(atif_payload.get("agent"), Mapping)
            and _is_nonempty_str(atif_payload["agent"].get("model"))
            else default_model
        )

        for seq_idx, (sort_key, pdir) in enumerate(keyed, 1):
            req_path = pdir / "request.json"
            prompt_path = pdir / "prompt.md"
            events_gz_path = pdir / "events.jsonl.gz"
            events_plain_path = pdir / "events.jsonl"
            answer_path = pdir / "answer.json"
            failure_path = pdir / "failure.json"

            req_data = _read_json_if_exists(req_path)
            req_dict = req_data if isinstance(req_data, Mapping) else {}
            call_id = str(req_dict.get("call_id") or pdir.name)
            atif_step = atif_call_meta.get(call_id, atif_call_meta.get(pdir.name, {}))

            model = str(
                req_dict.get("model")
                or atif_step.get("model")
                or atif_agent_model
            )

            config_sha = store.put_file(req_path) if req_path.is_file() else None
            if config_sha is None:
                detected_gaps.append(
                    GapRecord(
                        kind=GapKind.MISSING.value,
                        description=f"Missing request.json for call {call_id}",
                        affected_stage=stage,
                        run_id=run_id,
                    )
                )

            request_sha = store.put_file(prompt_path) if prompt_path.is_file() else None
            if request_sha is None:
                detected_gaps.append(
                    GapRecord(
                        kind=GapKind.MISSING.value,
                        description=f"Missing prompt.md for call {call_id}",
                        affected_stage=stage,
                        run_id=run_id,
                    )
                )

            events_sha: str | None = None
            if events_gz_path.is_file():
                events_sha = store.put_file(events_gz_path)
                _validate_events_readable(
                    store.objects.get_bytes(events_sha), call_id=call_id, digest=events_sha
                )
            elif events_plain_path.is_file():
                events_sha = store.put_file(events_plain_path)
                _validate_events_readable(
                    store.objects.get_bytes(events_sha), call_id=call_id, digest=events_sha
                )
            else:
                detected_gaps.append(
                    GapRecord(
                        kind=GapKind.MISSING.value,
                        description=f"Missing events stream for call {call_id}",
                        affected_stage=stage,
                        run_id=run_id,
                    )
                )

            # Build ordered parts from explicit request.json parts (or prompt.md)
            parts: list[TracePart] = []
            raw_parts = req_dict.get("parts")
            if isinstance(raw_parts, list) and raw_parts:
                for rp in raw_parts:
                    if not isinstance(rp, Mapping):
                        continue
                    role = str(rp.get("role", PartRole.USER.value))
                    origin = str(rp.get("origin", PartOrigin.RUNNER.value))
                    text_val = rp.get("text")
                    text_sha: str | None = None
                    if isinstance(text_val, str):
                        text_sha = (
                            text_val
                            if _is_sha256(text_val) and store.objects.has(text_val)
                            else store.put_text(text_val)
                        )
                    atts: list[str] = []
                    for att in rp.get("attachments", ()):
                        if isinstance(att, str):
                            if _is_sha256(att) and store.objects.has(att):
                                atts.append(att)
                            elif (pdir / att).is_file():
                                atts.append(store.put_file(pdir / att))
                            elif (tdir / att).is_file():
                                atts.append(store.put_file(tdir / att))
                            else:
                                atts.append(store.put_text(att))
                    if text_sha is not None or atts:
                        parts.append(
                            TracePart(
                                role=role if role in _VALID_PART_ROLES else PartRole.USER.value,
                                origin=origin if origin in _VALID_PART_ORIGINS else PartOrigin.RUNNER.value,
                                text=text_sha,
                                attachments=tuple(atts),
                            )
                        )
            elif request_sha is not None:
                parts.append(
                    TracePart(
                        role=PartRole.USER.value,
                        origin=PartOrigin.RUNNER.value,
                        text=request_sha,
                    )
                )

            # Preserve BOTH answer.json and failure.json; failure ALWAYS takes precedence!
            answer_sha = store.put_file(answer_path) if answer_path.is_file() else None
            failure_sha = store.put_file(failure_path) if failure_path.is_file() else None
            failure_data = _read_json_if_exists(failure_path)
            if failure_sha is not None:
                raw_fail_status = (
                    failure_data.get("status") if isinstance(failure_data, Mapping) else None
                )
                status = _normalize_call_status(raw_fail_status, has_failure=True)
            elif answer_sha is not None:
                status = CallStatus.COMPLETED.value
            else:
                status = CallStatus.INTERRUPTED.value
                detected_gaps.append(
                    GapRecord(
                        kind=GapKind.MISSING.value,
                        description=f"Missing both answer.json and failure.json for call {call_id}",
                        affected_stage=stage,
                        run_id=run_id,
                    )
                )

            usage = (
                dict(atif_step["usage"])
                if isinstance(atif_step.get("usage"), Mapping)
                else (
                    dict(req_dict["usage"]) if isinstance(req_dict.get("usage"), Mapping) else None
                )
            )
            budget = (
                dict(req_dict["budget"])
                if isinstance(req_dict.get("budget"), Mapping)
                else (
                    dict(atif_step["budget"])
                    if isinstance(atif_step.get("budget"), Mapping)
                    else None
                )
            )
            branch_id = str(
                req_dict.get("branch_id") or atif_step.get("branch_id") or "main"
            )
            dispatch_seq = sort_key[1] if sort_key[0] == 0 else seq_idx
            tool_calls = tuple(
                dict(tc) for tc in atif_step.get("tool_calls", ()) if isinstance(tc, Mapping)
            )
            tool_outputs = tuple(_extract_tool_outputs(atif_step))

            call = TraceCall(
                id=call_id,
                model=model,
                parts=tuple(parts),
                request=request_sha,
                config=config_sha,
                events=events_sha,
                answer=answer_sha,
                failure=failure_sha,
                status=status,
                usage=usage,
                outcome={
                    "status": status,
                    "failure_precedence": bool(answer_sha is not None and failure_sha is not None),
                },
                branch_id=branch_id,
                dispatch_seq=dispatch_seq,
                started_at=req_dict.get("started_at") or atif_step.get("timestamp"),
                ended_at=req_dict.get("ended_at") or atif_step.get("ended_at"),
                duration_ms=(
                    float(atif_step["duration_ms"])
                    if isinstance(atif_step.get("duration_ms"), (int, float))
                    else None
                ),
                budget=budget,
                tool_calls=tool_calls,
                tool_outputs=tool_outputs,
            )
            calls.append(call)
            if status == CallStatus.COMPLETED.value and answer_sha is not None and answer_sha not in outputs:
                outputs.append(answer_sha)
    elif atif_payload is not None:
        # Fallback to ATIF trajectory calls when no codex-pass-* directories exist
        atif_run = import_atif_trajectory(
            atif_payload,
            store,
            run_id=run_id,
            stage=stage,
            kind=kind,
            parents=parents,
            runner=runner,
            default_model=default_model,
            append=False,
        )
        calls.extend(atif_run.calls)
        for ev in atif_run.evidence:
            if ev not in evidence:
                evidence.append(ev)
        for out in atif_run.outputs:
            if out not in outputs:
                outputs.append(out)
    else:
        detected_gaps.append(
            GapRecord(
                kind=GapKind.MISSING.value,
                description="No agent/codex-pass-* directories or agent/trajectory.json found in Harbor trial",
                affected_stage=stage,
                run_id=run_id,
            )
        )

    # Ensure outputs has at least one artifact if any call produced a failure/answer or result.json
    if not outputs:
        for call in reversed(calls):
            candidate = call.failure or call.answer
            if candidate is not None:
                outputs.append(candidate)
                break
    if not outputs and result_sha is not None:
        outputs.append(result_sha)

    # Apply explicit missing gaps and redactions
    for g in missing_gaps:
        if isinstance(g, GapRecord):
            detected_gaps.append(g)
        elif _is_nonempty_str(g):
            detected_gaps.append(
                GapRecord(
                    kind=GapKind.MISSING.value,
                    description=g,
                    affected_stage=stage,
                    run_id=run_id,
                )
            )

    for red in redactions:
        red_sha = store.record_redaction(red, persist=False)
        if red_sha not in evidence:
            evidence.append(red_sha)

    for gap in detected_gaps:
        store.record_gap(gap, persist=False)

    # Extract timed attempt from result.json if timing/spend is recorded
    timed_attempt: TimedAttempt | None = None
    if isinstance(result_data, Mapping):
        wall = result_data.get("wall_seconds", result_data.get("duration_seconds"))
        cost = result_data.get("cost_usd")
        usage = result_data.get("usage") if isinstance(result_data.get("usage"), Mapping) else {}
        if wall is not None or cost is not None or usage:
            timed_attempt = TimedAttempt(
                attempt_id=str(result_data.get("attempt_id") or f"{run_id}-timed"),
                run_id=run_id,
                stage=stage,
                status=(
                    calls[-1].status
                    if calls
                    else str(result_data.get("status", CallStatus.COMPLETED.value))
                ),
                wall_seconds=float(wall) if isinstance(wall, (int, float)) else None,
                cost_usd=float(cost) if isinstance(cost, (int, float)) else None,
                usage=dict(usage),
                result_artifact=(outputs[-1] if outputs else None),
                started_at=result_data.get("started_at"),
                ended_at=result_data.get("ended_at"),
            )

    if require_complete:
        if store.gaps or store.gap_records or store.redactions:
            raise TraceCoverageError(
                "complete_with_gaps",
                f"Harbor trial {tdir.name!r} has {len(store.gaps)} gap(s) and cannot be marked complete",
            )
        if not evidence:
            raise TraceCoverageError(
                "complete_missing_evidence",
                f"Harbor trial {tdir.name!r} has no evidence and cannot be marked complete",
            )
        for call in calls:
            if not call.parts or call.request is None or call.config is None or call.events is None:
                raise TraceCoverageError(
                    "complete_missing_call_fields",
                    f"call {call.id!r} missing required fields for coverage='complete'",
                )

    run = TraceRun(
        id=run_id,
        runner=runner,
        stage=stage,
        kind=str(kind),
        parents=tuple(parents),
        calls=tuple(calls),
        evidence=tuple(evidence),
        outputs=tuple(outputs),
    )

    if append:
        if require_complete:
            store.coverage = Coverage.COMPLETE.value
        elif store.gaps and store.coverage == Coverage.COMPLETE.value:
            store.coverage = Coverage.PARTIAL.value
        store.append_run(
            run,
            select_artifact=(outputs[-1] if select_last_output and outputs else None),
            timed_attempt=timed_attempt,
        )
    return run


# ---------------------------------------------------------------- explicit historical partial import


def import_historical_trace(
    store: EconTraceStore,
    *,
    run: TraceRun,
    missing_items: Sequence[str | GapRecord] = (),
    redactions: Sequence[RedactionRecord] = (),
    requested_coverage: str = Coverage.PARTIAL.value,
    select_artifact: str | None = None,
    timed_attempt: TimedAttempt | None = None,
) -> TraceRun:
    """Explicit historical partial-import path distinguishing missing data from redactions.

    Refuses ``requested_coverage='complete'`` whenever any missing item or redaction exists
    (or when required call/evidence fields are absent).
    """
    if str(requested_coverage) not in _VALID_COVERAGES:
        raise TraceValidationError(
            "invalid_coverage", f"unsupported requested_coverage: {requested_coverage!r}"
        )

    missing_records: list[GapRecord] = []
    for item in missing_items:
        if isinstance(item, GapRecord):
            if item.kind != GapKind.MISSING.value:
                raise TraceValidationError(
                    "expected_missing_gap",
                    f"missing_items entries must have kind='missing', got {item.kind!r}",
                )
            missing_records.append(item)
        elif _is_nonempty_str(item):
            missing_records.append(
                GapRecord(
                    kind=GapKind.MISSING.value,
                    description=item,
                    affected_stage=run.stage,
                    run_id=run.id,
                )
            )
        else:
            raise TraceValidationError("invalid_gap", f"invalid missing item: {item!r}")

    has_any_gap = bool(missing_records or redactions or store.gaps or store.redactions)
    missing_required_fields = (not run.evidence) or any(
        (not c.parts or c.request is None or c.config is None or c.events is None)
        for c in run.calls
    )
    if str(requested_coverage) == Coverage.COMPLETE.value and (has_any_gap or missing_required_fields):
        raise TraceCoverageError(
            "complete_refused_for_incomplete_history",
            "historical trace has missing data or redactions and cannot be marked coverage='complete'",
        )

    evidence = list(run.evidence)
    for red in redactions:
        red_sha = store.record_redaction(red, persist=False)
        if red_sha not in evidence:
            evidence.append(red_sha)
    for gap in missing_records:
        store.record_gap(gap, persist=False)

    if redactions and store.visibility == Visibility.PUBLIC.value:
        store.visibility = Visibility.REDACTED.value
    store.coverage = str(requested_coverage)

    final_run = TraceRun(
        id=run.id,
        runner=run.runner,
        stage=run.stage,
        kind=run.kind,
        parents=run.parents,
        calls=run.calls,
        evidence=tuple(evidence),
        outputs=run.outputs,
    )
    store.append_run(
        final_run,
        select_artifact=select_artifact,
        timed_attempt=timed_attempt,
    )
    return final_run
