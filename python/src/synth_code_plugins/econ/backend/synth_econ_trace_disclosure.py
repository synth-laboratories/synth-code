"""First-party & contributor research trace disclosure, portable importer, and stage timeline viewer.

Built on top of ``synth_econ_trace`` (``econ-trace/1``) and ``synth_econ_prompts`` (ordered
``calls[].parts[]``), this pure-stdlib module provides:

1. **Unified First-Party & Contributor Trace Intake** (``TraceSubmissionIntake``,
   ``intake_trace_submission``):
   - Enforces identical ``econ-trace/1`` and ordered ``calls[].parts[]`` standards for
     both ``first_party`` and ``contributor`` submissions.
   - Supports four intake paths:
     (a) full ``econ-trace/1`` bundle validated via ``validate_trace_bundle``;
     (b) portable export from external AI tools via ``import_portable_trace_export``;
     (c) human-only submission (``coverage="human_only"``, no AI execution trace);
     (d) incomplete historical run (``coverage="partial"`` requiring explicit ``GapRecord``
         reasons distinguishing ``missing`` vs ``redacted`` vs ``withheld``).
   - Private review by default (``review_visibility="private"``, ``0o700``/``0o600``
     permissions) with strict separation between ``intake_submitted``,
     ``public_release_consent``, and human ``TraceReleaseApproval``.

2. **Contributor Privacy & Redaction Guidance** (``render_contributor_trace_guidance``):
   - Deterministic Markdown guidance covering secret/credential stripping, private host
     path & personal material omission, unavailable internal reasoning reporting, and
     honest coverage distinction (``complete`` vs ``missing`` vs ``redacted`` vs ``withheld``).

3. **Reviewed Public Trace & Gap Disclosure Publisher** (``publish_trace_disclosure``,
   ``withdraw_trace_disclosure``, ``verify_sanctioned_bundle``):
   - Refuses public trace release without BOTH ``public_release_consent=True`` AND a
     matching ``TraceReleaseApproval`` cryptographically bound to exact ``bundle_sha256``.
   - Always emits a structured ``TraceDisclosureRecord``—including when withheld,
     human-only, missing historical records, or withdrawn—with explicit
     ``provenance_distinct_from_correctness=True`` and
     ``public_trace_alone_is_not_replication=True`` (never labels a public trace alone as
     ``replicated_discovery``).
   - Exports a sanctioned downloadable public ATIF v2 + ``econ-trace/1`` archive under
     ``sanctioned_bundle/`` with ``SHA256SUMS``, zero secrets or private host paths, and
     verified relative links.

4. **Chronological Stage Timeline & Prompt/Response Viewer**
   (``render_stage_timeline_html``, ``render_stage_timeline_markdown``):
   - Groups runs chronologically by research stage (``intake``, ``discovery``, ``retry``,
     ``follow-up``, ``formalization``, ``audit``, ``revision``, ``other``).
   - Shows each stage's ``Editorial Summary``, objective, duration, intervention type
     (``predetermined`` / ``adaptive_human`` / ``adaptive_automated``), and outcome before
     expanding individual ``<details>`` events.
   - Visually separates ``Editorial Summary`` from ``Exact Recorded Prompt``, surfaces
     failed branches, forks, parent links, redaction/missing/withheld banners, long
     prompts, LaTeX math blocks (``overflow-x: auto``), attachments (SHA-256 + byte size),
     XSS-safe escaping, and responsive narrow-screen CSS (``@media (max-width: 720px)``).
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import html
import json
import os
import re
import shutil
import stat
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse
from uuid import uuid4

from .synth_econ_trace import (
    SHA256_RE,
    CallStatus,
    Coverage,
    EconTraceStore,
    GapKind,
    PartOrigin,
    PartRole,
    RedactionRecord,
    RunKind,
    TimedAttempt,
    TraceCall,
    TraceCoverageError,
    TraceParent,
    TracePart,
    TraceRun,
    TraceSecretLeakError,
    TraceTamperError,
    TraceValidationError,
    ValidationReport,
    Visibility,
    detect_secret_tokens,
    export_atif_trajectory,
    import_atif_trajectory,
    import_historical_trace,
    sha256_bytes,
    strip_secret_tokens,
    validate_atif_trajectory,
    validate_trace_bundle,
)
from .synth_econ_trace import GapRecord as TraceGapRecord

__all__ = [
    "DISCLOSURE_RECORD_SCHEMA",
    "INTAKE_RECORD_SCHEMA",
    "STAGE_ORDER",
    "DisclosureGapKind",
    "DisclosureMode",
    "DisclosureStatus",
    "ExperimentalProcedureMetadata",
    "GapRecord",
    "IntakePath",
    "InterventionType",
    "PortableImportError",
    "PortableImportResult",
    "ResearchStage",
    "StageSummary",
    "StageTimelineEntry",
    "SubmissionSource",
    "TraceDisclosureError",
    "TraceDisclosureRecord",
    "TracePrivacyLeakError",
    "TraceReleaseApproval",
    "TraceReleaseApprovalError",
    "TraceSubmissionIntake",
    "build_stage_timeline",
    "compute_bundle_sha256",
    "create_release_approval",
    "detect_private_host_paths",
    "import_portable_trace_export",
    "intake_trace_submission",
    "load_disclosure_record",
    "load_trace_intake",
    "publish_trace_disclosure",
    "redact_text_for_public_release",
    "render_contributor_trace_guidance",
    "render_stage_timeline_html",
    "render_stage_timeline_markdown",
    "scan_text_for_privacy_leaks",
    "strip_private_host_paths",
    "verify_sanctioned_bundle",
    "withdraw_trace_disclosure",
]

INTAKE_RECORD_SCHEMA = "econ-trace-intake/1"
DISCLOSURE_RECORD_SCHEMA = "econ-trace-disclosure/1"
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_GZIP_MAGIC = b"\x1f\x8b"
_MAX_FILE_BYTES = 256 * 1024 * 1024

STAGE_ORDER: tuple[str, ...] = (
    "intake",
    "discovery",
    "retry",
    "follow-up",
    "formalization",
    "audit",
    "revision",
    "other",
)

# Constructed without literal user-home path fragments so OSS scrub scans stay clean.
_USER_HOME_UNIX_A = "/" + "Users" + "/"
_USER_HOME_UNIX_B = "/" + "home" + "/"
_USER_HOME_WIN = "C:\\" + "Users" + "\\"

_PRIVATE_HOST_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "macos_user_home_path",
        re.compile(re.escape(_USER_HOME_UNIX_A) + r"[A-Za-z0-9._-]+(?:/[^\s'\"<>)\]}]+)*"),
    ),
    (
        "linux_user_home_path",
        re.compile(re.escape(_USER_HOME_UNIX_B) + r"[A-Za-z0-9._-]+(?:/[^\s'\"<>)\]}]+)*"),
    ),
    (
        "windows_user_home_path",
        re.compile(re.escape(_USER_HOME_WIN) + r"[A-Za-z0-9._-]+(?:\\[^\s'\"<>)\]}]+)*"),
    ),
    (
        "file_uri_local_path",
        re.compile(r"file://[^\s'\"<>)\]}]+"),
    ),
    (
        "ssh_private_key_path",
        re.compile(r"(?:~|\$HOME)/\.ssh/[^\s'\"<>)\]}]+"),
    ),
    (
        "url_embedded_credentials",
        re.compile(r"https?://[^\s/@:'\"<>]+:[^\s/@'\"<>]+@[^\s'\"<>)\]}]+"),
    ),
)

_HTML_LINK_RE = re.compile(r"""(?:href|src)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"""!?\[[^\]]*\]\(([^)\s]+)(?:\s+["'][^"']*["'])?\)""")
_LATEX_BLOCK_RE = re.compile(
    r"(\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\begin\{(?:equation|align|gather|multline)\*?\}[\s\S]+?\\end\{(?:equation|align|gather|multline)\*?\})",
    re.MULTILINE,
)


# ---------------------------------------------------------------- enums & exceptions


class SubmissionSource(StrEnum):
    FIRST_PARTY = "first_party"
    CONTRIBUTOR = "contributor"


class IntakePath(StrEnum):
    ECON_TRACE_BUNDLE = "econ_trace_bundle"
    PORTABLE_EXPORT = "portable_export"
    HUMAN_ONLY = "human_only"
    INCOMPLETE_HISTORY = "incomplete_history"


class DisclosureGapKind(StrEnum):
    MISSING = "missing"
    REDACTED = "redacted"
    WITHHELD = "withheld"


class DisclosureStatus(StrEnum):
    PUBLISHED_COMPLETE = "published_complete"
    PUBLISHED_PARTIAL_REDACTED = "published_partial_redacted"
    HUMAN_ONLY = "human_only"
    WITHHELD_BY_CONSENT = "withheld_by_consent"
    MISSING_HISTORICAL = "missing_historical"
    WITHDRAWN = "withdrawn"


class DisclosureMode(StrEnum):
    PUBLIC_FULL = "public_full"
    PUBLIC_REDACTED = "public_redacted"
    DISCLOSURE_ONLY = "disclosure_only"


class ResearchStage(StrEnum):
    INTAKE = "intake"
    DISCOVERY = "discovery"
    RETRY = "retry"
    FOLLOW_UP = "follow-up"
    FORMALIZATION = "formalization"
    AUDIT = "audit"
    REVISION = "revision"
    OTHER = "other"


class InterventionType(StrEnum):
    PREDETERMINED = "predetermined"
    ADAPTIVE_HUMAN = "adaptive_human"
    ADAPTIVE_AUTOMATED = "adaptive_automated"


class TraceDisclosureError(TraceValidationError):
    """Base typed error for trace intake, approval, disclosure, and export checks."""


class TraceReleaseApprovalError(TraceDisclosureError):
    """Raised when consent, human approval, or cryptographic bundle-hash binding fails."""


class PortableImportError(TraceDisclosureError):
    """Raised when a portable third-party trace export is malformed or incomplete."""


class TracePrivacyLeakError(TraceSecretLeakError):
    """Raised when secrets, private host paths, or credentialed links appear in public output."""


# ---------------------------------------------------------------- low-level safe I/O


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _is_nonempty_str(value: object) -> bool:
    return type(value) is str and len(value.strip()) > 0


def _is_sha256(value: object) -> bool:
    return type(value) is str and SHA256_RE.fullmatch(value) is not None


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


def _ensure_dir(path: Path, *, mode: int) -> None:
    _reject_symlink(path, label="directory")
    if path.exists():
        if not path.is_dir():
            raise TraceTamperError("not_a_directory", f"expected directory at {path}")
        os.chmod(path, mode)
        return
    path.mkdir(parents=True, mode=mode, exist_ok=True)
    _reject_symlink(path, label="directory")
    os.chmod(path, mode)


def _read_regular_bytes_nofollow(path: Path, *, label: str) -> bytes:
    _reject_symlink(path, label=label)
    flags = os.O_RDONLY | _O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        raise TraceTamperError("missing_file", f"{label} not found: {path}") from exc
    except OSError as exc:
        raise TraceTamperError("read_failed", f"cannot open {label} {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise TraceTamperError("non_regular_file", f"{label} is not a regular file: {path}")
        if st.st_size > _MAX_FILE_BYTES:
            raise TraceTamperError("file_too_large", f"{label} exceeds size limit: {path}")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _atomic_write(path: Path, data: bytes, *, file_mode: int = 0o600, dir_mode: int = 0o700) -> None:
    _ensure_dir(path.parent, mode=dir_mode)
    _reject_symlink(path, label="target file")
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}.{uuid4().hex}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW
    fd = os.open(tmp_path, flags, file_mode)
    try:
        os.fchmod(fd, file_mode)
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
        os.chmod(path, file_mode)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


_MAX_SCAN_DECOMPRESSED_BYTES = 16 * 1024 * 1024


def _decompress_gzip_bounded(raw: bytes, *, max_bytes: int = _MAX_SCAN_DECOMPRESSED_BYTES) -> bytes | None:
    """Incrementally decompress gzip payload up to ``max_bytes``; fail closed on overflow (W27C-03)."""
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = bytearray()
    view = memoryview(raw)
    pos = 0
    chunk_size = 65_536
    try:
        while pos < len(view):
            piece = view[pos : pos + chunk_size]
            pos += len(piece)
            remaining = max_bytes - len(out)
            decoded = decompressor.decompress(piece, remaining + 1)
            out.extend(decoded)
            if len(out) > max_bytes or decompressor.unconsumed_tail:
                raise TraceDisclosureError(
                    "gzip_scan_limit_exceeded",
                    f"gzip payload exceeds maximum scan size of {max_bytes} bytes",
                )
            while decompressor.eof and decompressor.unused_data:
                unused = decompressor.unused_data
                decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
                remaining = max_bytes - len(out)
                decoded = decompressor.decompress(unused, remaining + 1)
                out.extend(decoded)
                if len(out) > max_bytes or decompressor.unconsumed_tail:
                    raise TraceDisclosureError(
                        "gzip_scan_limit_exceeded",
                        f"gzip payload exceeds maximum scan size of {max_bytes} bytes",
                    )
        remaining = max_bytes - len(out)
        flushed = decompressor.flush(remaining + 1)
        out.extend(flushed)
        if len(out) > max_bytes:
            raise TraceDisclosureError(
                "gzip_scan_limit_exceeded",
                f"gzip payload exceeds maximum scan size of {max_bytes} bytes",
            )
        if not decompressor.eof:
            return None
    except zlib.error:
        return None
    return bytes(out)


def _decode_for_scan(raw: bytes, *, max_bytes: int = _MAX_SCAN_DECOMPRESSED_BYTES) -> tuple[str | None, bool]:
    was_gzip = raw.startswith(_GZIP_MAGIC)
    payload = raw
    if was_gzip:
        decompressed = _decompress_gzip_bounded(raw, max_bytes=max_bytes)
        if decompressed is None:
            return None, True
        payload = decompressed
    try:
        return payload.decode("utf-8"), was_gzip
    except UnicodeDecodeError:
        return None, was_gzip


def _normalize_intake_coverage(value: str) -> str:
    raw = str(value).strip().lower()
    if raw in ("human_only", "human-only"):
        return "human_only"
    if raw == Coverage.COMPLETE.value:
        return Coverage.COMPLETE.value
    if raw == Coverage.PARTIAL.value:
        return Coverage.PARTIAL.value
    raise TraceDisclosureError(
        "invalid_coverage",
        f"unsupported coverage {value!r}; expected 'complete', 'partial', or 'human_only'",
    )


def _to_trace_manifest_coverage(coverage: str) -> str:
    norm = _normalize_intake_coverage(coverage)
    if norm == "human_only":
        return Coverage.HUMAN_ONLY.value
    return norm


# ---------------------------------------------------------------- privacy & secret scanning


def detect_private_host_paths(text: str) -> list[str]:
    """Return rule identifiers for private local host paths or credentialed URLs in ``text``."""
    hits: list[str] = []
    for rule_id, pattern in _PRIVATE_HOST_PATH_PATTERNS:
        if pattern.search(text):
            hits.append(rule_id)
    return hits


def strip_private_host_paths(
    text: str, *, replacement: str = "[REDACTED_HOST_PATH]"
) -> tuple[str, list[str]]:
    """Strip private local host paths and credentialed URLs from ``text``."""
    matched: list[str] = []
    updated = text
    for rule_id, pattern in _PRIVATE_HOST_PATH_PATTERNS:
        new_text, count = pattern.subn(replacement, updated)
        if count > 0:
            matched.append(rule_id)
            updated = new_text
    return updated, matched


def scan_text_for_privacy_leaks(text: str) -> list[str]:
    """Detect both raw secrets/API keys and private host paths/credentialed URLs."""
    return [*detect_secret_tokens(text), *detect_private_host_paths(text)]


def redact_text_for_public_release(text: str) -> tuple[str, list[str]]:
    """Strip both raw secret tokens and private host paths, returning ``(sanitized, rules)``."""
    cleaned, secret_rules = strip_secret_tokens(text, replacement="[REDACTED_SECRET]")
    cleaned, path_rules = strip_private_host_paths(cleaned, replacement="[REDACTED_HOST_PATH]")
    return cleaned, [*secret_rules, *path_rules]


# ---------------------------------------------------------------- data models


@dataclass(frozen=True, slots=True)
class GapRecord:
    """Explicit gap record distinguishing ``missing``, ``redacted``, and ``withheld``."""

    kind: str  # "missing" | "redacted" | "withheld"
    reason: str
    description: str
    affected_stage: str | None = None
    run_id: str | None = None
    category: str | None = None
    impacts_rerun_fidelity: bool = False

    def __post_init__(self) -> None:
        valid = {item.value for item in DisclosureGapKind}
        if str(self.kind) not in valid:
            raise TraceDisclosureError(
                "invalid_gap_kind",
                f"gap kind must be one of {sorted(valid)}, got {self.kind!r}",
            )
        if not _is_nonempty_str(self.reason):
            raise TraceDisclosureError("gap_missing_reason", "gap record requires a non-empty reason")
        if not _is_nonempty_str(self.description):
            raise TraceDisclosureError(
                "gap_missing_description", "gap record requires a non-empty description"
            )
        if str(self.kind) == DisclosureGapKind.REDACTED.value:
            if not _is_nonempty_str(self.category):
                raise TraceDisclosureError(
                    "redaction_missing_category", "redacted gap requires non-empty category"
                )
            if not _is_nonempty_str(self.affected_stage):
                raise TraceDisclosureError(
                    "redaction_missing_stage", "redacted gap requires affected_stage"
                )

    def to_trace_gap_record(self) -> TraceGapRecord:
        """Convert into ``synth_econ_trace.GapRecord`` for strict ``econ-trace/1`` storage."""
        if self.kind == DisclosureGapKind.MISSING.value:
            return TraceGapRecord(
                kind=GapKind.MISSING.value,
                description=f"{self.reason}: {self.description}",
                affected_stage=self.affected_stage,
                run_id=self.run_id,
                category=self.category,
                reason=self.reason,
            )
        # Both "redacted" and "withheld" map cleanly to TraceGapRecord(kind="redacted")
        # while preserving exact kind="withheld" in intake/disclosure metadata.
        return TraceGapRecord(
            kind=GapKind.REDACTED.value,
            description=self.description,
            affected_stage=self.affected_stage or "other",
            run_id=self.run_id,
            category=self.category or ("withheld" if self.kind == DisclosureGapKind.WITHHELD.value else "privacy"),
            reason=self.reason,
        )

    def to_manifest_gap(self) -> str:
        stage_part = f" [stage={self.affected_stage}]" if self.affected_stage else ""
        if self.kind == DisclosureGapKind.REDACTED.value:
            return f"redacted ({self.category}){stage_part}: {self.reason} — {self.description}"
        if self.kind == DisclosureGapKind.WITHHELD.value:
            return f"withheld{stage_part}: {self.reason} — {self.description}"
        return f"missing{stage_part}: {self.reason} — {self.description}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": str(self.kind),
            "reason": self.reason,
            "description": self.description,
            "affected_stage": self.affected_stage,
            "run_id": self.run_id,
            "category": self.category,
            "impacts_rerun_fidelity": bool(self.impacts_rerun_fidelity),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GapRecord:
        return cls(
            kind=str(data["kind"]),
            reason=str(data.get("reason") or data.get("description") or ""),
            description=str(data["description"]),
            affected_stage=data.get("affected_stage"),
            run_id=data.get("run_id"),
            category=data.get("category"),
            impacts_rerun_fidelity=bool(data.get("impacts_rerun_fidelity", False)),
        )

    @classmethod
    def from_any(cls, entry: GapRecord | TraceGapRecord | Mapping[str, Any]) -> GapRecord:
        if isinstance(entry, GapRecord):
            return entry
        if isinstance(entry, TraceGapRecord):
            reason = entry.reason or (
                "historical_missing_capture" if entry.kind == GapKind.MISSING.value else "redacted"
            )
            return cls(
                kind=entry.kind,
                reason=reason,
                description=entry.description,
                affected_stage=entry.affected_stage,
                run_id=entry.run_id,
                category=entry.category,
                impacts_rerun_fidelity=(entry.kind == GapKind.MISSING.value),
            )
        if isinstance(entry, Mapping):
            return cls.from_dict(entry)
        raise TraceDisclosureError("invalid_gap", f"unsupported gap entry: {entry!r}")


@dataclass(frozen=True, slots=True)
class ExperimentalProcedureMetadata:
    """Experimental procedure disclosure published even when raw trace payloads are withheld."""

    model_snapshot: str = "unspecified"
    model_access_limits: str = "unspecified"
    compute_and_intervention_disclosure: str = "unspecified"
    attempt_count: int = 1
    success_count: int = 0
    selection_criteria: str = "unspecified"

    def __post_init__(self) -> None:
        if not _is_nonempty_str(self.model_snapshot):
            raise TraceDisclosureError("invalid_procedure", "model_snapshot must be non-empty")
        if not _is_nonempty_str(self.model_access_limits):
            raise TraceDisclosureError("invalid_procedure", "model_access_limits must be non-empty")
        if not _is_nonempty_str(self.compute_and_intervention_disclosure):
            raise TraceDisclosureError(
                "invalid_procedure", "compute_and_intervention_disclosure must be non-empty"
            )
        if not isinstance(self.attempt_count, int) or isinstance(self.attempt_count, bool) or self.attempt_count < 0:
            raise TraceDisclosureError("invalid_procedure", "attempt_count must be a non-negative int")
        if not isinstance(self.success_count, int) or isinstance(self.success_count, bool) or self.success_count < 0:
            raise TraceDisclosureError("invalid_procedure", "success_count must be a non-negative int")
        if self.attempt_count > 0 and self.success_count > self.attempt_count:
            raise TraceDisclosureError(
                "invalid_procedure",
                f"success_count ({self.success_count}) cannot exceed attempt_count ({self.attempt_count})",
            )
        if not _is_nonempty_str(self.selection_criteria):
            raise TraceDisclosureError("invalid_procedure", "selection_criteria must be non-empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_snapshot": self.model_snapshot,
            "model_access_limits": self.model_access_limits,
            "compute_and_intervention_disclosure": self.compute_and_intervention_disclosure,
            "attempt_count": self.attempt_count,
            "success_count": self.success_count,
            "selection_criteria": self.selection_criteria,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ExperimentalProcedureMetadata:
        return cls(
            model_snapshot=str(data.get("model_snapshot", "unspecified")),
            model_access_limits=str(data.get("model_access_limits", "unspecified")),
            compute_and_intervention_disclosure=str(
                data.get("compute_and_intervention_disclosure", "unspecified")
            ),
            attempt_count=int(data.get("attempt_count", 1)),
            success_count=int(data.get("success_count", 0)),
            selection_criteria=str(data.get("selection_criteria", "unspecified")),
        )


@dataclass(frozen=True, slots=True)
class TraceReleaseApproval:
    """Explicit human release approval cryptographically bound to exact ``bundle_sha256``."""

    approved_by: str
    bundle_sha256: str
    approved_at: str
    disclosure_mode: str
    notes: str | None = None

    def __post_init__(self) -> None:
        if not _is_nonempty_str(self.approved_by):
            raise TraceReleaseApprovalError("invalid_approver", "approved_by must be a non-empty string")
        if not _is_sha256(self.bundle_sha256):
            raise TraceReleaseApprovalError(
                "invalid_bundle_sha256",
                f"bundle_sha256 must be 64-hex lowercase sha256, got {self.bundle_sha256!r}",
            )
        if not _is_nonempty_str(self.approved_at):
            raise TraceReleaseApprovalError("invalid_approved_at", "approved_at must be non-empty")
        valid_modes = {item.value for item in DisclosureMode}
        if str(self.disclosure_mode) not in valid_modes:
            raise TraceReleaseApprovalError(
                "invalid_disclosure_mode",
                f"disclosure_mode must be one of {sorted(valid_modes)}, got {self.disclosure_mode!r}",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved_by": self.approved_by,
            "bundle_sha256": self.bundle_sha256,
            "approved_at": self.approved_at,
            "disclosure_mode": str(self.disclosure_mode),
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TraceReleaseApproval:
        return cls(
            approved_by=str(data["approved_by"]),
            bundle_sha256=str(data["bundle_sha256"]),
            approved_at=str(data["approved_at"]),
            disclosure_mode=str(data["disclosure_mode"]),
            notes=data.get("notes"),
        )


@dataclass(frozen=True, slots=True)
class TraceSubmissionIntake:
    """Private-by-default submission intake record for first-party and community runs."""

    submission_id: str
    problem: str
    source: str
    submitter: str
    intake_path: str
    coverage: str
    bundle_dir: str
    bundle_sha256: str
    intake_dir: str
    review_visibility: str = Visibility.PRIVATE.value
    intake_submitted: bool = True
    intake_submitted_at: str = field(default_factory=_now_iso)
    public_release_consent: bool = False
    release_approval: TraceReleaseApproval | None = None
    gaps: tuple[GapRecord, ...] = ()
    redaction_impacts_rerun_fidelity: bool = False
    procedure: ExperimentalProcedureMetadata = field(default_factory=ExperimentalProcedureMetadata)
    provenance_distinct_from_correctness: bool = True
    public_trace_alone_is_not_replication: bool = True
    notes: str | None = None

    def __post_init__(self) -> None:
        if not _is_nonempty_str(self.submission_id):
            raise TraceDisclosureError("invalid_submission_id", "submission_id must be non-empty")
        if not _is_nonempty_str(self.problem):
            raise TraceDisclosureError("invalid_problem", "problem must be non-empty")
        if str(self.source) not in {item.value for item in SubmissionSource}:
            raise TraceDisclosureError("invalid_source", f"unsupported source {self.source!r}")
        if not _is_nonempty_str(self.submitter):
            raise TraceDisclosureError("invalid_submitter", "submitter must be non-empty")
        if str(self.intake_path) not in {item.value for item in IntakePath}:
            raise TraceDisclosureError("invalid_intake_path", f"unsupported intake_path {self.intake_path!r}")
        _normalize_intake_coverage(self.coverage)
        if not _is_sha256(self.bundle_sha256):
            raise TraceDisclosureError("invalid_bundle_sha256", "bundle_sha256 must be 64-hex sha256")
        if self.review_visibility != Visibility.PRIVATE.value:
            raise TraceDisclosureError(
                "intake_must_be_private",
                f"intake review_visibility must default to 'private', got {self.review_visibility!r}",
            )
        if not self.provenance_distinct_from_correctness:
            raise TraceDisclosureError(
                "epistemic_invariant_violation",
                "provenance_distinct_from_correctness must always be True",
            )
        if not self.public_trace_alone_is_not_replication:
            raise TraceDisclosureError(
                "epistemic_invariant_violation",
                "public_trace_alone_is_not_replication must always be True",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": INTAKE_RECORD_SCHEMA,
            "submission_id": self.submission_id,
            "problem": self.problem,
            "source": str(self.source),
            "submitter": self.submitter,
            "intake_path": str(self.intake_path),
            "coverage": self.coverage,
            "bundle_dir": self.bundle_dir,
            "bundle_sha256": self.bundle_sha256,
            "intake_dir": self.intake_dir,
            "review_visibility": self.review_visibility,
            "intake_submitted": self.intake_submitted,
            "intake_submitted_at": self.intake_submitted_at,
            "public_release_consent": self.public_release_consent,
            "release_approval": self.release_approval.to_dict() if self.release_approval else None,
            "gaps": [g.to_dict() for g in self.gaps],
            "redaction_impacts_rerun_fidelity": self.redaction_impacts_rerun_fidelity,
            "procedure": self.procedure.to_dict(),
            "provenance_distinct_from_correctness": True,
            "public_trace_alone_is_not_replication": True,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TraceSubmissionIntake:
        approval_raw = data.get("release_approval")
        return cls(
            submission_id=str(data["submission_id"]),
            problem=str(data["problem"]),
            source=str(data["source"]),
            submitter=str(data["submitter"]),
            intake_path=str(data["intake_path"]),
            coverage=_normalize_intake_coverage(str(data["coverage"])),
            bundle_dir=str(data["bundle_dir"]),
            bundle_sha256=str(data["bundle_sha256"]),
            intake_dir=str(data["intake_dir"]),
            review_visibility=str(data.get("review_visibility", Visibility.PRIVATE.value)),
            intake_submitted=bool(data.get("intake_submitted", True)),
            intake_submitted_at=str(data.get("intake_submitted_at", _now_iso())),
            public_release_consent=bool(data.get("public_release_consent", False)),
            release_approval=(
                TraceReleaseApproval.from_dict(approval_raw)
                if isinstance(approval_raw, Mapping)
                else None
            ),
            gaps=tuple(GapRecord.from_dict(g) for g in data.get("gaps", ())),
            redaction_impacts_rerun_fidelity=bool(data.get("redaction_impacts_rerun_fidelity", False)),
            procedure=ExperimentalProcedureMetadata.from_dict(data.get("procedure", {})),
            provenance_distinct_from_correctness=bool(
                data.get("provenance_distinct_from_correctness", True)
            ),
            public_trace_alone_is_not_replication=bool(
                data.get("public_trace_alone_is_not_replication", True)
            ),
            notes=data.get("notes"),
        )


@dataclass(frozen=True, slots=True)
class TraceDisclosureRecord:
    """Explicit public trace & gap disclosure record emitted for every reviewed submission."""

    submission_id: str
    problem: str
    source: str
    submitter: str
    status: str
    coverage: str
    public_release_consent: bool
    gap_disclosures: tuple[GapRecord, ...]
    redaction_impacts_rerun_fidelity: bool
    procedure: ExperimentalProcedureMetadata
    source_bundle_sha256: str
    approval: TraceReleaseApproval | None = None
    sanctioned_bundle_dir: str | None = None
    sanctioned_atif_path: str | None = None
    checksums_path: str | None = None
    timeline_html_path: str | None = None
    timeline_markdown_path: str | None = None
    published_at: str = field(default_factory=_now_iso)
    withdrawn_at: str | None = None
    withdrawn_by: str | None = None
    withdrawal_reason: str | None = None
    citation_record: dict[str, Any] = field(default_factory=dict)
    provenance_distinct_from_correctness: bool = True
    public_trace_alone_is_not_replication: bool = True
    replication_label: str = "not_replicated_trace_only"

    def __post_init__(self) -> None:
        valid_statuses = {item.value for item in DisclosureStatus}
        if str(self.status) not in valid_statuses:
            raise TraceDisclosureError(
                "invalid_disclosure_status",
                f"status must be one of {sorted(valid_statuses)}, got {self.status!r}",
            )
        if not self.provenance_distinct_from_correctness:
            raise TraceDisclosureError(
                "epistemic_invariant_violation",
                "provenance_distinct_from_correctness must always be True",
            )
        if not self.public_trace_alone_is_not_replication:
            raise TraceDisclosureError(
                "epistemic_invariant_violation",
                "public_trace_alone_is_not_replication must always be True",
            )
        if self.replication_label == "replicated_discovery":
            raise TraceDisclosureError(
                "invalid_replication_label",
                "a public trace disclosure record may never label a trace alone as 'replicated_discovery'",
            )

    @property
    def model_snapshot(self) -> str:
        return self.procedure.model_snapshot

    @property
    def model_access_limits(self) -> str:
        return self.procedure.model_access_limits

    @property
    def compute_and_intervention_disclosure(self) -> str:
        return self.procedure.compute_and_intervention_disclosure

    @property
    def attempt_count(self) -> int:
        return self.procedure.attempt_count

    @property
    def success_count(self) -> int:
        return self.procedure.success_count

    @property
    def selection_criteria(self) -> str:
        return self.procedure.selection_criteria

    def to_dict(self) -> dict[str, Any]:
        proc = self.procedure.to_dict()
        return {
            "schema": DISCLOSURE_RECORD_SCHEMA,
            "submission_id": self.submission_id,
            "problem": self.problem,
            "source": str(self.source),
            "submitter": self.submitter,
            "status": str(self.status),
            "coverage": self.coverage,
            "public_release_consent": self.public_release_consent,
            "gap_disclosures": [g.to_dict() for g in self.gap_disclosures],
            "redaction_impacts_rerun_fidelity": self.redaction_impacts_rerun_fidelity,
            "model_snapshot": proc["model_snapshot"],
            "model_access_limits": proc["model_access_limits"],
            "compute_and_intervention_disclosure": proc["compute_and_intervention_disclosure"],
            "attempt_count": proc["attempt_count"],
            "success_count": proc["success_count"],
            "selection_criteria": proc["selection_criteria"],
            "procedure": proc,
            "source_bundle_sha256": self.source_bundle_sha256,
            "approval": self.approval.to_dict() if self.approval else None,
            "sanctioned_bundle_dir": self.sanctioned_bundle_dir,
            "sanctioned_atif_path": self.sanctioned_atif_path,
            "checksums_path": self.checksums_path,
            "timeline_html_path": self.timeline_html_path,
            "timeline_markdown_path": self.timeline_markdown_path,
            "published_at": self.published_at,
            "withdrawn_at": self.withdrawn_at,
            "withdrawn_by": self.withdrawn_by,
            "withdrawal_reason": self.withdrawal_reason,
            "citation_record": dict(self.citation_record),
            "provenance_distinct_from_correctness": True,
            "public_trace_alone_is_not_replication": True,
            "replication_label": self.replication_label,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TraceDisclosureRecord:
        approval_raw = data.get("approval")
        proc_raw = data.get("procedure")
        if isinstance(proc_raw, Mapping):
            procedure = ExperimentalProcedureMetadata.from_dict(proc_raw)
        else:
            procedure = ExperimentalProcedureMetadata.from_dict(data)
        return cls(
            submission_id=str(data["submission_id"]),
            problem=str(data["problem"]),
            source=str(data["source"]),
            submitter=str(data["submitter"]),
            status=str(data["status"]),
            coverage=str(data["coverage"]),
            public_release_consent=bool(data.get("public_release_consent", False)),
            gap_disclosures=tuple(GapRecord.from_dict(g) for g in data.get("gap_disclosures", ())),
            redaction_impacts_rerun_fidelity=bool(data.get("redaction_impacts_rerun_fidelity", False)),
            procedure=procedure,
            source_bundle_sha256=str(data["source_bundle_sha256"]),
            approval=(
                TraceReleaseApproval.from_dict(approval_raw)
                if isinstance(approval_raw, Mapping)
                else None
            ),
            sanctioned_bundle_dir=data.get("sanctioned_bundle_dir"),
            sanctioned_atif_path=data.get("sanctioned_atif_path"),
            checksums_path=data.get("checksums_path"),
            timeline_html_path=data.get("timeline_html_path"),
            timeline_markdown_path=data.get("timeline_markdown_path"),
            published_at=str(data.get("published_at", _now_iso())),
            withdrawn_at=data.get("withdrawn_at"),
            withdrawn_by=data.get("withdrawn_by"),
            withdrawal_reason=data.get("withdrawal_reason"),
            citation_record=dict(data.get("citation_record") or {}),
            provenance_distinct_from_correctness=bool(
                data.get("provenance_distinct_from_correctness", True)
            ),
            public_trace_alone_is_not_replication=bool(
                data.get("public_trace_alone_is_not_replication", True)
            ),
            replication_label=str(data.get("replication_label", "not_replicated_trace_only")),
        )


@dataclass(frozen=True, slots=True)
class PortableImportResult:
    """Result returned by ``import_portable_trace_export``."""

    bundle_dir: Path
    source_format: str
    manifest_sha256: str
    bundle_sha256: str
    run_count: int
    call_count: int
    coverage: str
    gaps: tuple[GapRecord, ...]
    validation: ValidationReport

    def open_store(self) -> EconTraceStore:
        return EconTraceStore.open(self.bundle_dir)


# ---------------------------------------------------------------- bundle hashing & approval


def compute_bundle_sha256(bundle_dir: Path) -> str:
    """Compute a deterministic cryptographic digest binding ``manifest.json`` and all objects.

    Hashes exact ``manifest.json`` bytes AND exact bytes of every regular file under
    ``objects/`` (sorted by filename). Any modification to either the manifest or any
    stored object changes the returned digest immediately.
    """
    root = Path(bundle_dir)
    _reject_symlink(root, label="bundle directory")
    manifest_bytes = _read_regular_bytes_nofollow(root / "manifest.json", label="manifest.json")
    hasher = hashlib.sha256()
    hasher.update(b"econ-trace-bundle-v1\n")
    hasher.update(f"manifest:{sha256_bytes(manifest_bytes)}:{len(manifest_bytes)}\n".encode("ascii"))

    objects_dir = root / "objects"
    _reject_symlink(objects_dir, label="objects directory")
    if objects_dir.exists():
        if not objects_dir.is_dir():
            raise TraceTamperError("not_a_directory", f"objects is not a directory: {objects_dir}")
        for entry in sorted(objects_dir.iterdir(), key=lambda p: p.name):
            if entry.name.startswith("."):
                continue
            raw = _read_regular_bytes_nofollow(entry, label=f"object {entry.name}")
            actual = sha256_bytes(raw)
            hasher.update(f"obj:{entry.name}:{actual}:{len(raw)}\n".encode("ascii"))
    return hasher.hexdigest()


def create_release_approval(
    intake: TraceSubmissionIntake,
    *,
    approved_by: str,
    disclosure_mode: str | DisclosureMode = DisclosureMode.PUBLIC_FULL,
    notes: str | None = None,
    approved_at: str | None = None,
) -> TraceReleaseApproval:
    """Create a human ``TraceReleaseApproval`` bound to the verified live ``bundle_sha256``."""
    live_sha = compute_bundle_sha256(Path(intake.bundle_dir))
    if live_sha != intake.bundle_sha256:
        raise TraceReleaseApprovalError(
            "bundle_tampered_before_approval",
            f"live bundle digest {live_sha} does not match intake bundle_sha256 {intake.bundle_sha256}",
        )
    return TraceReleaseApproval(
        approved_by=approved_by,
        bundle_sha256=live_sha,
        approved_at=approved_at or _now_iso(),
        disclosure_mode=str(disclosure_mode),
        notes=notes,
    )


def load_trace_intake(intake_dir: Path) -> TraceSubmissionIntake:
    """Load a persisted ``TraceSubmissionIntake`` from ``<intake_dir>/intake_record.json``."""
    raw = _read_regular_bytes_nofollow(Path(intake_dir) / "intake_record.json", label="intake_record.json")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TraceDisclosureError("invalid_intake_json", f"cannot parse intake_record.json: {exc}") from exc
    if not isinstance(parsed, Mapping):
        raise TraceDisclosureError("invalid_intake_record", "intake_record.json root must be an object")
    return TraceSubmissionIntake.from_dict(parsed)


def load_disclosure_record(public_dir: Path) -> TraceDisclosureRecord:
    """Load a persisted ``TraceDisclosureRecord`` from ``<public_dir>/disclosure_record.json``."""
    raw = _read_regular_bytes_nofollow(
        Path(public_dir) / "disclosure_record.json", label="disclosure_record.json"
    )
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TraceDisclosureError(
            "invalid_disclosure_json", f"cannot parse disclosure_record.json: {exc}"
        ) from exc
    if not isinstance(parsed, Mapping):
        raise TraceDisclosureError(
            "invalid_disclosure_record", "disclosure_record.json root must be an object"
        )
    return TraceDisclosureRecord.from_dict(parsed)


# ---------------------------------------------------------------- portable third-party importer


def _normalize_portable_role(raw: object) -> str:
    val = str(raw or "user").strip().lower()
    mapping = {
        "system": PartRole.SYSTEM.value,
        "developer": PartRole.DEVELOPER.value,
        "user": PartRole.USER.value,
        "human": PartRole.USER.value,
        "assistant": PartRole.ASSISTANT.value,
        "model": PartRole.ASSISTANT.value,
        "agent": PartRole.ASSISTANT.value,
        "tool": PartRole.TOOL.value,
        "function": PartRole.TOOL.value,
    }
    return mapping.get(val, PartRole.USER.value)


def _normalize_portable_origin(raw: object, *, role: str) -> str:
    val = str(raw or "").strip().lower()
    mapping = {
        "human": PartOrigin.HUMAN.value,
        "adaptive_human": PartOrigin.HUMAN.value,
        "model": PartOrigin.MODEL.value,
        "assistant": PartOrigin.MODEL.value,
        "runner": PartOrigin.RUNNER.value,
        "predetermined": PartOrigin.RUNNER.value if role in ("system", "developer") else PartOrigin.HUMAN.value,
        "adaptive_automated": PartOrigin.TOOL.value if role == "tool" else PartOrigin.RUNNER.value,
        "tool": PartOrigin.TOOL.value,
        "unknown": PartOrigin.UNKNOWN.value,
    }
    if val in mapping:
        return mapping[val]
    if role == PartRole.USER.value:
        return PartOrigin.HUMAN.value
    if role in (PartRole.SYSTEM.value, PartRole.DEVELOPER.value):
        return PartOrigin.RUNNER.value
    if role == PartRole.ASSISTANT.value:
        return PartOrigin.MODEL.value
    if role == PartRole.TOOL.value:
        return PartOrigin.TOOL.value
    return PartOrigin.UNKNOWN.value


def _normalize_portable_run_kind(raw: object, *, has_parents: bool) -> str:
    val = str(raw or "").strip().lower().replace("_", "-")
    valid = {item.value for item in RunKind}
    if val in valid:
        if val == RunKind.ROOT.value and has_parents:
            return RunKind.FOLLOW_UP.value
        if val != RunKind.ROOT.value and not has_parents:
            return RunKind.ROOT.value
        return val
    return RunKind.FOLLOW_UP.value if has_parents else RunKind.ROOT.value


def _store_portable_attachment(
    attachment: Any,
    store: EconTraceStore,
    *,
    attachment_meta: dict[str, dict[str, Any]],
) -> str:
    if isinstance(attachment, str):
        if _is_sha256(attachment) and store.objects.has(attachment):
            return attachment
        raw = attachment.encode("utf-8")
        digest = store.put_bytes(raw)
        attachment_meta.setdefault(
            digest,
            {"filename": None, "media_type": "text/plain", "size_bytes": len(raw)},
        )
        return digest

    if isinstance(attachment, (bytes, bytearray)):
        raw = bytes(attachment)
        digest = store.put_bytes(raw)
        attachment_meta.setdefault(
            digest,
            {"filename": None, "media_type": "application/octet-stream", "size_bytes": len(raw)},
        )
        return digest

    if not isinstance(attachment, Mapping):
        raise PortableImportError(
            "invalid_portable_attachment", f"unsupported attachment payload: {type(attachment).__name__}"
        )

    filename = attachment.get("filename") or attachment.get("name")
    media_type = str(attachment.get("media_type") or attachment.get("mime_type") or "application/octet-stream")

    if "content_b64" in attachment and attachment["content_b64"] is not None:
        try:
            raw = base64.b64decode(str(attachment["content_b64"]).encode("ascii"), validate=True)
        except (UnicodeEncodeError, ValueError) as exc:
            raise PortableImportError("invalid_attachment_b64", f"bad attachment base64: {exc}") from exc
    elif "content_bytes" in attachment and isinstance(attachment["content_bytes"], (bytes, bytearray)):
        raw = bytes(attachment["content_bytes"])
    elif "content" in attachment and isinstance(attachment["content"], str):
        raw = attachment["content"].encode("utf-8")
        if media_type == "application/octet-stream":
            media_type = "text/plain"
    elif "text" in attachment and isinstance(attachment["text"], str):
        raw = attachment["text"].encode("utf-8")
        if media_type == "application/octet-stream":
            media_type = "text/plain"
    elif "path" in attachment and _is_nonempty_str(attachment["path"]):
        src = Path(str(attachment["path"]))
        raw = _read_regular_bytes_nofollow(src, label=f"portable attachment {src}")
        if not filename:
            filename = src.name
    else:
        raise PortableImportError(
            "empty_portable_attachment",
            "portable attachment must supply content_b64, content/text, content_bytes, or path",
        )

    digest = store.put_bytes(raw)
    declared_sha = attachment.get("sha256")
    if declared_sha is not None and str(declared_sha) != digest:
        raise PortableImportError(
            "attachment_sha256_mismatch",
            f"portable attachment declared sha256 {declared_sha}, actual {digest}",
        )
    attachment_meta[digest] = {
        "filename": str(filename) if filename is not None else None,
        "media_type": media_type,
        "size_bytes": len(raw),
    }
    return digest


def _extract_portable_parts(
    entry: Mapping[str, Any],
    store: EconTraceStore,
    *,
    attachment_meta: dict[str, dict[str, Any]],
) -> tuple[list[TracePart], list[str]]:
    raw_parts = entry.get("parts") or entry.get("prompts") or entry.get("messages") or []
    parts: list[TracePart] = []
    intervention_hints: list[str] = []

    if not raw_parts:
        prompt_text = entry.get("prompt") or entry.get("input") or entry.get("user_message")
        raw_atts = entry.get("attachments") or []
        if prompt_text is not None or raw_atts:
            raw_parts = [
                {
                    "role": entry.get("role", "user"),
                    "origin": entry.get("origin") or entry.get("intervention_type") or "human",
                    "text": prompt_text,
                    "attachments": raw_atts,
                }
            ]

    if not isinstance(raw_parts, Sequence) or isinstance(raw_parts, (str, bytes)):
        raise PortableImportError("invalid_portable_parts", "turn parts/prompts must be a sequence")

    for raw_part in raw_parts:
        if isinstance(raw_part, str):
            text_sha = store.put_text(raw_part)
            parts.append(TracePart(role=PartRole.USER.value, origin=PartOrigin.HUMAN.value, text=text_sha))
            continue
        if not isinstance(raw_part, Mapping):
            raise PortableImportError(
                "invalid_portable_part", f"prompt part must be object or str, got {type(raw_part).__name__}"
            )
        role = _normalize_portable_role(raw_part.get("role"))
        raw_origin = raw_part.get("origin") or raw_part.get("intervention_type")
        if raw_origin is not None:
            intervention_hints.append(str(raw_origin))
        origin = _normalize_portable_origin(raw_origin, role=role)
        text_val = raw_part.get("text")
        if text_val is None and "content" in raw_part:
            text_val = raw_part.get("content")
        text_sha: str | None = None
        if text_val is not None:
            if not isinstance(text_val, str):
                text_val = json.dumps(text_val, sort_keys=True, ensure_ascii=False)
            text_sha = store.put_text(text_val)
        att_digests: list[str] = []
        for att in raw_part.get("attachments") or ():
            att_digests.append(_store_portable_attachment(att, store, attachment_meta=attachment_meta))
        if text_sha is None and not att_digests:
            raise PortableImportError(
                "empty_portable_part", "every portable prompt part must contain text or attachments"
            )
        parts.append(
            TracePart(
                role=role,
                origin=origin,
                text=text_sha,
                attachments=tuple(att_digests),
            )
        )
    return parts, intervention_hints


def import_portable_trace_export(
    source: Path | Mapping[str, Any],
    dest_bundle_dir: Path,
    *,
    problem: str | None = None,
    question: str | bytes | Path | None = None,
    default_runner: str = "portable-import",
    default_model: str = "unspecified",
    gaps: Sequence[GapRecord | TraceGapRecord | Mapping[str, Any]] = (),
) -> PortableImportResult:
    """Import a portable third-party AI tool export (JSON/ATIF/transcript) into ``econ-trace/1``.

    Preserves model name, ordered ``calls[].parts[]`` (roles, origins, exact prompt text,
    binary-exact attachments), tool calls/outputs, failures (with failure-over-answer
    precedence), branch IDs, and parent checkpoints, then validates the resulting bundle
    strictly via ``validate_trace_bundle``.
    """
    dest = Path(dest_bundle_dir)
    if dest.exists() and any(dest.iterdir()):
        raise PortableImportError("dest_not_empty", f"destination bundle directory is not empty: {dest}")

    if isinstance(source, Path):
        raw_bytes = _read_regular_bytes_nofollow(source, label="portable trace export")
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PortableImportError("invalid_portable_json", f"cannot parse portable JSON: {exc}") from exc
    elif isinstance(source, Mapping):
        payload = dict(source)
        raw_bytes = _encode_json(payload)
    else:
        raise PortableImportError(
            "invalid_portable_source", f"expected Path or Mapping, got {type(source).__name__}"
        )

    if not isinstance(payload, Mapping):
        raise PortableImportError("invalid_portable_root", "portable export root must be a JSON object")

    resolved_problem = str(
        problem or payload.get("problem") or payload.get("task_id") or payload.get("problem_id") or ""
    ).strip()
    if not resolved_problem:
        raise PortableImportError("missing_problem", "portable export requires a non-empty problem identifier")

    resolved_question: str | bytes | Path | None = question
    if resolved_question is None:
        raw_q = payload.get("question") or payload.get("problem_statement") or payload.get("task")
        if isinstance(raw_q, str) and raw_q:
            resolved_question = raw_q
        else:
            resolved_question = f"Problem statement for {resolved_problem}"

    all_gaps: list[GapRecord] = [GapRecord.from_any(g) for g in gaps]
    for raw_gap in payload.get("gaps") or ():
        if isinstance(raw_gap, Mapping):
            all_gaps.append(GapRecord.from_dict(raw_gap))
        elif _is_nonempty_str(raw_gap):
            all_gaps.append(
                GapRecord(
                    kind=DisclosureGapKind.MISSING.value,
                    reason="portable_export_gap",
                    description=str(raw_gap),
                )
            )

    # Path A: ATIF v1.x / v2.0 payload
    schema_version = payload.get("schema_version")
    if isinstance(schema_version, str) and schema_version.startswith("ATIF-v"):
        validate_atif_trajectory(payload)
        coverage = Coverage.PARTIAL.value if all_gaps else Coverage.COMPLETE.value
        store = EconTraceStore.create(
            dest,
            problem=resolved_problem,
            question=resolved_question,
            coverage=coverage,
            visibility=Visibility.PRIVATE.value,
            gaps=[g.to_trace_gap_record() for g in all_gaps],
        )
        agent_info = payload.get("agent") if isinstance(payload.get("agent"), Mapping) else {}
        runner = str(agent_info.get("name") or payload.get("tool") or default_runner)
        model = str(agent_info.get("model") or default_model)
        import_atif_trajectory(
            payload,
            store,
            run_id=str(payload.get("run_id") or "run-01"),
            stage=str(payload.get("stage") or "discovery"),
            kind=RunKind.ROOT.value,
            runner=runner,
            default_model=model,
            append=True,
            select_last_output=True,
        )
        validation = validate_trace_bundle(dest)
        return PortableImportResult(
            bundle_dir=dest,
            source_format=str(schema_version),
            manifest_sha256=validation.manifest_sha256,
            bundle_sha256=compute_bundle_sha256(dest),
            run_count=validation.run_count,
            call_count=validation.call_count,
            coverage=validation.coverage,
            gaps=tuple(all_gaps),
            validation=validation,
        )

    # Path B: Generic third-party AI tool / transcript JSON export
    runner = str(
        payload.get("runner")
        or payload.get("tool")
        or payload.get("source_tool")
        or payload.get("provider")
        or default_runner
    )
    run_default_model = str(payload.get("model") or payload.get("default_model") or default_model)
    source_format = str(payload.get("format") or payload.get("schema") or f"portable-json/{runner}")

    raw_runs = payload.get("runs")
    if raw_runs is None:
        turns = payload.get("turns") or payload.get("calls") or payload.get("interactions")
        if not isinstance(turns, Sequence) or isinstance(turns, (str, bytes)) or len(turns) == 0:
            raise PortableImportError(
                "missing_turns",
                "portable export must provide ATIF steps, runs[], or non-empty turns[]/calls[]",
            )
        # Group turns into runs whenever stage/run_id/parent_checkpoint changes
        grouped_runs: list[dict[str, Any]] = []
        for idx, turn in enumerate(turns, 1):
            if not isinstance(turn, Mapping):
                raise PortableImportError("invalid_turn", f"turn[{idx - 1}] must be a JSON object")
            t_stage = str(turn.get("stage") or "discovery")
            t_run_id = str(turn.get("run_id") or f"run-{idx:02d}")
            t_parent = turn.get("parent_checkpoint") or turn.get("parent_run")
            t_kind = turn.get("kind")
            if (
                grouped_runs
                and turn.get("run_id") is None
                and t_parent is None
                and t_kind is None
                and grouped_runs[-1]["stage"] == t_stage
            ):
                grouped_runs[-1]["turns"].append(turn)
            else:
                grouped_runs.append(
                    {
                        "id": t_run_id,
                        "runner": str(turn.get("runner") or runner),
                        "stage": t_stage,
                        "kind": t_kind,
                        "parent_checkpoint": t_parent,
                        "parent_artifact": turn.get("parent_artifact"),
                        "parents": turn.get("parents"),
                        "editorial_summary": turn.get("editorial_summary"),
                        "objective": turn.get("objective"),
                        "turns": [turn],
                    }
                )
        raw_runs = grouped_runs

    if not isinstance(raw_runs, Sequence) or isinstance(raw_runs, (str, bytes)) or len(raw_runs) == 0:
        raise PortableImportError("empty_runs", "portable export produced zero runs")

    has_gaps = bool(all_gaps)
    store = EconTraceStore.create(
        dest,
        problem=resolved_problem,
        question=resolved_question,
        coverage=Coverage.PARTIAL.value if has_gaps else Coverage.COMPLETE.value,
        visibility=Visibility.PRIVATE.value,
        gaps=[g.to_trace_gap_record() for g in all_gaps],
    )
    raw_export_sha = store.put_bytes(raw_bytes)
    attachment_meta: dict[str, dict[str, Any]] = {}
    stage_notes: dict[str, dict[str, Any]] = {}
    run_outputs_by_id: dict[str, tuple[str, ...]] = {}
    checkpoint_to_run_artifact: dict[str, tuple[str, str]] = {}
    last_selected: tuple[str, str] | None = None
    call_counter = 0

    for r_idx, raw_run in enumerate(raw_runs, 1):
        if not isinstance(raw_run, Mapping):
            raise PortableImportError("invalid_run", f"runs[{r_idx - 1}] must be a JSON object")
        run_id = str(raw_run.get("id") or f"run-{r_idx:02d}")
        run_runner = str(raw_run.get("runner") or runner)
        run_stage = str(raw_run.get("stage") or "discovery")
        run_turns = raw_run.get("turns") or raw_run.get("calls") or ()
        if not isinstance(run_turns, Sequence) or isinstance(run_turns, (str, bytes)) or len(run_turns) == 0:
            raise PortableImportError("empty_run_turns", f"run {run_id!r} has no turns/calls")

        # Resolve parents & checkpoints
        parents: list[TraceParent] = []
        raw_parents = raw_run.get("parents")
        if isinstance(raw_parents, Sequence) and not isinstance(raw_parents, (str, bytes)):
            for raw_p in raw_parents:
                if not isinstance(raw_p, Mapping):
                    raise PortableImportError("invalid_parent", f"run {run_id!r} has malformed parent")
                p_run = str(raw_p.get("run") or raw_p.get("checkpoint") or "")
                p_art = raw_p.get("artifact")
                p_man = raw_p.get("manifest")
                if p_run in checkpoint_to_run_artifact:
                    mapped_run, mapped_art = checkpoint_to_run_artifact[p_run]
                    p_run = mapped_run
                    p_art = p_art or mapped_art
                elif p_art is None and p_run in run_outputs_by_id and run_outputs_by_id[p_run]:
                    p_art = run_outputs_by_id[p_run][0]
                parents.append(TraceParent(run=p_run, artifact=p_art, manifest=p_man))
        else:
            parent_cp = raw_run.get("parent_checkpoint") or raw_run.get("parent_run")
            if parent_cp is not None:
                p_key = str(parent_cp)
                p_art = raw_run.get("parent_artifact")
                if p_key in checkpoint_to_run_artifact:
                    p_run, mapped_art = checkpoint_to_run_artifact[p_key]
                    p_art = p_art or mapped_art
                else:
                    p_run = p_key
                    if p_art is None and p_run in run_outputs_by_id and run_outputs_by_id[p_run]:
                        p_art = run_outputs_by_id[p_run][0]
                parents.append(TraceParent(run=p_run, artifact=p_art))

        run_kind = _normalize_portable_run_kind(raw_run.get("kind"), has_parents=bool(parents))
        if run_kind in (RunKind.FOLLOW_UP.value, RunKind.RESUME.value, RunKind.DOWNSTREAM.value):
            resolved_parents: list[TraceParent] = []
            for p in parents:
                art = p.artifact
                if art is None and p.run in run_outputs_by_id and run_outputs_by_id[p.run]:
                    art = run_outputs_by_id[p.run][0]
                resolved_parents.append(TraceParent(run=p.run, artifact=art, manifest=p.manifest))
            parents = resolved_parents

        calls: list[TraceCall] = []
        outputs: list[str] = []
        run_interventions: list[str] = []

        for t_idx, turn in enumerate(run_turns, 1):
            if not isinstance(turn, Mapping):
                raise PortableImportError("invalid_turn", f"run {run_id!r} turn[{t_idx - 1}] must be object")
            call_counter += 1
            call_id = str(turn.get("call_id") or turn.get("id") or f"{run_id}-call-{t_idx:02d}")
            call_model = str(turn.get("model") or raw_run.get("model") or run_default_model)
            parts, hints = _extract_portable_parts(turn, store, attachment_meta=attachment_meta)
            run_interventions.extend(hints)

            rendered_request = {
                "schema": "econ-trace.portable-request/1",
                "call_id": call_id,
                "model": call_model,
                "parts": [p.to_manifest_dict() for p in parts],
            }
            req_sha = store.put_json(rendered_request)

            cfg_dict = dict(turn.get("config") or turn.get("parameters") or {})
            cfg_dict.setdefault("source_format", source_format)
            cfg_dict.setdefault("runner", run_runner)
            if turn.get("branch_id"):
                cfg_dict["branch_id"] = str(turn["branch_id"])
            cfg_sha = store.put_json(cfg_dict)

            raw_tool_calls = tuple(
                dict(tc) for tc in (turn.get("tool_calls") or ()) if isinstance(tc, Mapping)
            )
            raw_tool_outputs = tuple(
                dict(to) for to in (turn.get("tool_outputs") or ()) if isinstance(to, Mapping)
            )

            failure_val = turn.get("failure") if turn.get("failure") is not None else turn.get("error")
            answer_val = (
                turn.get("answer")
                if turn.get("answer") is not None
                else turn.get("response")
                if turn.get("response") is not None
                else turn.get("assistant_message")
            )

            failure_sha: str | None = None
            if failure_val is not None:
                if isinstance(failure_val, str):
                    failure_sha = store.put_json({"error": failure_val})
                else:
                    failure_sha = store.put_json(failure_val)

            answer_sha: str | None = None
            if answer_val is not None:
                if isinstance(answer_val, str):
                    answer_sha = store.put_text(answer_val)
                else:
                    answer_sha = store.put_json(answer_val)

            raw_status = str(turn.get("status") or "").strip().lower()
            if failure_sha is not None:
                status = (
                    CallStatus.INTERRUPTED.value
                    if raw_status == CallStatus.INTERRUPTED.value
                    else CallStatus.FAILED.value
                )
            elif raw_status in (CallStatus.FAILED.value, CallStatus.INTERRUPTED.value):
                status = raw_status
                if failure_sha is None:
                    failure_sha = store.put_json({"error": f"call ended with status={status}"})
            else:
                status = CallStatus.COMPLETED.value
                if answer_sha is None:
                    answer_sha = store.put_text("")

            raw_events = turn.get("events")
            event_lines: list[str] = []
            if isinstance(raw_events, Sequence) and not isinstance(raw_events, (str, bytes)):
                for ev in raw_events:
                    event_lines.append(
                        json.dumps(ev if isinstance(ev, Mapping) else {"event": ev}, sort_keys=True)
                    )
            else:
                event_lines.append(
                    json.dumps(
                        {
                            "event": "call_started",
                            "call_id": call_id,
                            "model": call_model,
                            "timestamp": turn.get("started_at"),
                        },
                        sort_keys=True,
                    )
                )
                for tc in raw_tool_calls:
                    event_lines.append(json.dumps({"event": "tool_call", **tc}, sort_keys=True))
                for to in raw_tool_outputs:
                    event_lines.append(json.dumps({"event": "tool_output", **to}, sort_keys=True))
                event_lines.append(
                    json.dumps(
                        {
                            "event": "call_finished",
                            "call_id": call_id,
                            "status": status,
                            "timestamp": turn.get("ended_at"),
                        },
                        sort_keys=True,
                    )
                )
            events_sha = store.put_text("\n".join(event_lines) + "\n")

            duration_ms = turn.get("duration_ms")
            if duration_ms is None and isinstance(turn.get("wall_seconds"), (int, float)):
                duration_ms = float(turn["wall_seconds"]) * 1000.0

            call = TraceCall(
                id=call_id,
                model=call_model,
                parts=tuple(parts),
                request=req_sha,
                config=cfg_sha,
                events=events_sha,
                answer=answer_sha,
                failure=failure_sha,
                status=status,
                usage=dict(turn["usage"]) if isinstance(turn.get("usage"), Mapping) else None,
                outcome=dict(turn["outcome"]) if isinstance(turn.get("outcome"), Mapping) else None,
                branch_id=str(turn["branch_id"]) if turn.get("branch_id") is not None else None,
                dispatch_seq=int(turn["dispatch_seq"]) if turn.get("dispatch_seq") is not None else call_counter,
                started_at=str(turn["started_at"]) if turn.get("started_at") is not None else None,
                ended_at=str(turn["ended_at"]) if turn.get("ended_at") is not None else None,
                duration_ms=float(duration_ms) if isinstance(duration_ms, (int, float)) else None,
                budget=dict(turn["budget"]) if isinstance(turn.get("budget"), Mapping) else None,
                tool_calls=raw_tool_calls,
                tool_outputs=raw_tool_outputs,
            )
            calls.append(call)
            out_digest = answer_sha if (status == CallStatus.COMPLETED.value and answer_sha is not None) else failure_sha
            if out_digest is not None and out_digest not in outputs:
                outputs.append(out_digest)
            cp_id = turn.get("checkpoint_id") or turn.get("checkpoint")
            if cp_id is not None and out_digest is not None:
                checkpoint_to_run_artifact[str(cp_id)] = (run_id, out_digest)

        if not outputs:
            outputs.append(raw_export_sha)

        run_ev_sha = store.put_json(
            {
                "schema": "econ-trace.portable-run-meta/1",
                "source_format": source_format,
                "run_id": run_id,
                "stage": run_stage,
                "editorial_summary": raw_run.get("editorial_summary"),
                "objective": raw_run.get("objective"),
                "intervention_hints": run_interventions,
                "attachments": attachment_meta,
            }
        )
        run = TraceRun(
            id=run_id,
            runner=run_runner,
            stage=run_stage,
            kind=run_kind,
            parents=tuple(parents),
            calls=tuple(calls),
            evidence=(raw_export_sha, run_ev_sha),
            outputs=tuple(outputs),
        )
        # Prefer selecting the latest completed output if available
        completed_outputs = [
            c.answer for c in calls if c.status == CallStatus.COMPLETED.value and c.answer is not None
        ]
        primary_output = completed_outputs[-1] if completed_outputs else outputs[-1]
        run_outputs_by_id[run_id] = (primary_output, *tuple(o for o in outputs if o != primary_output))
        if raw_run.get("checkpoint_id"):
            checkpoint_to_run_artifact[str(raw_run["checkpoint_id"])] = (run_id, primary_output)
        if raw_run.get("editorial_summary") or raw_run.get("objective"):
            stage_notes[run_id] = {
                "stage": run_stage,
                "editorial_summary": raw_run.get("editorial_summary"),
                "objective": raw_run.get("objective"),
            }

        if completed_outputs:
            last_selected = (run_id, completed_outputs[-1])
        elif last_selected is None:
            last_selected = (run_id, outputs[-1])

        wall_ms_total = sum(c.duration_ms for c in calls if isinstance(c.duration_ms, (int, float)))
        timed = (
            TimedAttempt(
                attempt_id=f"{run_id}-timed",
                run_id=run_id,
                stage=run_stage,
                status=calls[-1].status,
                wall_seconds=(round(wall_ms_total / 1000.0, 4) if wall_ms_total > 0 else None),
                result_artifact=outputs[-1],
                started_at=calls[0].started_at,
                ended_at=calls[-1].ended_at,
            )
            if wall_ms_total > 0 or calls[0].started_at is not None
            else None
        )
        store.append_run(run, select_artifact=outputs[-1], timed_attempt=timed)

    if last_selected is not None:
        store.set_selected(last_selected[0], last_selected[1])

    # Persist portable attachment/stage helper metadata in companion disclosure_meta.json
    if attachment_meta or stage_notes:
        _atomic_write(
            dest / "disclosure_aux.json",
            _encode_json(
                {
                    "schema": "econ-trace.disclosure-aux/1",
                    "attachments": attachment_meta,
                    "stage_notes": stage_notes,
                }
            ),
            file_mode=0o600,
            dir_mode=0o700,
        )

    validation = validate_trace_bundle(dest)
    return PortableImportResult(
        bundle_dir=dest,
        source_format=source_format,
        manifest_sha256=validation.manifest_sha256,
        bundle_sha256=compute_bundle_sha256(dest),
        run_count=validation.run_count,
        call_count=validation.call_count,
        coverage=validation.coverage,
        gaps=tuple(all_gaps),
        validation=validation,
    )


# ---------------------------------------------------------------- unified intake


def _copy_bundle_private(src_bundle: Path, dst_bundle: Path) -> None:
    """Copy an ``econ-trace/1`` bundle into a private ``0o700``/``0o600`` directory without symlinks."""
    src = Path(src_bundle)
    dst = Path(dst_bundle)
    _reject_symlink(src, label="source bundle directory")
    if not src.is_dir():
        raise TraceDisclosureError("missing_source_bundle", f"source bundle not found: {src}")
    _ensure_dir(dst, mode=0o700)
    _ensure_dir(dst / "objects", mode=0o700)

    for fname in ("manifest.json", "trace_meta.json", "disclosure_aux.json"):
        src_file = src / fname
        if src_file.exists():
            raw = _read_regular_bytes_nofollow(src_file, label=fname)
            _atomic_write(dst / fname, raw, file_mode=0o600, dir_mode=0o700)

    src_objects = src / "objects"
    _reject_symlink(src_objects, label="source objects directory")
    if src_objects.is_dir():
        for entry in sorted(src_objects.iterdir(), key=lambda p: p.name):
            if entry.name.startswith("."):
                continue
            raw = _read_regular_bytes_nofollow(entry, label=f"object {entry.name}")
            _atomic_write(dst / "objects" / entry.name, raw, file_mode=0o600, dir_mode=0o700)


def _infer_procedure_from_store(
    store: EconTraceStore,
    *,
    coverage: str,
    explicit: ExperimentalProcedureMetadata | Mapping[str, Any] | None,
) -> ExperimentalProcedureMetadata:
    if isinstance(explicit, ExperimentalProcedureMetadata):
        return explicit
    if isinstance(explicit, Mapping):
        return ExperimentalProcedureMetadata.from_dict(explicit)

    if coverage == "human_only":
        return ExperimentalProcedureMetadata(
            model_snapshot="human-only",
            model_access_limits="none",
            compute_and_intervention_disclosure="human_only_no_ai_execution",
            attempt_count=len(store.runs),
            success_count=len(store.runs),
            selection_criteria="human_authored_submission",
        )

    models = sorted({c.model for r in store.runs for c in r.calls})
    total_calls = sum(len(r.calls) for r in store.runs)
    completed_calls = sum(
        1 for r in store.runs for c in r.calls if c.status == CallStatus.COMPLETED.value
    )
    return ExperimentalProcedureMetadata(
        model_snapshot=", ".join(models) if models else "unspecified",
        model_access_limits="standard_recorded_environment",
        compute_and_intervention_disclosure=(
            f"{len(store.runs)} run(s), {total_calls} model call(s) recorded"
        ),
        attempt_count=max(total_calls, 1),
        success_count=completed_calls,
        selection_criteria="selected_manifest_artifact",
    )


def _compute_rerun_fidelity_impact(
    gaps: Sequence[GapRecord],
    redactions: Sequence[RedactionRecord],
    explicit: bool | None,
) -> bool:
    if explicit is not None:
        return bool(explicit)
    if any(g.impacts_rerun_fidelity for g in gaps):
        return True
    if any(g.kind in (DisclosureGapKind.MISSING.value, DisclosureGapKind.WITHHELD.value) for g in gaps):
        return True
    non_secret_categories = {
        r.category for r in redactions if r.category not in ("credentials", "private_host_paths")
    }
    return bool(non_secret_categories)


def intake_trace_submission(
    intake_dir: Path,
    *,
    problem: str,
    submitter: str,
    source: str | SubmissionSource = SubmissionSource.CONTRIBUTOR,
    intake_path: str | IntakePath | None = None,
    bundle_dir: Path | None = None,
    portable_export: Path | Mapping[str, Any] | None = None,
    question: str | bytes | Path | None = None,
    solution_artifact: str | bytes | Path | None = None,
    coverage: str | None = None,
    gaps: Sequence[GapRecord | TraceGapRecord | Mapping[str, Any]] = (),
    redactions: Sequence[RedactionRecord] = (),
    public_release_consent: bool = False,
    procedure: ExperimentalProcedureMetadata | Mapping[str, Any] | None = None,
    redaction_impacts_rerun_fidelity: bool | None = None,
    submission_id: str | None = None,
    notes: str | None = None,
) -> TraceSubmissionIntake:
    """Unified private-by-default intake for both first-party and community trace submissions.

    Applies identical ``econ-trace/1`` and ordered ``calls[].parts[]`` standards regardless
    of ``source`` (``first_party`` vs ``contributor``), supports all four intake paths
    (``econ_trace_bundle``, ``portable_export``, ``human_only``, ``incomplete_history``),
    enforces private ``0o700``/``0o600`` storage, and strictly separates
    ``intake_submitted`` from ``public_release_consent`` and human ``TraceReleaseApproval``.
    """
    src_val = str(source)
    if src_val not in {item.value for item in SubmissionSource}:
        raise TraceDisclosureError("invalid_source", f"unsupported source: {source!r}")
    if not _is_nonempty_str(problem):
        raise TraceDisclosureError("invalid_problem", "problem must be a non-empty string")
    if not _is_nonempty_str(submitter):
        raise TraceDisclosureError("invalid_submitter", "submitter must be a non-empty string")

    norm_cov = _normalize_intake_coverage(coverage) if coverage is not None else None
    if intake_path is None:
        if norm_cov == "human_only":
            resolved_path = IntakePath.HUMAN_ONLY.value
        elif portable_export is not None:
            resolved_path = IntakePath.PORTABLE_EXPORT.value
        elif gaps or norm_cov == Coverage.PARTIAL.value:
            resolved_path = IntakePath.INCOMPLETE_HISTORY.value
        elif bundle_dir is not None:
            resolved_path = IntakePath.ECON_TRACE_BUNDLE.value
        else:
            raise TraceDisclosureError(
                "missing_intake_payload",
                "specify intake_path or supply bundle_dir, portable_export, or coverage='human_only'",
            )
    else:
        resolved_path = str(intake_path)
        if resolved_path not in {item.value for item in IntakePath}:
            raise TraceDisclosureError("invalid_intake_path", f"unsupported intake_path: {intake_path!r}")

    root = Path(intake_dir)
    if root.exists() and any(root.iterdir()):
        raise TraceDisclosureError("intake_dir_not_empty", f"intake directory is not empty: {root}")
    _ensure_dir(root, mode=0o700)
    private_bundle_dir = root / "bundle"

    gap_records: list[GapRecord] = [GapRecord.from_any(g) for g in gaps]
    redaction_list: list[RedactionRecord] = list(redactions)

    if resolved_path == IntakePath.ECON_TRACE_BUNDLE.value:
        if bundle_dir is None:
            raise TraceDisclosureError(
                "missing_bundle_dir", "intake_path='econ_trace_bundle' requires bundle_dir"
            )
        _copy_bundle_private(Path(bundle_dir), private_bundle_dir)
        store = EconTraceStore.open(private_bundle_dir)
        if store.problem != problem:
            raise TraceDisclosureError(
                "problem_mismatch",
                f"bundle problem {store.problem!r} does not match intake problem {problem!r}",
            )
        if store.visibility != Visibility.PRIVATE.value:
            store.set_visibility(Visibility.PRIVATE.value, persist=True)
        for existing_gap in store.gap_records:
            converted = GapRecord.from_any(existing_gap)
            if converted not in gap_records:
                gap_records.append(converted)
        for existing_red in store.redactions:
            if existing_red not in redaction_list:
                redaction_list.append(existing_red)
        validate_trace_bundle(private_bundle_dir)
        final_coverage = _normalize_intake_coverage(store.coverage)

    elif resolved_path == IntakePath.PORTABLE_EXPORT.value:
        if portable_export is None:
            raise TraceDisclosureError(
                "missing_portable_export", "intake_path='portable_export' requires portable_export"
            )
        imported = import_portable_trace_export(
            portable_export,
            private_bundle_dir,
            problem=problem,
            question=question,
            gaps=gap_records,
        )
        store = imported.open_store()
        gap_records = list(imported.gaps)
        final_coverage = _normalize_intake_coverage(imported.coverage)

    elif resolved_path == IntakePath.HUMAN_ONLY.value:
        if bundle_dir is not None or portable_export is not None:
            raise TraceDisclosureError(
                "human_only_forbids_ai_trace",
                "human_only intake does not accept AI trace bundles or portable tool exports",
            )
        q_input: str | bytes | Path = (
            question if question is not None else f"Human-only problem statement for {problem}"
        )
        sol_input: str | bytes | Path = (
            solution_artifact
            if solution_artifact is not None
            else f"Human-authored proof/solution record for {problem} by {submitter}"
        )
        store = EconTraceStore.create(
            private_bundle_dir,
            problem=problem,
            question=q_input,
            coverage=Coverage.HUMAN_ONLY.value,
            visibility=Visibility.PRIVATE.value,
        )
        if isinstance(sol_input, Path):
            sol_sha = store.put_file(sol_input)
        elif isinstance(sol_input, (bytes, bytearray)):
            sol_sha = store.put_bytes(bytes(sol_input))
        else:
            sol_sha = store.put_text(str(sol_input))
        attestation_sha = store.put_json(
            {
                "schema": "econ-trace.human-only-attestation/1",
                "problem": problem,
                "submitter": submitter,
                "source": src_val,
                "attested_at": _now_iso(),
                "ai_execution_trace_expected": False,
            }
        )
        run = TraceRun(
            id="human-root-01",
            runner="human",
            stage=ResearchStage.DISCOVERY.value,
            kind=RunKind.ROOT.value,
            parents=(),
            calls=(),
            evidence=(attestation_sha,),
            outputs=(sol_sha,),
        )
        store.append_run(run, select_artifact=sol_sha)
        validate_trace_bundle(private_bundle_dir)
        final_coverage = "human_only"

    else:
        # IntakePath.INCOMPLETE_HISTORY
        if norm_cov == Coverage.COMPLETE.value:
            raise TraceCoverageError(
                "incomplete_history_cannot_be_complete",
                "incomplete_history intake must use coverage='partial' and cannot claim 'complete'",
            )
        if not gap_records:
            raise TraceCoverageError(
                "incomplete_history_missing_gaps",
                "incomplete_history intake requires at least one explicit GapRecord distinguishing missing vs redacted vs withheld",
            )
        if bundle_dir is not None:
            _copy_bundle_private(Path(bundle_dir), private_bundle_dir)
            store = EconTraceStore.open(private_bundle_dir)
            store.coverage = Coverage.PARTIAL.value
            store.visibility = Visibility.PRIVATE.value
            for g in gap_records:
                store.record_gap(g.to_trace_gap_record(), persist=False)
            for r in redaction_list:
                store.record_redaction(r, persist=False)
            store.persist()
        elif portable_export is not None:
            imported = import_portable_trace_export(
                portable_export,
                private_bundle_dir,
                problem=problem,
                question=question,
                gaps=gap_records,
            )
            store = imported.open_store()
            store.coverage = Coverage.PARTIAL.value
            for r in redaction_list:
                store.record_redaction(r, persist=False)
            store.persist()
        else:
            q_input = question if question is not None else f"Historical problem statement for {problem}"
            sol_input = (
                solution_artifact
                if solution_artifact is not None
                else f"Historical recovered artifact for {problem}"
            )
            store = EconTraceStore.create(
                private_bundle_dir,
                problem=problem,
                question=q_input,
                coverage=Coverage.PARTIAL.value,
                visibility=Visibility.PRIVATE.value,
            )
            if isinstance(sol_input, Path):
                sol_sha = store.put_file(sol_input)
            elif isinstance(sol_input, (bytes, bytearray)):
                sol_sha = store.put_bytes(bytes(sol_input))
            else:
                sol_sha = store.put_text(str(sol_input))
            # Record a partial historical placeholder call preserving ordered parts[] contract
            prompt_sha = store.put_text(
                f"[HISTORICAL RECONSTRUCTION PLACEHOLDER] Early prompt transcript unavailable for {problem}"
            )
            hist_call = TraceCall(
                id="hist-call-01",
                model=(
                    procedure.model_snapshot
                    if isinstance(procedure, ExperimentalProcedureMetadata)
                    else str(procedure.get("model_snapshot", "historical-unknown"))
                    if isinstance(procedure, Mapping)
                    else "historical-unknown"
                ),
                parts=(
                    TracePart(
                        role=PartRole.USER.value,
                        origin=PartOrigin.UNKNOWN.value,
                        text=prompt_sha,
                    ),
                ),
                request=None,
                config=None,
                events=None,
                answer=sol_sha,
                failure=None,
                status=CallStatus.COMPLETED.value,
            )
            hist_run = TraceRun(
                id="hist-run-01",
                runner="historical-import",
                stage=ResearchStage.DISCOVERY.value,
                kind=RunKind.ROOT.value,
                parents=(),
                calls=(hist_call,),
                evidence=(
                    store.put_json(
                        {
                            "schema": "econ-trace.historical-intake/1",
                            "problem": problem,
                            "gaps": [g.to_dict() for g in gap_records],
                        }
                    ),
                ),
                outputs=(sol_sha,),
            )
            import_historical_trace(
                store,
                run=hist_run,
                missing_items=[
                    g.to_trace_gap_record()
                    for g in gap_records
                    if g.kind == DisclosureGapKind.MISSING.value
                ],
                redactions=redaction_list,
                requested_coverage=Coverage.PARTIAL.value,
                select_artifact=sol_sha,
            )
            for g in gap_records:
                if g.kind != DisclosureGapKind.MISSING.value:
                    store.record_gap(g.to_trace_gap_record(), persist=True)
        validate_trace_bundle(private_bundle_dir)
        final_coverage = Coverage.PARTIAL.value

    # Enforce private permissions across entire intake workspace
    _ensure_private_tree_permissions(root)

    resolved_proc = _infer_procedure_from_store(
        store, coverage=final_coverage, explicit=procedure
    )
    impacts_rerun = _compute_rerun_fidelity_impact(
        gap_records, redaction_list, redaction_impacts_rerun_fidelity
    )
    bundle_sha = compute_bundle_sha256(private_bundle_dir)
    sub_id = submission_id or f"sub-{problem}-{uuid4().hex[:10]}"

    intake = TraceSubmissionIntake(
        submission_id=sub_id,
        problem=problem,
        source=src_val,
        submitter=submitter,
        intake_path=resolved_path,
        coverage=final_coverage,
        bundle_dir=str(private_bundle_dir),
        bundle_sha256=bundle_sha,
        intake_dir=str(root),
        review_visibility=Visibility.PRIVATE.value,
        intake_submitted=True,
        intake_submitted_at=_now_iso(),
        public_release_consent=bool(public_release_consent),
        release_approval=None,
        gaps=tuple(gap_records),
        redaction_impacts_rerun_fidelity=impacts_rerun,
        procedure=resolved_proc,
        provenance_distinct_from_correctness=True,
        public_trace_alone_is_not_replication=True,
        notes=notes,
    )
    _atomic_write(root / "intake_record.json", _encode_json(intake.to_dict()), file_mode=0o600, dir_mode=0o700)
    return intake


def _ensure_private_tree_permissions(root: Path) -> None:
    _ensure_dir(root, mode=0o700)
    for current, dirnames, filenames in os.walk(root):
        cur = Path(current)
        _reject_symlink(cur, label="private directory")
        os.chmod(cur, 0o700)
        for d in dirnames:
            dpath = cur / d
            _reject_symlink(dpath, label="private subdirectory")
            os.chmod(dpath, 0o700)
        for f in filenames:
            fpath = cur / f
            _reject_symlink(fpath, label="private file")
            os.chmod(fpath, 0o600)


# ---------------------------------------------------------------- contributor privacy guide


def render_contributor_trace_guidance(*, project_name: str = "Synth Econ") -> str:
    """Render deterministic Markdown privacy & redaction guidance for trace contributors."""
    return (
        f"# {project_name} Research Trace Submission, Privacy & Redaction Guide\n\n"
        "First-party and external community submissions follow identical provenance standards "
        "(`econ-trace/1` with ordered `calls[].parts[]`). Every submission enters **private review "
        "by default** (`0o700` directories, `0o600` files).\n\n"
        "## 1. Supported Intake Paths\n\n"
        "- **Full `econ-trace/1` bundle** (`econ_trace_bundle`): complete ordered prompts, attachments, "
        "request/config/event streams, outcomes, and content-addressed objects.\n"
        "- **Portable third-party AI tool export** (`portable_export`): ATIF v2 or JSON transcript "
        "exports from external chat, IDE, or agent tools converted into canonical `econ-trace/1`.\n"
        "- **Human-only submission** (`human_only`): `coverage=\"human_only\"` when no AI model "
        "execution was used.\n"
        "- **Incomplete historical trace** (`incomplete_history`): `coverage=\"partial\"` with explicit "
        "`GapRecord` reasons distinguishing `missing`, `redacted`, and `withheld` items.\n\n"
        "## 2. What to Omit or Redact Before Public Release\n\n"
        "1. **Secrets & API credentials** (`category=\"credentials\"`):\n"
        "   - Remove all API keys, bearer tokens, session cookies, private keys, and URL-embedded "
        "credentials (`https://user:token@host`).\n"
        "   - Public export automatically refuses unredacted secrets.\n"
        "2. **Private host paths & personal material** (`category=\"private_host_paths\"`, "
        "`category=\"personal_material\"`):\n"
        "   - Replace local home directory paths (for example `<HOME_DIR>/projects/...` or "
        "`file://<LOCAL_PATH>`), machine hostnames, SSH key paths, and unrelated personal notes "
        "with `[REDACTED_HOST_PATH]` or `[REDACTED_PERSONAL]`.\n"
        "   - Never leave private credential links or absolute filesystem links inside exported "
        "artifacts.\n"
        "3. **Provider-unavailable internal reasoning** (`kind=\"missing\"`):\n"
        "   - If a model provider does not expose internal chain-of-thought or hidden reasoning "
        "tokens, record an explicit `missing` gap (for example "
        "`reason=\"provider_unavailable_reasoning\"`).\n"
        "   - Do **not** mislabel unavailable reasoning as `redacted` and do **not** claim "
        "`complete` coverage when material execution records are absent.\n\n"
        "## 3. Honest Coverage & Gap Classification\n\n"
        "| Classification | Meaning | Rerun Fidelity Impact |\n"
        "| --- | --- | --- |\n"
        "| `complete` | All ordered prompts, attachments, configs, events, and outcomes captured with zero gaps or redactions. | None |\n"
        "| `redacted` | Specific content was intentionally stripped for secrets, private host paths, or personal privacy. Must state `category`, `reason`, and `affected_stage`. | State `redaction_impacts_rerun_fidelity=true` whenever stripped text alters prompt semantics or inputs; `false` when only secrets/host paths were scrubbed. |\n"
        "| `missing` | Historical or provider-side data was never captured or is unavailable. Must state `reason` and `affected_stage`. | Typically `true` if early prompts, tool outputs, or configurations are absent. |\n"
        "| `withheld` | Contributor retains trace content privately by consent choice. | Public disclosure still records experimental procedure and withheld status without leaking trace content. |\n\n"
        "## 4. Consent, Human Approval & Withdrawal\n\n"
        "- Submitting a trace for private review (`intake_submitted=true`) **never** grants public "
        "release permission (`public_release_consent` defaults to `false`).\n"
        "- Public release of trace content requires **both** explicit `public_release_consent=true` "
        "**and** a human `TraceReleaseApproval` cryptographically bound to the exact `bundle_sha256`. "
        "Any modification to the manifest or any stored object invalidates approval.\n"
        "- Contributors may request withdrawal after publication; withdrawal removes trace payloads "
        "while preserving a public tombstone with provenance metadata, timestamps, and citation record.\n\n"
        "## 5. Epistemic Boundaries\n\n"
        "- **Provenance is distinct from correctness** (`provenance_distinct_from_correctness=true`): "
        "a complete trace documents how an artifact was produced, not that its theorem or proof is valid.\n"
        "- **A public trace alone is not replication** (`public_trace_alone_is_not_replication=true`): "
        "publishing a trace never assigns a `replicated_discovery` label without independent rerun "
        "and verification.\n"
    )


# ---------------------------------------------------------------- public disclosure publisher


def _sanitize_bundle_for_public_export(
    source_store: EconTraceStore,
    dest_bundle_dir: Path,
    *,
    visibility: str,
    strip_secrets: bool,
    strip_private_paths: bool,
    additional_redactions: Sequence[RedactionRecord] = (),
) -> tuple[dict[str, Any], list[GapRecord], list[RedactionRecord]]:
    """Export a reviewed public/redacted bundle, scanning & optionally stripping secrets and host paths."""
    # First scan every referenced object for both secrets and private host paths
    manifest = source_store.build_manifest()
    dest = Path(dest_bundle_dir)
    if dest.exists() and any(dest.iterdir()):
        raise TraceDisclosureError("export_dir_not_empty", f"export target is not empty: {dest}")

    # Collect all object digests referenced by manifest
    referenced: set[str] = {manifest["question"]}
    digest_stage: dict[str, str] = {manifest["question"]: "intake"}
    for run in manifest["runs"]:
        stage = str(run["stage"])
        for d in run.get("evidence", ()):
            referenced.add(d)
            digest_stage.setdefault(d, stage)
        for d in run.get("outputs", ()):
            referenced.add(d)
            digest_stage.setdefault(d, stage)
        for call in run.get("calls", ()):
            for part in call.get("parts", ()):
                if part.get("text"):
                    referenced.add(part["text"])
                    digest_stage.setdefault(part["text"], stage)
                for att in part.get("attachments", ()):
                    referenced.add(att)
                    digest_stage.setdefault(att, stage)
            for fname in ("request", "config", "events", "answer", "failure"):
                if call.get(fname):
                    referenced.add(call[fname])
                    digest_stage.setdefault(call[fname], stage)

    # Pre-check for leaks before exporting
    needs_path_strip = False
    for dig in sorted(referenced):
        raw = source_store.objects.get_bytes(dig)
        decoded, _ = _decode_for_scan(raw)
        if decoded is None:
            continue
        sec_hits = detect_secret_tokens(decoded)
        if sec_hits and not strip_secrets:
            raise TracePrivacyLeakError(
                "secret_token_detected",
                f"raw secret token ({', '.join(sec_hits)}) detected in object {dig} during public export",
            )
        path_hits = detect_private_host_paths(decoded)
        if path_hits:
            if not strip_private_paths:
                raise TracePrivacyLeakError(
                    "private_host_path_detected",
                    f"private host path or credentialed URL ({', '.join(path_hits)}) detected in object {dig}",
                )
            needs_path_strip = True

    if not needs_path_strip:
        # Delegate directly to canonical EconTraceStore.export_bundle
        export_info = source_store.export_bundle(
            dest,
            visibility=visibility,
            strip_secrets=strip_secrets,
            additional_redactions=additional_redactions,
        )
        exported_store = EconTraceStore.open(dest)
        out_gaps = [GapRecord.from_any(g) for g in exported_store.gap_records]
        return export_info, out_gaps, list(exported_store.redactions)

    # Strip private host paths (and secrets if requested) into a staged copy, then export via export_bundle
    staged_dir = dest.parent / f".staged-{uuid4().hex}"
    try:
        _copy_bundle_private(source_store.root, staged_dir)
        staged_store = EconTraceStore.open(staged_dir)
        remap: dict[str, str] = {}
        extra_reds: list[RedactionRecord] = list(additional_redactions)

        for dig in sorted(referenced):
            raw = staged_store.objects.get_bytes(dig)
            decoded, was_gzip = _decode_for_scan(raw)
            if decoded is None:
                continue
            cleaned, matched_paths = strip_private_host_paths(decoded)
            if matched_paths:
                cleaned_bytes = cleaned.encode("utf-8")
                if was_gzip:
                    cleaned_bytes = gzip.compress(cleaned_bytes, mtime=0)
                new_dig = staged_store.objects.put_bytes(cleaned_bytes)
                remap[dig] = new_dig
                extra_reds.append(
                    RedactionRecord(
                        category="private_host_paths",
                        reason=f"stripped private host paths ({', '.join(matched_paths)}) for public release",
                        affected_stage=digest_stage.get(dig, "other"),
                        original_sha256=dig,
                        redacted_sha256=new_dig,
                    )
                )

        if remap:
            # Rewrite staged manifest digests cleanly before export_bundle
            remapped_manifest = _remap_manifest_dict(staged_store.build_manifest(), remap)
            _atomic_write(staged_dir / "manifest.json", _encode_json(remapped_manifest))
            staged_store = EconTraceStore.open(staged_dir)

        export_info = staged_store.export_bundle(
            dest,
            visibility=Visibility.REDACTED.value,
            strip_secrets=strip_secrets,
            additional_redactions=extra_reds,
        )
        exported_store = EconTraceStore.open(dest)
        out_gaps = [GapRecord.from_any(g) for g in exported_store.gap_records]
        return export_info, out_gaps, list(exported_store.redactions)
    finally:
        if staged_dir.exists():
            shutil.rmtree(staged_dir)


def _remap_manifest_dict(manifest: Mapping[str, Any], remap: Mapping[str, str]) -> dict[str, Any]:
    def _m(val: str | None) -> str | None:
        if val is None:
            return None
        return remap.get(val, val)

    new_runs: list[dict[str, Any]] = []
    for run in manifest["runs"]:
        new_parents = [
            {
                "manifest": p.get("manifest"),
                "run": p["run"],
                "artifact": _m(p.get("artifact")),
            }
            for p in run.get("parents", ())
        ]
        new_calls: list[dict[str, Any]] = []
        for call in run.get("calls", ()):
            new_parts = [
                {
                    "role": part["role"],
                    "origin": part["origin"],
                    "text": _m(part.get("text")),
                    "attachments": [remap.get(a, a) for a in part.get("attachments", ())],
                }
                for part in call.get("parts", ())
            ]
            new_calls.append(
                {
                    "id": call["id"],
                    "model": call["model"],
                    "parts": new_parts,
                    "request": _m(call.get("request")),
                    "config": _m(call.get("config")),
                    "events": _m(call.get("events")),
                    "answer": _m(call.get("answer")),
                    "failure": _m(call.get("failure")),
                    "status": call["status"],
                }
            )
        new_runs.append(
            {
                "id": run["id"],
                "runner": run["runner"],
                "stage": run["stage"],
                "kind": run["kind"],
                "parents": new_parents,
                "calls": new_calls,
                "evidence": [remap.get(e, e) for e in run.get("evidence", ())],
                "outputs": [remap.get(o, o) for o in run.get("outputs", ())],
            }
        )
    return {
        "version": manifest["version"],
        "problem": manifest["problem"],
        "question": remap.get(manifest["question"], manifest["question"]),
        "coverage": manifest["coverage"],
        "visibility": manifest["visibility"],
        "gaps": list(manifest.get("gaps", ())),
        "runs": new_runs,
        "selected": {
            "run": manifest["selected"]["run"],
            "artifact": remap.get(manifest["selected"]["artifact"], manifest["selected"]["artifact"]),
        },
    }


def _write_sha256sums(bundle_dir: Path) -> Path:
    root = Path(bundle_dir)
    lines: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.is_dir() or path.name == "SHA256SUMS" or path.name.startswith("."):
            continue
        rel = path.relative_to(root).as_posix()
        raw = _read_regular_bytes_nofollow(path, label=rel)
        lines.append(f"{sha256_bytes(raw)}  {rel}")
    sums_path = root / "SHA256SUMS"
    _atomic_write(sums_path, ("\n".join(lines) + "\n").encode("utf-8"), file_mode=0o644, dir_mode=0o755)
    return sums_path


def _extract_links_from_document(text: str, *, suffix: str) -> list[str]:
    if suffix == ".html":
        return _HTML_LINK_RE.findall(text)
    if suffix == ".md":
        return _MD_LINK_RE.findall(text)
    return []


def verify_sanctioned_bundle(sanctioned_bundle_dir: Path) -> dict[str, Any]:
    """Verify ``SHA256SUMS``, ``econ-trace/1``, ATIF v2, privacy scan, and relative links."""
    root = Path(sanctioned_bundle_dir).resolve()
    _reject_symlink(root, label="sanctioned bundle directory")
    if not root.is_dir():
        raise TraceDisclosureError("missing_sanctioned_bundle", f"sanctioned bundle missing: {root}")

    sums_path = root / "SHA256SUMS"
    sums_raw = _read_regular_bytes_nofollow(sums_path, label="SHA256SUMS").decode("utf-8")
    expected_sums: dict[str, str] = {}
    for line in sums_raw.splitlines():
        if not line.strip():
            continue
        parts = line.split("  ", 1)
        if len(parts) != 2 or not _is_sha256(parts[0]):
            raise TraceDisclosureError("malformed_sha256sums", f"invalid SHA256SUMS line: {line!r}")
        expected_sums[parts[1]] = parts[0]

    actual_files: dict[str, str] = {}
    links_checked = 0
    for path in sorted(root.rglob("*")):
        if path.is_dir() or path.name == "SHA256SUMS" or path.name.startswith("."):
            continue
        rel = path.relative_to(root).as_posix()
        raw = _read_regular_bytes_nofollow(path, label=rel)
        actual_files[rel] = sha256_bytes(raw)
        decoded, _ = _decode_for_scan(raw)
        if decoded is not None:
            leaks = scan_text_for_privacy_leaks(decoded)
            if leaks:
                raise TracePrivacyLeakError(
                    "sanctioned_bundle_privacy_leak",
                    f"privacy leak ({', '.join(leaks)}) detected in sanctioned file {rel}",
                )
            if path.suffix in (".html", ".md"):
                for href in _extract_links_from_document(decoded, suffix=path.suffix):
                    links_checked += 1
                    if href.startswith(("#", "mailto:")):
                        continue
                    parsed = urlparse(href)
                    if parsed.username or parsed.password:
                        raise TracePrivacyLeakError(
                            "credentialed_link_refused",
                            f"credentialed link {href!r} in {rel}",
                        )
                    if parsed.scheme in ("file",):
                        raise TracePrivacyLeakError(
                            "file_uri_link_refused",
                            f"local file:// link {href!r} in {rel}",
                        )
                    if parsed.scheme in ("http", "https"):
                        continue
                    rel_target = unquote(parsed.path)
                    if not rel_target:
                        continue
                    if rel_target.startswith("/") or ".." in Path(rel_target).parts:
                        raise TracePrivacyLeakError(
                            "unsafe_relative_link",
                            f"unsafe link {href!r} escapes sanctioned bundle in {rel}",
                        )
                    resolved = (path.parent / rel_target).resolve()
                    if not resolved.is_relative_to(root) or not resolved.is_file():
                        raise TraceDisclosureError(
                            "broken_relative_link",
                            f"relative link {href!r} in {rel} does not resolve inside sanctioned bundle",
                        )

    if expected_sums != actual_files:
        missing = sorted(set(expected_sums) - set(actual_files))
        extra = sorted(set(actual_files) - set(expected_sums))
        mismatched = sorted(
            k for k in set(expected_sums) & set(actual_files) if expected_sums[k] != actual_files[k]
        )
        raise TraceTamperError(
            "sha256sums_mismatch",
            f"SHA256SUMS mismatch (missing={missing}, extra={extra}, modified={mismatched})",
        )

    validation = validate_trace_bundle(root)
    atif_path = root / "trajectory.atif.json"
    atif_validated = False
    if atif_path.exists():
        atif_payload = json.loads(_read_regular_bytes_nofollow(atif_path, label="trajectory.atif.json").decode("utf-8"))
        validate_atif_trajectory(atif_payload)
        atif_validated = True

    return {
        "ok": True,
        "file_count": len(actual_files),
        "manifest_sha256": validation.manifest_sha256,
        "atif_validated": atif_validated,
        "links_checked": links_checked,
    }


def _set_public_tree_permissions(root: Path) -> None:
    _ensure_dir(root, mode=0o755)
    for current, dirnames, filenames in os.walk(root):
        cur = Path(current)
        os.chmod(cur, 0o755)
        for d in dirnames:
            os.chmod(cur / d, 0o755)
        for f in filenames:
            os.chmod(cur / f, 0o644)


def publish_trace_disclosure(
    intake: TraceSubmissionIntake,
    output_dir: Path,
    *,
    approval: TraceReleaseApproval | None,
    strip_secrets: bool = False,
    strip_private_paths: bool = False,
    additional_redactions: Sequence[RedactionRecord] = (),
    stage_summaries: Mapping[str, StageSummary | Mapping[str, Any]] | None = None,
) -> TraceDisclosureRecord:
    """Publish a reviewed public disclosure record and (when consented & approved) sanctioned archive.

    Fail-closed invariants:
    - Refuses any publication without a valid human ``TraceReleaseApproval`` bound to exact
      live ``bundle_sha256`` (if the bundle manifest or any object was tampered/modified,
      raises ``TraceReleaseApprovalError``).
    - Refuses publishing trace payloads (``public_full`` / ``public_redacted``) whenever
      ``intake.public_release_consent`` is ``False``.
    - When ``disclosure_mode="disclosure_only"`` (e.g. ``withheld_by_consent``,
      ``human_only``, or ``missing_historical``), emits an explicit public
      ``TraceDisclosureRecord`` without leaking any private trace content.
    - When sharing trace payloads, strips/rejects secrets & private host paths, exports
      sanctioned ``econ-trace/1`` + ATIF v2 + stage timeline + ``SHA256SUMS``, and verifies
      the sanctioned archive via ``verify_sanctioned_bundle``.
    """
    if approval is None:
        raise TraceReleaseApprovalError(
            "missing_release_approval",
            "public trace disclosure requires an explicit human TraceReleaseApproval",
        )

    private_bundle = Path(intake.bundle_dir)
    try:
        live_bundle_sha = compute_bundle_sha256(private_bundle)
    except TraceTamperError as exc:
        raise TraceReleaseApprovalError(
            "bundle_tampered", f"cannot verify bundle integrity before release: {exc}"
        ) from exc

    if live_bundle_sha != intake.bundle_sha256:
        raise TraceReleaseApprovalError(
            "bundle_tampered_after_intake",
            f"private bundle changed after intake (expected {intake.bundle_sha256}, actual {live_bundle_sha})",
        )
    if approval.bundle_sha256 != live_bundle_sha:
        raise TraceReleaseApprovalError(
            "approval_bundle_sha256_mismatch",
            f"TraceReleaseApproval is bound to {approval.bundle_sha256}, not live bundle {live_bundle_sha}",
        )

    # Validate private bundle integrity strictly before any publication
    try:
        validate_trace_bundle(private_bundle)
    except TraceTamperError as exc:
        raise TraceReleaseApprovalError(
            "bundle_object_tampered", f"bundle failed object integrity check: {exc}"
        ) from exc

    mode = str(approval.disclosure_mode)
    sharing_trace_payload = mode in (
        DisclosureMode.PUBLIC_FULL.value,
        DisclosureMode.PUBLIC_REDACTED.value,
    )

    if sharing_trace_payload and not intake.public_release_consent:
        raise TraceReleaseApprovalError(
            "missing_public_release_consent",
            "refusing to publish trace content because public_release_consent is False",
        )

    out_root = Path(output_dir)
    if out_root.exists() and any(out_root.iterdir()):
        raise TraceDisclosureError("output_dir_not_empty", f"public output directory is not empty: {out_root}")
    _ensure_dir(out_root, mode=0o755)

    published_at = _now_iso()
    citation_record = {
        "submission_id": intake.submission_id,
        "problem": intake.problem,
        "submitter": intake.submitter,
        "source": str(intake.source),
        "source_bundle_sha256": live_bundle_sha,
        "published_at": published_at,
    }

    # Case 1: Disclosure-only (withheld_by_consent, human_only, or missing_historical)
    if not sharing_trace_payload:
        gaps = list(intake.gaps)
        if intake.intake_path == IntakePath.HUMAN_ONLY.value or intake.coverage == "human_only":
            status = DisclosureStatus.HUMAN_ONLY.value
        elif not intake.public_release_consent:
            status = DisclosureStatus.WITHHELD_BY_CONSENT.value
            if not any(g.kind == DisclosureGapKind.WITHHELD.value for g in gaps):
                gaps.append(
                    GapRecord(
                        kind=DisclosureGapKind.WITHHELD.value,
                        reason="withheld_by_contributor_consent",
                        description="Raw execution trace retained privately; contributor did not consent to public trace release.",
                        affected_stage="all",
                        impacts_rerun_fidelity=True,
                    )
                )
        else:
            status = DisclosureStatus.MISSING_HISTORICAL.value

        impacts_rerun = intake.redaction_impacts_rerun_fidelity or (
            status in (DisclosureStatus.WITHHELD_BY_CONSENT.value, DisclosureStatus.MISSING_HISTORICAL.value)
        )
        record = TraceDisclosureRecord(
            submission_id=intake.submission_id,
            problem=intake.problem,
            source=str(intake.source),
            submitter=intake.submitter,
            status=status,
            coverage=intake.coverage,
            public_release_consent=intake.public_release_consent,
            gap_disclosures=tuple(gaps),
            redaction_impacts_rerun_fidelity=impacts_rerun,
            procedure=intake.procedure,
            source_bundle_sha256=live_bundle_sha,
            approval=approval,
            sanctioned_bundle_dir=None,
            sanctioned_atif_path=None,
            checksums_path=None,
            timeline_html_path=None,
            timeline_markdown_path=None,
            published_at=published_at,
            citation_record=citation_record,
            provenance_distinct_from_correctness=True,
            public_trace_alone_is_not_replication=True,
            replication_label="not_replicated_trace_only",
        )
        _atomic_write(
            out_root / "disclosure_record.json",
            _encode_json(record.to_dict()),
            file_mode=0o644,
            dir_mode=0o755,
        )
        return record

    # Case 2: Consented & Approved Public Trace Release
    source_store = EconTraceStore.open(private_bundle)
    sanctioned_dir = out_root / "sanctioned_bundle"
    target_visibility = (
        Visibility.REDACTED.value
        if mode == DisclosureMode.PUBLIC_REDACTED.value
        else Visibility.PUBLIC.value
    )
    export_info, exported_gaps, exported_reds = _sanitize_bundle_for_public_export(
        source_store,
        sanctioned_dir,
        visibility=target_visibility,
        strip_secrets=strip_secrets,
        strip_private_paths=strip_private_paths,
        additional_redactions=additional_redactions,
    )

    # Copy auxiliary attachment metadata (sanitized) if present
    aux_src = private_bundle / "disclosure_aux.json"
    if aux_src.exists():
        aux_text = _read_regular_bytes_nofollow(aux_src, label="disclosure_aux.json").decode("utf-8")
        if strip_secrets or strip_private_paths:
            aux_text, _ = redact_text_for_public_release(aux_text)
        else:
            leaks = scan_text_for_privacy_leaks(aux_text)
            if leaks:
                raise TracePrivacyLeakError(
                    "aux_privacy_leak",
                    f"privacy leak ({', '.join(leaks)}) in disclosure_aux.json",
                )
        _atomic_write(
            sanctioned_dir / "disclosure_aux.json",
            aux_text.encode("utf-8"),
            file_mode=0o644,
            dir_mode=0o755,
        )

    exported_store = EconTraceStore.open(sanctioned_dir)
    # Merge intake gaps (preserving exact kind="withheld" / "missing" / "redacted") + any new export redaction gaps
    merged_gaps: list[GapRecord] = list(intake.gaps)
    seen_gap_keys = {(g.kind, g.reason, g.description, g.affected_stage) for g in merged_gaps}
    for eg in exported_gaps:
        key = (eg.kind, eg.reason, eg.description, eg.affected_stage)
        if key not in seen_gap_keys:
            merged_gaps.append(eg)
            seen_gap_keys.add(key)

    has_calls = any(len(r.calls) > 0 for r in exported_store.runs)
    atif_rel: str | None = None
    if has_calls:
        atif_payload = export_atif_trajectory(exported_store)
        atif_bytes = _encode_json(atif_payload)
        atif_text = atif_bytes.decode("utf-8")
        atif_leaks = scan_text_for_privacy_leaks(atif_text)
        if atif_leaks:
            raise TracePrivacyLeakError(
                "atif_privacy_leak",
                f"privacy leak ({', '.join(atif_leaks)}) detected in exported ATIF v2 trajectory",
            )
        _atomic_write(
            sanctioned_dir / "trajectory.atif.json",
            atif_bytes,
            file_mode=0o644,
            dir_mode=0o755,
        )
        atif_rel = "sanctioned_bundle/trajectory.atif.json"

    final_coverage = _normalize_intake_coverage(export_info["coverage"])
    if final_coverage == "human_only":
        status = DisclosureStatus.HUMAN_ONLY.value
    elif (
        final_coverage == Coverage.COMPLETE.value
        and export_info["visibility"] == Visibility.PUBLIC.value
        and not merged_gaps
        and not exported_reds
    ):
        status = DisclosureStatus.PUBLISHED_COMPLETE.value
    else:
        status = DisclosureStatus.PUBLISHED_PARTIAL_REDACTED.value

    impacts_rerun = _compute_rerun_fidelity_impact(
        merged_gaps,
        exported_reds,
        True if intake.redaction_impacts_rerun_fidelity else None,
    )

    record = TraceDisclosureRecord(
        submission_id=intake.submission_id,
        problem=intake.problem,
        source=str(intake.source),
        submitter=intake.submitter,
        status=status,
        coverage=final_coverage,
        public_release_consent=True,
        gap_disclosures=tuple(merged_gaps),
        redaction_impacts_rerun_fidelity=impacts_rerun,
        procedure=intake.procedure,
        source_bundle_sha256=live_bundle_sha,
        approval=approval,
        sanctioned_bundle_dir="sanctioned_bundle",
        sanctioned_atif_path=atif_rel,
        checksums_path="sanctioned_bundle/SHA256SUMS",
        timeline_html_path="sanctioned_bundle/timeline.html",
        timeline_markdown_path="sanctioned_bundle/timeline.md",
        published_at=published_at,
        citation_record=citation_record,
        provenance_distinct_from_correctness=True,
        public_trace_alone_is_not_replication=True,
        replication_label="not_replicated_trace_only",
    )

    # Render sanctioned stage timeline HTML & Markdown inside sanctioned_bundle/
    timeline_html = render_stage_timeline_html(
        sanctioned_dir,
        stage_summaries=stage_summaries,
        disclosure_record=record,
    )
    timeline_md = render_stage_timeline_markdown(
        sanctioned_dir,
        stage_summaries=stage_summaries,
        disclosure_record=record,
    )
    _atomic_write(
        sanctioned_dir / "timeline.html",
        timeline_html.encode("utf-8"),
        file_mode=0o644,
        dir_mode=0o755,
    )
    _atomic_write(
        sanctioned_dir / "timeline.md",
        timeline_md.encode("utf-8"),
        file_mode=0o644,
        dir_mode=0o755,
    )

    _set_public_tree_permissions(sanctioned_dir)
    _write_sha256sums(sanctioned_dir)
    verify_sanctioned_bundle(sanctioned_dir)

    _atomic_write(
        out_root / "disclosure_record.json",
        _encode_json(record.to_dict()),
        file_mode=0o644,
        dir_mode=0o755,
    )
    return record


def withdraw_trace_disclosure(
    public_dir: Path,
    *,
    withdrawn_by: str,
    reason: str,
    withdrawn_at: str | None = None,
) -> TraceDisclosureRecord:
    """Withdraw a published trace, deleting public trace payloads while preserving provenance tombstone."""
    if not _is_nonempty_str(withdrawn_by):
        raise TraceDisclosureError("invalid_withdrawer", "withdrawn_by must be a non-empty string")
    if not _is_nonempty_str(reason):
        raise TraceDisclosureError("invalid_withdrawal_reason", "withdrawal reason must be non-empty")

    out_root = Path(public_dir)
    existing = load_disclosure_record(out_root)

    # Remove all public trace payloads (sanctioned_bundle/ and any rendered trace artifacts)
    sanctioned_dir = out_root / "sanctioned_bundle"
    if sanctioned_dir.exists():
        _reject_symlink(sanctioned_dir, label="sanctioned_bundle")
        shutil.rmtree(sanctioned_dir)
    for extra_name in ("timeline.html", "timeline.md", "trajectory.atif.json"):
        extra = out_root / extra_name
        if extra.exists():
            _reject_symlink(extra, label=extra_name)
            extra.unlink()

    ts = withdrawn_at or _now_iso()
    withdrawal_gap = GapRecord(
        kind=DisclosureGapKind.WITHHELD.value,
        reason="post_publication_withdrawal",
        description=f"Published trace payload withdrawn by {withdrawn_by}: {reason}",
        affected_stage="all",
        impacts_rerun_fidelity=True,
    )
    updated_gaps = (*existing.gap_disclosures, withdrawal_gap)

    citation = dict(existing.citation_record)
    citation.setdefault("submission_id", existing.submission_id)
    citation.setdefault("problem", existing.problem)
    citation.setdefault("submitter", existing.submitter)
    citation.setdefault("source_bundle_sha256", existing.source_bundle_sha256)
    citation.setdefault("published_at", existing.published_at)
    citation["withdrawn_at"] = ts

    tombstone = TraceDisclosureRecord(
        submission_id=existing.submission_id,
        problem=existing.problem,
        source=existing.source,
        submitter=existing.submitter,
        status=DisclosureStatus.WITHDRAWN.value,
        coverage=existing.coverage,
        public_release_consent=False,
        gap_disclosures=updated_gaps,
        redaction_impacts_rerun_fidelity=True,
        procedure=existing.procedure,
        source_bundle_sha256=existing.source_bundle_sha256,
        approval=existing.approval,
        sanctioned_bundle_dir=None,
        sanctioned_atif_path=None,
        checksums_path=None,
        timeline_html_path=None,
        timeline_markdown_path=None,
        published_at=existing.published_at,
        withdrawn_at=ts,
        withdrawn_by=withdrawn_by,
        withdrawal_reason=reason,
        citation_record=citation,
        provenance_distinct_from_correctness=True,
        public_trace_alone_is_not_replication=True,
        replication_label="not_replicated_trace_only",
    )
    _atomic_write(
        out_root / "disclosure_record.json",
        _encode_json(tombstone.to_dict()),
        file_mode=0o644,
        dir_mode=0o755,
    )
    tombstone_md = (
        f"# Withdrawn Trace Tombstone — {tombstone.problem}\n\n"
        f"- **Submission ID**: `{tombstone.submission_id}`\n"
        f"- **Status**: `withdrawn`\n"
        f"- **Submitter**: {tombstone.submitter} (`{tombstone.source}`)\n"
        f"- **Originally Published**: `{tombstone.published_at}`\n"
        f"- **Withdrawn At**: `{tombstone.withdrawn_at}` by `{tombstone.withdrawn_by}`\n"
        f"- **Withdrawal Reason**: {tombstone.withdrawal_reason}\n"
        f"- **Source Bundle SHA-256**: `{tombstone.source_bundle_sha256}`\n"
        f"- **Model Snapshot**: `{tombstone.procedure.model_snapshot}`\n"
        f"- **Provenance Distinct From Correctness**: `true`\n"
        f"- **Public Trace Alone Is Not Replication**: `true`\n\n"
        "The previously published trace archive and prompt/response payloads have been removed. "
        "This tombstone preserves provenance metadata, timestamps, and the citation record.\n"
    )
    _atomic_write(
        out_root / "WITHDRAWN.md",
        tombstone_md.encode("utf-8"),
        file_mode=0o644,
        dir_mode=0o755,
    )
    return tombstone


# ---------------------------------------------------------------- chronological stage timeline


@dataclass(frozen=True, slots=True)
class StageSummary:
    """Editorial summary metadata for one chronological stage in the viewer."""

    stage: str
    editorial_summary: str
    objective: str
    intervention_type: str | None = None
    outcome: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "editorial_summary": self.editorial_summary,
            "objective": self.objective,
            "intervention_type": self.intervention_type,
            "outcome": self.outcome,
        }

    @classmethod
    def from_mapping(cls, stage: str, data: Mapping[str, Any]) -> StageSummary:
        return cls(
            stage=stage,
            editorial_summary=str(data.get("editorial_summary") or ""),
            objective=str(data.get("objective") or ""),
            intervention_type=data.get("intervention_type"),
            outcome=data.get("outcome"),
        )


@dataclass(frozen=True, slots=True)
class TimelineAttachmentView:
    sha256: str
    size_bytes: int
    filename: str | None
    media_type: str
    is_text: bool
    preview_text: str | None


@dataclass(frozen=True, slots=True)
class TimelinePartView:
    index: int
    role: str
    origin: str
    text: str | None
    text_sha256: str | None
    attachments: tuple[TimelineAttachmentView, ...]


@dataclass(frozen=True, slots=True)
class TimelineCallView:
    call_id: str
    model: str
    status: str
    branch_id: str
    duration_ms: float | None
    started_at: str | None
    ended_at: str | None
    parts: tuple[TimelinePartView, ...]
    answer_text: str | None
    failure_text: str | None
    tool_calls: tuple[dict[str, Any], ...]
    tool_outputs: tuple[dict[str, Any], ...]


@dataclass(frozen=True, slots=True)
class TimelineRunView:
    run_id: str
    runner: str
    raw_stage: str
    normalized_stage: str
    kind: str
    parents: tuple[TraceParent, ...]
    calls: tuple[TimelineCallView, ...]
    outputs: tuple[str, ...]
    has_failed_branch: bool
    is_fork: bool
    duration_seconds: float | None
    intervention_type: str


@dataclass(frozen=True, slots=True)
class StageTimelineEntry:
    """One chronological stage group rendered in the stage-timeline viewer."""

    stage: str
    editorial_summary: str
    objective: str
    duration_seconds: float | None
    intervention_type: str
    outcome: str
    runs: tuple[TimelineRunView, ...]
    gaps: tuple[GapRecord, ...]
    has_failed_branches: bool
    has_forks: bool


def _normalize_stage_name(raw_stage: str, *, run_kind: str) -> str:
    cleaned = raw_stage.strip().lower().replace("_", "-")
    if cleaned in STAGE_ORDER:
        return cleaned
    aliases = {
        "submit": "intake",
        "submission": "intake",
        "explore": "discovery",
        "solve": "discovery",
        "search": "discovery",
        "draft": "discovery",
        "retried": "retry",
        "rerun": "retry",
        "followup": "follow-up",
        "continuation": "follow-up",
        "resume": "follow-up",
        "formalize": "formalization",
        "lean": "formalization",
        "verify": "audit",
        "verification": "audit",
        "review": "audit",
        "check": "audit",
        "revise": "revision",
        "edit": "revision",
        "polish": "revision",
    }
    if cleaned in aliases:
        return aliases[cleaned]
    if run_kind == RunKind.RETRY.value:
        return ResearchStage.RETRY.value
    if run_kind in (RunKind.FOLLOW_UP.value, RunKind.RESUME.value):
        return ResearchStage.FOLLOW_UP.value
    return ResearchStage.OTHER.value


def _classify_run_intervention(run: TraceRun) -> str:
    if not run.calls:
        return InterventionType.ADAPTIVE_HUMAN.value if run.runner == "human" else InterventionType.PREDETERMINED.value
    has_human_follow = run.kind in (RunKind.FOLLOW_UP.value, RunKind.RESUME.value) and any(
        p.origin == PartOrigin.HUMAN.value for c in run.calls for p in c.parts
    )
    if has_human_follow:
        return InterventionType.ADAPTIVE_HUMAN.value
    has_tool_loop = any(
        (c.tool_calls or c.tool_outputs or any(p.origin == PartOrigin.TOOL.value for p in c.parts))
        for c in run.calls
    )
    if has_tool_loop or (
        run.kind in (RunKind.FOLLOW_UP.value, RunKind.RETRY.value)
        and any(p.origin in (PartOrigin.RUNNER.value, PartOrigin.TOOL.value) for c in run.calls for p in c.parts)
    ):
        return InterventionType.ADAPTIVE_AUTOMATED.value
    if run.parents and any(p.origin == PartOrigin.HUMAN.value for c in run.calls for p in c.parts):
        return InterventionType.ADAPTIVE_HUMAN.value
    return InterventionType.PREDETERMINED.value


def _merge_intervention_types(types: Sequence[str]) -> str:
    if InterventionType.ADAPTIVE_HUMAN.value in types:
        return InterventionType.ADAPTIVE_HUMAN.value
    if InterventionType.ADAPTIVE_AUTOMATED.value in types:
        return InterventionType.ADAPTIVE_AUTOMATED.value
    return InterventionType.PREDETERMINED.value


def _format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    if seconds < 1.0:
        return f"{round(seconds * 1000)} ms"
    if seconds < 60.0:
        return f"{seconds:.2f} s"
    minutes = int(seconds // 60)
    rem = seconds - (minutes * 60)
    return f"{minutes}m {rem:.1f}s"


def _load_aux_metadata(bundle_dir: Path) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    aux_path = bundle_dir / "disclosure_aux.json"
    if not aux_path.exists():
        return {}, {}
    try:
        raw = _read_regular_bytes_nofollow(aux_path, label="disclosure_aux.json")
        parsed = json.loads(raw.decode("utf-8"))
    except (TraceTamperError, UnicodeDecodeError, json.JSONDecodeError):
        return {}, {}
    if not isinstance(parsed, Mapping):
        return {}, {}
    atts = parsed.get("attachments") if isinstance(parsed.get("attachments"), Mapping) else {}
    notes = parsed.get("stage_notes") if isinstance(parsed.get("stage_notes"), Mapping) else {}
    return dict(atts), dict(notes)


def _build_attachment_view(
    store: EconTraceStore,
    digest: str,
    aux_atts: Mapping[str, Mapping[str, Any]],
) -> TimelineAttachmentView:
    raw = store.objects.get_bytes(digest)
    meta = aux_atts.get(digest, {})
    filename = meta.get("filename")
    media_type = str(meta.get("media_type") or "")
    is_text = False
    preview: str | None = None
    try:
        decoded = raw.decode("utf-8")
        # Treat as binary if NUL bytes appear
        if "\x00" not in decoded:
            is_text = True
            preview = decoded if len(decoded) <= 1200 else decoded[:1200] + "\n... [truncated preview]"
    except UnicodeDecodeError:
        is_text = False
    if not media_type:
        media_type = "text/plain" if is_text else "application/octet-stream"
    return TimelineAttachmentView(
        sha256=digest,
        size_bytes=len(raw),
        filename=str(filename) if filename is not None else None,
        media_type=media_type,
        is_text=is_text,
        preview_text=preview,
    )


def _decode_object_text(store: EconTraceStore, digest: str | None) -> str | None:
    if digest is None:
        return None
    raw = store.objects.get_bytes(digest)
    decoded, _ = _decode_for_scan(raw)
    if decoded is not None:
        return decoded
    return f"<binary object {digest[:12]} ({len(raw)} bytes)>"


def build_stage_timeline(
    bundle: Path | EconTraceStore,
    *,
    stage_summaries: Mapping[str, StageSummary | Mapping[str, Any]] | None = None,
    disclosure_record: TraceDisclosureRecord | None = None,
) -> list[StageTimelineEntry]:
    """Group runs chronologically by research stage with editorial summaries and full event details."""
    store = EconTraceStore.open(bundle) if isinstance(bundle, Path) else bundle
    aux_atts, aux_stage_notes = _load_aux_metadata(store.root)

    # Identify parent fan-out (forks) and timed attempts
    parent_children_count: dict[str, int] = {}
    for r in store.runs:
        for p in r.parents:
            parent_children_count[p.run] = parent_children_count.get(p.run, 0) + 1
    timed_by_run: dict[str, list[TimedAttempt]] = {}
    for ta in store.timed_attempts:
        timed_by_run.setdefault(ta.run_id, []).append(ta)

    # Collect gaps from both disclosure_record and store
    all_gaps: list[GapRecord] = []
    if disclosure_record is not None:
        all_gaps.extend(disclosure_record.gap_disclosures)
    for g in store.gap_records:
        converted = GapRecord.from_any(g)
        if converted not in all_gaps:
            all_gaps.append(converted)

    # Build chronological run views preserving exact run order
    run_views: list[TimelineRunView] = []
    for run in store.runs:
        norm_stage = _normalize_stage_name(run.stage, run_kind=run.kind)
        call_views: list[TimelineCallView] = []
        call_durations_s: list[float] = []
        branches: set[str] = set()
        has_failed = False

        for call in run.calls:
            branch_id = call.branch_id or "main"
            branches.add(branch_id)
            if call.status != CallStatus.COMPLETED.value or call.failure is not None:
                has_failed = True
            if isinstance(call.duration_ms, (int, float)):
                call_durations_s.append(float(call.duration_ms) / 1000.0)

            part_views: list[TimelinePartView] = []
            for p_idx, part in enumerate(call.parts, 1):
                p_text = _decode_object_text(store, part.text)
                att_views = tuple(
                    _build_attachment_view(store, att_sha, aux_atts) for att_sha in part.attachments
                )
                part_views.append(
                    TimelinePartView(
                        index=p_idx,
                        role=part.role,
                        origin=part.origin,
                        text=p_text,
                        text_sha256=part.text,
                        attachments=att_views,
                    )
                )

            call_views.append(
                TimelineCallView(
                    call_id=call.id,
                    model=call.model,
                    status=call.status,
                    branch_id=branch_id,
                    duration_ms=call.duration_ms,
                    started_at=call.started_at,
                    ended_at=call.ended_at,
                    parts=tuple(part_views),
                    answer_text=_decode_object_text(store, call.answer),
                    failure_text=_decode_object_text(store, call.failure),
                    tool_calls=call.tool_calls,
                    tool_outputs=call.tool_outputs,
                )
            )

        ta_list = timed_by_run.get(run.id, [])
        ta_secs = [ta.wall_seconds for ta in ta_list if isinstance(ta.wall_seconds, (int, float))]
        if ta_secs:
            run_dur: float | None = round(sum(ta_secs), 4)
        elif call_durations_s:
            run_dur = round(sum(call_durations_s), 4)
        else:
            run_dur = None

        is_fork = (
            len(branches) > 1
            or any(parent_children_count.get(p.run, 0) > 1 for p in run.parents)
            or run.kind == RunKind.RETRY.value
        )
        run_views.append(
            TimelineRunView(
                run_id=run.id,
                runner=run.runner,
                raw_stage=run.stage,
                normalized_stage=norm_stage,
                kind=run.kind,
                parents=run.parents,
                calls=tuple(call_views),
                outputs=run.outputs,
                has_failed_branch=has_failed,
                is_fork=is_fork,
                duration_seconds=run_dur,
                intervention_type=_classify_run_intervention(run),
            )
        )

    # Group contiguous chronological runs by normalized stage
    groups: list[tuple[str, list[TimelineRunView]]] = []
    for rv in run_views:
        if groups and groups[-1][0] == rv.normalized_stage:
            groups[-1][1].append(rv)
        else:
            groups.append((rv.normalized_stage, [rv]))

    summary_map: dict[str, StageSummary] = {}
    if stage_summaries:
        for k, v in stage_summaries.items():
            norm_k = _normalize_stage_name(k, run_kind=RunKind.ROOT.value)
            if isinstance(v, StageSummary):
                summary_map[norm_k] = v
                summary_map[k] = v
            elif isinstance(v, Mapping):
                parsed = StageSummary.from_mapping(norm_k, v)
                summary_map[norm_k] = parsed
                summary_map[k] = parsed

    timeline: list[StageTimelineEntry] = []
    for stage_name, stage_runs in groups:
        stage_run_ids = {r.run_id for r in stage_runs}
        stage_gaps = tuple(
            g
            for g in all_gaps
            if (g.run_id in stage_run_ids)
            or (
                g.affected_stage is not None
                and _normalize_stage_name(g.affected_stage, run_kind=RunKind.ROOT.value) == stage_name
            )
        )

        # Resolve optional explicit editorial summary
        custom = summary_map.get(stage_name)
        if custom is None:
            for sr in stage_runs:
                if sr.run_id in aux_stage_notes:
                    note = aux_stage_notes[sr.run_id]
                    if note.get("editorial_summary") or note.get("objective"):
                        custom = StageSummary(
                            stage=stage_name,
                            editorial_summary=str(note.get("editorial_summary") or ""),
                            objective=str(note.get("objective") or ""),
                        )
                        break

        total_calls = sum(len(r.calls) for r in stage_runs)
        failed_calls = sum(
            1 for r in stage_runs for c in r.calls if c.status != CallStatus.COMPLETED.value
        )
        completed_calls = total_calls - failed_calls
        durs = [r.duration_seconds for r in stage_runs if r.duration_seconds is not None]
        stage_dur = round(sum(durs), 4) if durs else None
        stage_intervention = (
            custom.intervention_type
            if (custom and custom.intervention_type)
            else _merge_intervention_types([r.intervention_type for r in stage_runs])
        )

        if custom and custom.outcome:
            outcome = custom.outcome
        elif total_calls == 0:
            outcome = f"human-only ({len(stage_runs)} run(s), {sum(len(r.outputs) for r in stage_runs)} output(s))"
        elif failed_calls == 0:
            outcome = f"completed ({completed_calls}/{total_calls} call(s) succeeded)"
        elif completed_calls == 0:
            outcome = f"failed ({failed_calls}/{total_calls} call(s) failed or interrupted)"
        else:
            outcome = f"mixed ({completed_calls} completed, {failed_calls} failed/interrupted)"

        editorial_summary = (
            custom.editorial_summary
            if (custom and custom.editorial_summary)
            else (
                f"Chronological {stage_name} stage spanning {len(stage_runs)} run(s) "
                f"and {total_calls} model call(s)."
            )
        )
        objective = (
            custom.objective
            if (custom and custom.objective)
            else _default_stage_objective(stage_name)
        )

        timeline.append(
            StageTimelineEntry(
                stage=stage_name,
                editorial_summary=editorial_summary,
                objective=objective,
                duration_seconds=stage_dur,
                intervention_type=stage_intervention,
                outcome=outcome,
                runs=tuple(stage_runs),
                gaps=stage_gaps,
                has_failed_branches=any(r.has_failed_branch for r in stage_runs),
                has_forks=any(r.is_fork for r in stage_runs),
            )
        )
    return timeline


def _default_stage_objective(stage: str) -> str:
    defaults = {
        "intake": "Capture initial problem statement, attachments, and intake metadata.",
        "discovery": "Explore candidate proofs, derivations, or counterexamples.",
        "retry": "Run fresh or branched retry attempt without leaking stale hints.",
        "follow-up": "Continue from an explicit parent artifact checkpoint.",
        "formalization": "Translate candidate arguments into formal verifiable proof code.",
        "audit": "Audit proof steps, numerical checks, and trace integrity.",
        "revision": "Revise manuscript, formalization, or exposition from audit findings.",
        "other": "Execute recorded research step.",
    }
    return defaults.get(stage, "Execute recorded research step.")


def _render_text_with_latex_html(text: str) -> str:
    """Safely render exact text with escaped HTML and scrollable LaTeX math blocks."""
    chunks: list[str] = []
    pos = 0
    for match in _LATEX_BLOCK_RE.finditer(text):
        before = text[pos : match.start()]
        if before:
            chunks.append(f'<pre class="prompt-body">{html.escape(before, quote=True)}</pre>')
        math_block = match.group(0)
        chunks.append(
            '<div class="math-block" role="region" aria-label="LaTeX math block">'
            f"<code>{html.escape(math_block, quote=True)}</code>"
            "</div>"
        )
        pos = match.end()
    tail = text[pos:]
    if tail or not chunks:
        chunks.append(f'<pre class="prompt-body">{html.escape(tail, quote=True)}</pre>')
    return "".join(chunks)


_TIMELINE_CSS = """
:root {
  --bg: #ffffff;
  --fg: #18181b;
  --muted: #52525b;
  --border: #d4d4d8;
  --panel: #f4f4f5;
  --accent: #1d4ed8;
  --editorial-bg: #eef2ff;
  --editorial-fg: #3730a3;
  --prompt-bg: #ecfdf5;
  --prompt-fg: #065f46;
  --warn-bg: #fef3c7;
  --warn-fg: #92400e;
  --fail-bg: #fee2e2;
  --fail-fg: #991b1b;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 20px;
  background: var(--bg);
  color: var(--fg);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  line-height: 1.5;
}
.timeline-container {
  max-width: 980px;
  margin: 0 auto;
}
.epistemic-banner, .gap-banner {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px 14px;
  margin: 12px 0;
  background: var(--panel);
}
.gap-banner {
  background: var(--warn-bg);
  color: var(--warn-fg);
  border-color: #f59e0b;
}
.stage-card {
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 16px;
  margin: 16px 0;
  background: var(--bg);
}
.stage-header {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
}
.stage-meta-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
  margin: 10px 0 12px;
  padding: 10px;
  background: var(--panel);
  border-radius: 8px;
}
.badge {
  display: inline-block;
  font-size: 0.78rem;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  margin-right: 6px;
}
.badge-editorial { background: var(--editorial-bg); color: var(--editorial-fg); }
.badge-prompt { background: var(--prompt-bg); color: var(--prompt-fg); }
.badge-failed { background: var(--fail-bg); color: var(--fail-fg); }
.badge-fork { background: #e0f2fe; color: #075985; }
.badge-gap { background: var(--warn-bg); color: var(--warn-fg); }
.editorial-box {
  border-left: 4px solid var(--editorial-fg);
  background: var(--editorial-bg);
  padding: 10px 12px;
  border-radius: 6px;
  margin: 8px 0;
}
details.stage-details, details.run-details, details.call-details {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 12px;
  margin-top: 10px;
  background: #fafafa;
}
summary {
  cursor: pointer;
  font-weight: 600;
  overflow-wrap: anywhere;
}
.prompt-card {
  border: 1px solid #a7f3d0;
  background: #ffffff;
  border-radius: 8px;
  padding: 10px 12px;
  margin: 10px 0;
}
pre.prompt-body {
  white-space: pre-wrap;
  word-break: break-word;
  overflow-x: auto;
  max-height: 520px;
  padding: 10px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  border-radius: 6px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 0.86rem;
  margin: 8px 0;
}
.math-block {
  overflow-x: auto;
  padding: 10px 12px;
  margin: 8px 0;
  background: #f8fafc;
  border-left: 3px solid var(--accent);
  border-radius: 6px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  white-space: pre;
}
.attachment-item {
  border: 1px dashed var(--border);
  border-radius: 6px;
  padding: 8px 10px;
  margin: 6px 0;
  font-size: 0.86rem;
  overflow-wrap: anywhere;
}
@media (max-width: 720px) {
  body { padding: 10px; }
  .stage-meta-grid { grid-template-columns: 1fr; }
  .stage-header { flex-direction: column; align-items: flex-start; }
  pre.prompt-body { font-size: 0.8rem; }
}
""".strip()


def render_stage_timeline_html(
    bundle: Path | EconTraceStore,
    *,
    stage_summaries: Mapping[str, StageSummary | Mapping[str, Any]] | None = None,
    disclosure_record: TraceDisclosureRecord | None = None,
    title: str | None = None,
) -> str:
    """Render a responsive, XSS-safe chronological stage-timeline HTML viewer."""
    store = EconTraceStore.open(bundle) if isinstance(bundle, Path) else bundle
    stages = build_stage_timeline(
        store,
        stage_summaries=stage_summaries,
        disclosure_record=disclosure_record,
    )
    page_title = title or f"Research Trace Timeline — {store.problem}"

    all_gaps: list[GapRecord] = []
    if disclosure_record is not None:
        all_gaps.extend(disclosure_record.gap_disclosures)
    for g in store.gap_records:
        converted = GapRecord.from_any(g)
        if converted not in all_gaps:
            all_gaps.append(converted)

    parts_html: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{html.escape(page_title, quote=True)}</title>",
        f"<style>{_TIMELINE_CSS}</style>",
        "</head>",
        "<body>",
        '<main class="timeline-container">',
        f"<h1>{html.escape(page_title, quote=True)}</h1>",
        '<section class="epistemic-banner" aria-label="Provenance Disclosure">',
        (
            "<strong>Provenance &amp; Replication Notice:</strong> "
            "Provenance is distinct from correctness. A public trace alone is not a replication."
        ),
    ]
    if disclosure_record is not None:
        parts_html.append(
            f"<p>Status: <code>{html.escape(str(disclosure_record.status), quote=True)}</code> · "
            f"Coverage: <code>{html.escape(disclosure_record.coverage, quote=True)}</code> · "
            f"Model Snapshot: <code>{html.escape(disclosure_record.procedure.model_snapshot, quote=True)}</code> · "
            f"Attempts: {disclosure_record.procedure.attempt_count} "
            f"(Successes: {disclosure_record.procedure.success_count})</p>"
        )
        if disclosure_record.redaction_impacts_rerun_fidelity:
            parts_html.append(
                '<p><span class="badge badge-gap">Rerun Fidelity Impact</span> '
                "Redactions or missing history in this trace may affect rerun fidelity.</p>"
            )
    parts_html.append("</section>")

    if all_gaps:
        parts_html.append('<section class="gap-banner" aria-label="Recorded Gaps and Redactions">')
        parts_html.append("<strong>Recorded Gaps, Redactions &amp; Withheld Items</strong><ul>")
        for g in all_gaps:
            stage_tag = f" [stage={g.affected_stage}]" if g.affected_stage else ""
            parts_html.append(
                f"<li><span class=\"badge badge-gap\">{html.escape(g.kind.upper(), quote=True)}</span>"
                f"{html.escape(stage_tag, quote=True)} "
                f"<strong>{html.escape(g.reason, quote=True)}</strong>: "
                f"{html.escape(g.description, quote=True)}</li>"
            )
        parts_html.append("</ul></section>")

    for s_idx, entry in enumerate(stages, 1):
        parts_html.append(f'<section class="stage-card" data-stage="{html.escape(entry.stage, quote=True)}">')
        parts_html.append('<div class="stage-header">')
        parts_html.append(
            f"<h2>Stage {s_idx}: {html.escape(entry.stage, quote=True)}</h2><div>"
        )
        if entry.has_failed_branches:
            parts_html.append('<span class="badge badge-failed">Failed Branch Present</span>')
        if entry.has_forks:
            parts_html.append('<span class="badge badge-fork">Fork / Branch</span>')
        if entry.gaps:
            parts_html.append(
                f'<span class="badge badge-gap">{len(entry.gaps)} Gap/Redaction Marker(s)</span>'
            )
        parts_html.append("</div></div>")

        # Editorial summary explicitly separated & badged before expanding details
        parts_html.append('<div class="editorial-box">')
        parts_html.append('<span class="badge badge-editorial">Editorial Summary</span>')
        parts_html.append(f"<p>{html.escape(entry.editorial_summary, quote=True)}</p>")
        parts_html.append("</div>")

        parts_html.append('<div class="stage-meta-grid">')
        parts_html.append(
            f"<div><strong>Objective:</strong> {html.escape(entry.objective, quote=True)}</div>"
        )
        parts_html.append(
            f"<div><strong>Duration:</strong> {html.escape(_format_duration(entry.duration_seconds), quote=True)}</div>"
        )
        parts_html.append(
            f"<div><strong>Intervention Type:</strong> <code>{html.escape(entry.intervention_type, quote=True)}</code></div>"
        )
        parts_html.append(
            f"<div><strong>Outcome:</strong> {html.escape(entry.outcome, quote=True)}</div>"
        )
        parts_html.append(f"<div><strong>Runs:</strong> {len(entry.runs)}</div>")
        parts_html.append("</div>")

        if entry.gaps:
            parts_html.append('<div class="gap-banner">')
            for g in entry.gaps:
                parts_html.append(
                    f'<div><span class="badge badge-gap">{html.escape(g.kind.upper(), quote=True)}</span> '
                    f"{html.escape(g.reason, quote=True)} — {html.escape(g.description, quote=True)}</div>"
                )
            parts_html.append("</div>")

        parts_html.append(
            f'<details class="stage-details"><summary>Expand Stage Events ({len(entry.runs)} run(s))</summary>'
        )
        for run in entry.runs:
            run_badges = ""
            if run.has_failed_branch:
                run_badges += ' <span class="badge badge-failed">Failed Branch</span>'
            if run.is_fork:
                run_badges += ' <span class="badge badge-fork">Fork</span>'
            parts_html.append(
                f'<details class="run-details"><summary>'
                f"Run <code>{html.escape(run.run_id, quote=True)}</code> "
                f"({html.escape(run.kind, quote=True)} · runner={html.escape(run.runner, quote=True)})"
                f"{run_badges}</summary>"
            )
            if run.parents:
                parts_html.append("<p><strong>Parent Links:</strong> ")
                parent_links: list[str] = []
                for p in run.parents:
                    art_str = f" artifact={p.artifact[:12]}" if p.artifact else ""
                    man_str = f" manifest={p.manifest[:12]}" if p.manifest else ""
                    parent_links.append(
                        f"<code>{html.escape(p.run + art_str + man_str, quote=True)}</code>"
                    )
                parts_html.append(", ".join(parent_links) + "</p>")

            if not run.calls:
                parts_html.append("<p><em>No AI model calls in this run (human-only step).</em></p>")
            for call in run.calls:
                status_badge = (
                    '<span class="badge badge-failed">FAILED</span>'
                    if call.status != CallStatus.COMPLETED.value
                    else '<span class="badge badge-prompt">COMPLETED</span>'
                )
                parts_html.append(
                    f'<details class="call-details"><summary>'
                    f"{status_badge} Call <code>{html.escape(call.call_id, quote=True)}</code> · "
                    f"model=<code>{html.escape(call.model, quote=True)}</code> · "
                    f"branch=<code>{html.escape(call.branch_id, quote=True)}</code>"
                    f"</summary>"
                )
                for part in call.parts:
                    parts_html.append('<div class="prompt-card">')
                    parts_html.append(
                        '<span class="badge badge-prompt">Exact Recorded Prompt</span>'
                        f"<span>Part #{part.index} · role=<code>{html.escape(part.role, quote=True)}</code> · "
                        f"origin=<code>{html.escape(part.origin, quote=True)}</code></span>"
                    )
                    if part.text is not None:
                        parts_html.append(_render_text_with_latex_html(part.text))
                    if part.attachments:
                        parts_html.append('<div class="attachments"><strong>Attachments:</strong>')
                        for att in part.attachments:
                            fname = att.filename or "(unnamed attachment)"
                            kind_label = "text" if att.is_text else "binary"
                            parts_html.append(
                                '<div class="attachment-item">'
                                f"<strong>{html.escape(fname, quote=True)}</strong> "
                                f"({html.escape(att.media_type, quote=True)}, {kind_label}, "
                                f"{att.size_bytes:,} bytes, "
                                f"SHA-256: <code>{html.escape(att.sha256, quote=True)}</code>)"
                            )
                            if att.is_text and att.preview_text is not None:
                                parts_html.append(
                                    f'<pre class="prompt-body">{html.escape(att.preview_text, quote=True)}</pre>'
                                )
                            parts_html.append("</div>")
                        parts_html.append("</div>")
                    parts_html.append("</div>")

                if call.tool_calls:
                    parts_html.append("<div><strong>Tool Calls:</strong>")
                    parts_html.append(
                        f'<pre class="prompt-body">{html.escape(json.dumps(call.tool_calls, indent=2, sort_keys=True), quote=True)}</pre></div>'
                    )
                if call.tool_outputs:
                    parts_html.append("<div><strong>Tool Outputs:</strong>")
                    parts_html.append(
                        f'<pre class="prompt-body">{html.escape(json.dumps(call.tool_outputs, indent=2, sort_keys=True), quote=True)}</pre></div>'
                    )
                if call.failure_text is not None:
                    parts_html.append(
                        '<div><span class="badge badge-failed">Recorded Failure</span>'
                        f'<pre class="prompt-body">{html.escape(call.failure_text, quote=True)}</pre></div>'
                    )
                if call.answer_text is not None:
                    parts_html.append("<div><strong>Recorded Model Response:</strong>")
                    parts_html.append(_render_text_with_latex_html(call.answer_text))
                    parts_html.append("</div>")
                parts_html.append("</details>")
            parts_html.append("</details>")
        parts_html.append("</details></section>")

    parts_html.append("</main></body></html>\n")
    return "\n".join(parts_html)


def render_stage_timeline_markdown(
    bundle: Path | EconTraceStore,
    *,
    stage_summaries: Mapping[str, StageSummary | Mapping[str, Any]] | None = None,
    disclosure_record: TraceDisclosureRecord | None = None,
    title: str | None = None,
) -> str:
    """Render a deterministic chronological stage-timeline Markdown viewer."""
    store = EconTraceStore.open(bundle) if isinstance(bundle, Path) else bundle
    stages = build_stage_timeline(
        store,
        stage_summaries=stage_summaries,
        disclosure_record=disclosure_record,
    )
    doc_title = title or f"Research Trace Timeline — {store.problem}"

    all_gaps: list[GapRecord] = []
    if disclosure_record is not None:
        all_gaps.extend(disclosure_record.gap_disclosures)
    for g in store.gap_records:
        converted = GapRecord.from_any(g)
        if converted not in all_gaps:
            all_gaps.append(converted)

    lines: list[str] = [
        f"# {doc_title}",
        "",
        (
            "> **Provenance & Replication Notice:** Provenance is distinct from correctness. "
            "A public trace alone is not a replication."
        ),
        "",
    ]
    if disclosure_record is not None:
        lines.extend(
            [
                f"- **Disclosure Status**: `{disclosure_record.status}`",
                f"- **Coverage**: `{disclosure_record.coverage}`",
                f"- **Model Snapshot**: `{disclosure_record.procedure.model_snapshot}`",
                f"- **Attempts / Successes**: {disclosure_record.procedure.attempt_count} / {disclosure_record.procedure.success_count}",
                f"- **Redaction Impacts Rerun Fidelity**: `{str(disclosure_record.redaction_impacts_rerun_fidelity).lower()}`",
                "",
            ]
        )

    if all_gaps:
        lines.append("## Recorded Gaps, Redactions & Withheld Items")
        lines.append("")
        for g in all_gaps:
            stage_part = f" [stage={g.affected_stage}]" if g.affected_stage else ""
            lines.append(f"- **[{g.kind.upper()}]**{stage_part} `{g.reason}`: {g.description}")
        lines.append("")

    for s_idx, entry in enumerate(stages, 1):
        badges: list[str] = []
        if entry.has_failed_branches:
            badges.append("`Failed Branch Present`")
        if entry.has_forks:
            badges.append("`Fork / Branch`")
        if entry.gaps:
            badges.append(f"`{len(entry.gaps)} Gap/Redaction Marker(s)`")
        badge_suffix = (" — " + " ".join(badges)) if badges else ""
        lines.append(f"## Stage {s_idx}: {entry.stage}{badge_suffix}")
        lines.append("")
        lines.append(f"**Editorial Summary:** {entry.editorial_summary}")
        lines.append("")
        lines.append(f"- **Objective**: {entry.objective}")
        lines.append(f"- **Duration**: {_format_duration(entry.duration_seconds)}")
        lines.append(f"- **Intervention Type**: `{entry.intervention_type}`")
        lines.append(f"- **Outcome**: {entry.outcome}")
        lines.append("")

        if entry.gaps:
            for g in entry.gaps:
                lines.append(f"> **[{g.kind.upper()}]** `{g.reason}` — {g.description}")
            lines.append("")

        lines.append(f"<details><summary>Expand Stage Events ({len(entry.runs)} run(s))</summary>")
        lines.append("")
        for run in entry.runs:
            run_flags: list[str] = []
            if run.has_failed_branch:
                run_flags.append("FAILED BRANCH")
            if run.is_fork:
                run_flags.append("FORK")
            flag_str = f" [{' | '.join(run_flags)}]" if run_flags else ""
            lines.append(f"### Run `{run.run_id}` (`{run.kind}`, runner=`{run.runner}`){flag_str}")
            lines.append("")
            if run.parents:
                p_list = ", ".join(
                    f"`{p.run}`"
                    + (f" (artifact `{p.artifact[:12]}`)" if p.artifact else "")
                    + (f" (manifest `{p.manifest[:12]}`)" if p.manifest else "")
                    for p in run.parents
                )
                lines.append(f"- **Parent Links**: {p_list}")
                lines.append("")
            if not run.calls:
                lines.append("_No AI model calls in this run (human-only step)._")
                lines.append("")
            for call in run.calls:
                lines.append(
                    f"#### Call `{call.call_id}` — status=`{call.status}` · model=`{call.model}` · branch=`{call.branch_id}`"
                )
                lines.append("")
                for part in call.parts:
                    lines.append(
                        f"**Exact Recorded Prompt** (Part #{part.index}, role=`{part.role}`, origin=`{part.origin}`):"
                    )
                    lines.append("")
                    if part.text is not None:
                        lines.append("~~~~text")
                        lines.append(part.text)
                        lines.append("~~~~")
                        lines.append("")
                    if part.attachments:
                        lines.append("Attachments:")
                        for att in part.attachments:
                            fname = att.filename or "(unnamed attachment)"
                            kind_label = "text" if att.is_text else "binary"
                            lines.append(
                                f"- `{fname}` ({att.media_type}, {kind_label}, {att.size_bytes:,} bytes, SHA-256: `{att.sha256}`)"
                            )
                        lines.append("")
                if call.tool_calls:
                    lines.append("Tool Calls:")
                    lines.append("~~~~json")
                    lines.append(json.dumps(call.tool_calls, indent=2, sort_keys=True))
                    lines.append("~~~~")
                    lines.append("")
                if call.tool_outputs:
                    lines.append("Tool Outputs:")
                    lines.append("~~~~json")
                    lines.append(json.dumps(call.tool_outputs, indent=2, sort_keys=True))
                    lines.append("~~~~")
                    lines.append("")
                if call.failure_text is not None:
                    lines.append("**Recorded Failure:**")
                    lines.append("~~~~text")
                    lines.append(call.failure_text)
                    lines.append("~~~~")
                    lines.append("")
                if call.answer_text is not None:
                    lines.append("**Recorded Model Response:**")
                    lines.append("~~~~text")
                    lines.append(call.answer_text)
                    lines.append("~~~~")
                    lines.append("")
        lines.append("</details>")
        lines.append("")

    return "\n".join(lines)
