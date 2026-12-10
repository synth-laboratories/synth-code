"""Enums, typed errors, bounds, and scope policy for TracePress (SYN-6641)."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

__all__ = (
    "ANALYZER_VERSION",
    "DEFAULT_LIMITS",
    "GLYPH_PAYLOAD_SCHEMA",
    "STEP_REF_SCHEMA",
    "TRACEPRESS_SCHEMA",
    "AnalysisLimits",
    "AnalysisScope",
    "FailureCategory",
    "FindingProvenance",
    "OversizePolicy",
    "Severity",
    "SourceStatus",
    "StageName",
    "StageStatus",
    "TracePressError",
    "TracePressErrorCode",
    "require_finite_float",
    "validate_provider_route",
)

TRACEPRESS_SCHEMA = "synth.tracepress-report.v1"
STEP_REF_SCHEMA = "synth.tracepress-step-ref.v1"
GLYPH_PAYLOAD_SCHEMA = "synth.tracepress-glyph.v1"
ANALYZER_VERSION = "1.0.0"
SHOAL_PROVIDER_ROUTE = "synth-shoal"
MAX_MODEL_CALLS = 32


class TracePressErrorCode(StrEnum):
    PATH_OUTSIDE_ROOT = "path_outside_root"
    SYMLINK_REFUSED = "symlink_refused"
    NOT_REGULAR_FILE = "not_regular_file"
    FILE_NOT_FOUND = "file_not_found"
    FILE_TOO_LARGE = "file_too_large"
    TOTAL_BYTES_EXCEEDED = "total_bytes_exceeded"
    TOO_MANY_FILES = "too_many_files"
    TOO_MANY_RECORDS = "too_many_records"
    LINE_TOO_LARGE = "line_too_large"
    MALFORMED_TRACE = "malformed_trace"
    UNSUPPORTED_FORMAT = "unsupported_format"
    INVALID_STEP_REF = "invalid_step_ref"
    STEP_NOT_FOUND = "step_not_found"
    PROVIDER_FORBIDDEN = "provider_forbidden"
    INVALID_LIMITS = "invalid_limits"
    INVALID_SCOPE = "invalid_scope"
    APPROVAL_REQUIRED = "approval_required"
    CACHE_CORRUPT = "cache_corrupt"
    MODEL_CALL_LIMIT = "model_call_limit"
    MODEL_DEPENDENCY_MISSING = "model_dependency_missing"
    MODEL_REQUEST_FAILED = "model_request_failed"
    MODEL_RESPONSE_INVALID = "model_response_invalid"


class TracePressError(ValueError):
    """Typed fail-closed error raised at TracePress boundaries."""

    def __init__(self, code: TracePressErrorCode, subject: str, detail: str) -> None:
        self.code = code
        self.subject = subject
        self.detail = detail
        super().__init__(f"{code.value} ({subject}): {detail}")

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code.value, "subject": self.subject, "detail": self.detail}


class FailureCategory(StrEnum):
    TOOL_ERROR_LOOP = "tool_error_loop"
    TIMEOUT_DEADLINE = "timeout_deadline"
    CREDENTIAL_QUOTA = "credential_quota"
    REWARD_REGRESSION = "reward_regression"
    MALFORMED_OUTPUT = "malformed_output"
    ASSERTION_EXIT_FAILURE = "assertion_exit_failure"
    TRUNCATION_CONTEXT_CAP = "truncation_context_cap"


class Severity(StrEnum):
    CRITICAL = "critical"
    WARNING = "warning"
    INFO = "info"


class FindingProvenance(StrEnum):
    DETERMINISTIC_RULE = "deterministic_rule"
    MODEL_FINDING = "model_finding"


class SourceStatus(StrEnum):
    FRESH = "fresh"
    STALE = "stale"
    MISSING = "missing"
    CORRUPT = "corrupt"
    OVERSIZED = "oversized"


class StageName(StrEnum):
    DISCOVER = "discover"
    PARSE = "parse"
    MAP = "map"
    REDUCE = "reduce"
    PROJECT = "project"


class StageStatus(StrEnum):
    COMPLETED = "completed"
    CACHED = "cached"
    SKIPPED = "skipped"
    DEGRADED = "degraded"
    FAILED = "failed"


class OversizePolicy(StrEnum):
    REFUSE = "refuse"
    TRUNCATE = "truncate"


def _require_pos_int(value: int, name: str, *, allow_zero: bool = False) -> None:
    floor = 0 if allow_zero else 1
    if type(value) is not int or value < floor:
        raise TracePressError(
            TracePressErrorCode.INVALID_LIMITS, name, f"must be an integer >= {floor}"
        )


def require_finite_float(value: float | None, name: str) -> None:
    if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
        raise TracePressError(
            TracePressErrorCode.INVALID_LIMITS, name, f"must be a finite number, got {value!r}"
        )


@dataclass(frozen=True, slots=True)
class AnalysisLimits:
    """Explicit bounded resource limits shared across discovery, reading, and projection."""

    max_file_bytes: int = 8 * 1024 * 1024
    max_total_bytes: int = 32 * 1024 * 1024
    max_files: int = 256
    max_records_per_file: int = 10_000
    max_line_bytes: int = 512 * 1024
    max_findings: int = 256
    max_snippet_chars: int = 280
    max_context_window: int = 16
    max_context_bytes: int = 32 * 1024
    max_cache_entry_bytes: int = 2 * 1024 * 1024
    max_state_findings: int = 16
    max_state_clusters: int = 8
    max_state_payload_bytes: int = 32 * 1024
    tool_loop_threshold: int = 3
    reward_drop_threshold: float = 0.2
    reward_drop_ratio: float = 0.25
    stale_after_seconds: float | None = None

    def __post_init__(self) -> None:
        for field_name in (
            "max_file_bytes",
            "max_total_bytes",
            "max_files",
            "max_records_per_file",
            "max_line_bytes",
            "max_findings",
            "max_snippet_chars",
            "max_context_bytes",
            "max_cache_entry_bytes",
            "max_state_findings",
            "max_state_clusters",
            "max_state_payload_bytes",
            "tool_loop_threshold",
        ):
            _require_pos_int(getattr(self, field_name), field_name)
        _require_pos_int(self.max_context_window, "max_context_window", allow_zero=True)
        if self.max_total_bytes < self.max_file_bytes:
            raise TracePressError(
                TracePressErrorCode.INVALID_LIMITS,
                "max_total_bytes",
                "must be >= max_file_bytes",
            )
        if self.tool_loop_threshold < 2:
            raise TracePressError(
                TracePressErrorCode.INVALID_LIMITS, "tool_loop_threshold", "must be >= 2"
            )
        require_finite_float(self.reward_drop_threshold, "reward_drop_threshold")
        require_finite_float(self.reward_drop_ratio, "reward_drop_ratio")
        if self.reward_drop_threshold <= 0 or not (0 < self.reward_drop_ratio <= 1.0):
            raise TracePressError(
                TracePressErrorCode.INVALID_LIMITS,
                "reward_drop_threshold",
                "threshold must be > 0 and ratio in (0, 1]",
            )
        require_finite_float(self.stale_after_seconds, "stale_after_seconds")
        if self.stale_after_seconds is not None and self.stale_after_seconds < 0:
            raise TracePressError(
                TracePressErrorCode.INVALID_LIMITS, "stale_after_seconds", "must be >= 0"
            )

    def fingerprint(self) -> str:
        payload = {
            "max_file_bytes": self.max_file_bytes,
            "max_records_per_file": self.max_records_per_file,
            "max_line_bytes": self.max_line_bytes,
            "max_findings": self.max_findings,
            "max_snippet_chars": self.max_snippet_chars,
            "tool_loop_threshold": self.tool_loop_threshold,
            "reward_drop_threshold": self.reward_drop_threshold,
            "reward_drop_ratio": self.reward_drop_ratio,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]


DEFAULT_LIMITS = AnalysisLimits()


def validate_provider_route(provider_route: str, model: str | None) -> None:
    """Refuse OpenRouter routes/models per standing Synth Code provider policy."""
    if not isinstance(provider_route, str) or not provider_route.strip():
        raise TracePressError(
            TracePressErrorCode.INVALID_SCOPE,
            "provider_route",
            "provider_route must be a non-empty string",
        )
    if "openrouter" in provider_route.lower():
        raise TracePressError(
            TracePressErrorCode.PROVIDER_FORBIDDEN,
            "provider_route",
            "OpenRouter is forbidden; route model calls through the Synth Code provider path",
        )
    if model is not None:
        if not isinstance(model, str) or not model.strip():
            raise TracePressError(
                TracePressErrorCode.INVALID_SCOPE, "model", "model must be None or non-empty"
            )
        if "openrouter" in model.lower():
            raise TracePressError(
                TracePressErrorCode.PROVIDER_FORBIDDEN,
                "model",
                "OpenRouter model prefixes are forbidden; use Synth Code provider model IDs",
            )


@dataclass(frozen=True, slots=True)
class AnalysisScope:
    """Approved analysis run configuration: explicit source scope, model route, and bounds."""

    root_dir: Path
    targets: tuple[Path, ...]
    model: str | None = None
    provider_route: str = "synth-local-offline"
    prompt_version: str = "v1"
    limits: AnalysisLimits = DEFAULT_LIMITS
    approved: bool = True
    oversize_policy: OversizePolicy = OversizePolicy.REFUSE
    fail_on_corrupt: bool = False
    fail_on_missing: bool = False
    redact_exports: bool = True

    def __post_init__(self) -> None:
        if not self.approved:
            raise TracePressError(
                TracePressErrorCode.APPROVAL_REQUIRED,
                "scope",
                "analysis run requires explicit approval before reading traces",
            )
        if not isinstance(self.root_dir, Path):
            raise TracePressError(
                TracePressErrorCode.INVALID_SCOPE, "root_dir", "expected a pathlib.Path"
            )
        if not self.targets:
            raise TracePressError(
                TracePressErrorCode.INVALID_SCOPE, "targets", "at least one trace target required"
            )
        if not isinstance(self.oversize_policy, OversizePolicy):
            raise TracePressError(
                TracePressErrorCode.INVALID_SCOPE,
                "oversize_policy",
                f"unknown OversizePolicy {self.oversize_policy!r}",
            )
        if not isinstance(self.prompt_version, str) or not self.prompt_version.strip():
            raise TracePressError(
                TracePressErrorCode.INVALID_SCOPE,
                "prompt_version",
                "prompt_version must be a non-empty string",
            )
        validate_provider_route(self.provider_route, self.model)
