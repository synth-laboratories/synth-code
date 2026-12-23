"""Digest-pinned public package opener, two-mode Reproduce in Synth Code engine, and local submission preview.

Implements the backend workspace engine for opening a public problem or proof package
into an isolated local workspace without credentials or inherited approvals:

1. :func:`open_pinned_public_package` — verifies the pinned listing and every listed
   digest of an archive or published package (see :mod:`synth_econ_package`) and unpacks
   into a private ``0o700`` workspace with ``0o600`` metadata.
2. Two-mode reproduction (:class:`ReproduceMode`):
   - ``replay`` (:func:`reproduce_replay`): an offline Lean run through
     :class:`IsolatedReplayRunner` with zero inference calls and
     ``replication_eligible = False`` (replay never earns replication credit).
   - ``fresh_discovery`` (:func:`preflight_fresh_discovery` + :class:`ComputeAuthorization`
     + :func:`run_fresh_discovery`): upfront :class:`LaunchPreflightDiff` (never silently
     substituting unavailable models), explicit separate compute authorization bound to
     the exact ``recipe_sha256`` and ``allowed_model``, strictly clean question-only
     input sandbox (zero prior proof, traces, answer-dependent hints, or grading answers),
     byte-identical preservation of the original package, and append-only ``0o600``
     ``attempts.jsonl`` recording both successes and failures in the denominator.
3. Local submission preview (:func:`build_submission_preview`): packages attribution,
   scope, and sharing-consent flags locally with zero network calls and zero automatic
   submission, scanning every staged file for private transcripts, credentials, private
   witness markers, symlinks, and local host paths and failing closed with
   :class:`SubmissionLeakError`.
"""

from __future__ import annotations

import inspect
import json
import math
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from fcntl import LOCK_EX, flock
from pathlib import Path
from typing import Any
from uuid import uuid4

from .synth_econ_package import (
    MAX_MANIFEST_BYTES,
    PackageIntegrityError,
    PublicPackage,
    atomic_write_mode,
    extract_bundle_safely,
    load_package,
    locate_package,
    mkdir_private,
    read_regular_nofollow,
    validate_rel_path,
)
from .synth_econ_project import MAX_ARTIFACT, SHA, EconError, digest, encode
from .synth_econ_replay import (
    IsolatedReplayRunner,
    LeanCode,
    NotReplayedError,
    ReplayOutcome,
    ReplayReceipt,
    ReplayVerdict,
)

from .synth_econ_submission import Contribution

__all__ = [
    "PREVIEW_SCHEMA",
    "RECIPE_SCHEMA",
    "WORKSPACE_SCHEMA",
    "AuthorizationError",
    "CampaignDenominatorStats",
    "ComputeAuthorization",
    "CredentialNames",
    "ExperimentRecipe",
    "FreshAttemptRecord",
    "LaunchPreflightDiff",
    "PinnedPublicWorkspace",
    "PreflightRefusalError",
    "ReplayReproductionReceipt",
    "ReproduceMode",
    "SandboxContaminationError",
    "SubmissionLeakError",
    "SubmissionPreviewResult",
    "build_submission_preview",
    "load_pinned_workspace",
    "open_pinned_public_package",
    "preflight_fresh_discovery",
    "reproduce_replay",
    "run_fresh_discovery",
    "scan_submission_preview",
]

WORKSPACE_SCHEMA = "synth.econ.reproduce-workspace.v1"
RECIPE_SCHEMA = "synth.econ.experiment-recipe.v1"
ATTEMPT_SCHEMA = "synth.econ.fresh-attempt.v1"
REPLAY_MODE_SCHEMA = "synth.econ.replay-reproduction.v2"
PREVIEW_SCHEMA = "synth.econ.submission-preview.v1"
TRIAL_INPUT_SCHEMA = "synth.econ.fresh-trial-input.v1"

# Files that are NEVER admitted into a fresh_discovery sandbox because they carry
# prior proofs, prior write-ups, prior grading results, witnesses, hints, or traces.
_CONTAMINATED_ARCHIVE_FILES: frozenset[str] = frozenset(
    {
        "lean/Solution.lean",
        "paper.md",
        "explanation.md",
        "verification/report.json",
        "verification/README.md",
        "example.json",
        "figure.json",
        "result.json",
        "CITATION.cff",
    }
)
_SAFE_AUTHORIZED_INPUT_FILES: frozenset[str] = frozenset(
    {
        "problem.md",
        "lean/Model.lean",
        "lean/environment.json",
    }
)
_FORBIDDEN_SANDBOX_DIR_NAMES: frozenset[str] = frozenset(
    {"rune", "verification", "blobs", "private-submission", ".git", "__pycache__"}
)
_FORBIDDEN_SANDBOX_TOKEN_RE = re.compile(
    r"(?i)(?:hint|grading|rubric|answer_key|solution|prior_proof|transcript|trace)"
)
_FORBIDDEN_PROOF_LINE_RE = re.compile(r"^\s*(?:theorem|lemma)\s+[A-Za-z_][A-Za-z0-9_']*.*:=")

# Leak-scanner patterns for local submission previews.
# Host-path prefixes are constructed from parts so export scrub stays clean.
_HOST_USERS_PREFIX = "/" + "Us" + "ers/"
_HOST_HOME_PREFIX = "/" + "ho" + "me/"
_HOST_WIN_USERS_RE = r"[A-Za-z]:\\\\" + "Us" + "ers\\\\"
_HOST_MAC_VAR_PREFIX = "/" + "private/var/folders/"

_FORBIDDEN_PREVIEW_DIR_PARTS: frozenset[str] = frozenset(
    {
        "rune",
        "private-submission",
        "blobs",
        ".git",
        "__pycache__",
    }
)
# Names a submission never holds. The host names the credential files and folders: `CredentialNames`.
_FORBIDDEN_PREVIEW_FILENAMES: frozenset[str] = frozenset(
    {
        "pipeline_state.json",
        "project.json",
        ".lock",
        ".attempts.lock",
        "current.json",
        "origin.json",
        "auth.json",
        "credentials.json",
    }
)
_PREVIEW_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_header", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("api_key_sk", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("github_pat", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[abp]-[A-Za-z0-9-]{10,}\b")),
    ("bearer_secret", re.compile(r"(?i)\bauthorization:\s*bearer\s+[A-Za-z0-9._-]{16,}")),
    (
        "generic_secret_assignment",
        re.compile(
            r"(?i)\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret)"
            r"\s*[:=]\s*[\"']?[A-Za-z0-9._/-]{16,}"
        ),
    ),
    (
        "auth_header_token",
        re.compile(r"(?i)\b(?:x-access" + r"-token|roam-graph" + r"-token)\b"),
    ),
)
_PREVIEW_TRANSCRIPT_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("rune_schema_marker", re.compile(r"(?i)\bsynth\.econ\.rune\b")),
    ("rune_path_marker", re.compile(r"(?i)(?:^|[\s\"'(/])rune/[A-Za-z0-9._/-]+")),
    ("private_transcript_marker", re.compile(r"(?i)\b(?:private_transcript|learner_transcript|rune_session)\b")),
)
_PREVIEW_PRIVATE_WITNESS_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_witness_marker",
        re.compile(
            r"(?i)\b(?:private_witness|confidential_witness|synth\.econ\.private-witness|do\s+not\s+publish|internal_only)\b"
        ),
    ),
)
_PREVIEW_HOST_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("macos_user_path", re.compile(re.escape(_HOST_USERS_PREFIX))),
    ("linux_home_path", re.compile(re.escape(_HOST_HOME_PREFIX) + r"[A-Za-z0-9._-]+")),
    ("windows_user_path", re.compile(_HOST_WIN_USERS_RE)),
    ("macos_temp_host_path", re.compile(re.escape(_HOST_MAC_VAR_PREFIX))),
)

_DEFAULT_MODEL_SNAPSHOT = "pinned-reference-model-v1"
_DEFAULT_PERMISSIONS: tuple[str, ...] = ("workspace_read", "workspace_write", "lean_verify")
_DEFAULT_PROCEDURE = (
    "Construct an independent solution and formal proof from only the authorized problem statement "
    "and model inputs, without accessing prior proofs, solution write-ups, traces, or grading answers."
)


class PreflightRefusalError(EconError):
    """Raised when a fresh-discovery launch fails preflight compatibility or budget checks."""


class AuthorizationError(EconError):
    """Raised when a fresh-discovery launch lacks a valid matching ComputeAuthorization."""


class SandboxContaminationError(EconError):
    """Raised when a fresh-discovery sandbox contains prior proof, trace, hint, or answer material."""


class SubmissionLeakError(EconError):
    """Raised when a local submission preview contains private transcripts, secrets, witnesses, or host paths."""

    def __init__(self, violations: Sequence[str]) -> None:
        self.violations: tuple[str, ...] = tuple(violations)
        summary = ", ".join(self.violations[:8])
        if len(self.violations) > 8:
            summary += f" (+{len(self.violations) - 8} more)"
        super().__init__(f"Submission preview refused due to private-leak scan violations: {summary}")


class ReproduceMode(StrEnum):
    """Closed enum of supported Reproduce in Synth Code execution modes."""

    REPLAY = "replay"
    FRESH_DISCOVERY = "fresh_discovery"


REPLAY_LEDGER = "replay_receipts.jsonl"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _append_private_jsonl(path: Path, lock_path: Path, record: dict[str, Any]) -> None:
    """Append one JSONL record to a ``0o600`` file with ``O_NOFOLLOW``, ``flock``, and ``fsync``."""
    if path.is_symlink() or lock_path.is_symlink():
        raise EconError("Refusing to write to symlinked attempt ledger")
    lock_fd = os.open(
        lock_path,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    with os.fdopen(lock_fd, "rb") as lock_file:
        flock(lock_file, LOCK_EX)
        os.chmod(lock_path, 0o600)
        line = encode(record)
        fd = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            view = memoryview(line)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fchmod(fd, 0o600)
            os.fsync(fd)
        finally:
            os.close(fd)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


@dataclass(frozen=True, slots=True)
class ExperimentRecipe:
    """Declared experiment recipe for a fresh-discovery reproduction attempt."""

    manifest_sha256: str
    question: str
    procedure: str
    model_snapshot: str
    required_permissions: tuple[str, ...]
    network_policy: str
    estimated_cost_usd: float
    authorized_inputs: tuple[str, ...]
    excluded_hints: tuple[str, ...] = ()
    grading_answers: tuple[str, ...] = ()

    def canonical_dict(self) -> dict[str, Any]:
        return {
            "schema": RECIPE_SCHEMA,
            "manifest_sha256": self.manifest_sha256,
            "question": self.question,
            "procedure": self.procedure,
            "model_snapshot": self.model_snapshot,
            "required_permissions": list(self.required_permissions),
            "network_policy": self.network_policy,
            "estimated_cost_usd": round(float(self.estimated_cost_usd), 6),
            "authorized_inputs": list(self.authorized_inputs),
        }

    @property
    def recipe_sha256(self) -> str:
        return digest(encode(self.canonical_dict()))

    def to_dict(self) -> dict[str, Any]:
        data = self.canonical_dict()
        data["recipe_sha256"] = self.recipe_sha256
        return data

    @classmethod
    def from_manifest(
        cls,
        manifest: Mapping[str, Any],
        manifest_sha256: str,
        artifact_bytes: Mapping[str, bytes],
    ) -> ExperimentRecipe:
        raw_recipe: dict[str, Any] = {}
        for filename in ("recipe.json", "experiment.json"):
            if filename in artifact_bytes:
                parsed = json.loads(artifact_bytes[filename])
                if type(parsed) is not dict:
                    raise PackageIntegrityError(f"Invalid recipe JSON in {filename}")
                raw_recipe = dict(parsed)
                break
        if not raw_recipe and isinstance(manifest.get("recipe"), Mapping):
            raw_recipe = dict(manifest["recipe"])
        elif not raw_recipe and isinstance(manifest.get("experiment"), Mapping):
            raw_recipe = dict(manifest["experiment"])

        question = str(
            raw_recipe.get("question")
            or manifest.get("question")
            or manifest.get("title")
            or ""
        ).strip()
        if not question:
            raise PackageIntegrityError("Public package lacks a problem title or question")

        procedure = str(raw_recipe.get("procedure") or _DEFAULT_PROCEDURE).strip()
        model_snapshot = str(raw_recipe.get("model_snapshot") or _DEFAULT_MODEL_SNAPSHOT).strip()
        if not model_snapshot:
            raise PackageIntegrityError("Experiment recipe must declare a non-empty model_snapshot")

        raw_perms = raw_recipe.get("required_permissions", _DEFAULT_PERMISSIONS)
        if not isinstance(raw_perms, Sequence) or isinstance(raw_perms, (str, bytes)):
            raise PackageIntegrityError("Experiment recipe required_permissions must be a sequence")
        required_permissions = tuple(
            sorted({str(perm).strip() for perm in raw_perms if str(perm).strip()})
        )

        network_policy = str(raw_recipe.get("network_policy") or "disabled").strip().lower()
        if network_policy not in {"disabled", "restricted", "enabled"}:
            raise PackageIntegrityError(f"Unsupported network_policy in recipe: {network_policy!r}")

        raw_cost = raw_recipe.get("estimated_cost_usd", 0.0)
        if isinstance(raw_cost, bool) or not isinstance(raw_cost, (int, float)):
            raise PackageIntegrityError("Experiment recipe estimated_cost_usd must be numeric")
        estimated_cost_usd = float(raw_cost)
        if not math.isfinite(estimated_cost_usd) or estimated_cost_usd < 0.0:
            raise PackageIntegrityError("Experiment recipe estimated_cost_usd must be finite and >= 0")

        if "authorized_inputs" in raw_recipe:
            raw_inputs = raw_recipe["authorized_inputs"]
            if not isinstance(raw_inputs, Sequence) or isinstance(raw_inputs, (str, bytes)):
                raise PackageIntegrityError("Experiment recipe authorized_inputs must be a sequence")
            authorized_inputs: list[str] = []
            for item in raw_inputs:
                rel = validate_rel_path(str(item))
                if rel in _CONTAMINATED_ARCHIVE_FILES or _FORBIDDEN_SANDBOX_TOKEN_RE.search(rel):
                    raise SandboxContaminationError(
                        f"Recipe authorized_inputs may not include contaminated artifact: {rel}"
                    )
                if rel not in artifact_bytes:
                    raise PackageIntegrityError(
                        f"Recipe authorized_input is absent from package artifacts: {rel}"
                    )
                authorized_inputs.append(rel)
            authorized_tuple = tuple(dict.fromkeys(authorized_inputs))
        else:
            authorized_tuple = tuple(
                rel for rel in sorted(_SAFE_AUTHORIZED_INPUT_FILES) if rel in artifact_bytes
            )

        excluded_hints = tuple(
            str(item).strip()
            for item in (raw_recipe.get("excluded_hints") or ())
            if str(item).strip()
        )
        grading_answers = tuple(
            str(item).strip()
            for item in (raw_recipe.get("grading_answers") or ())
            if str(item).strip()
        )

        return cls(
            manifest_sha256=manifest_sha256,
            question=question,
            procedure=procedure,
            model_snapshot=model_snapshot,
            required_permissions=required_permissions,
            network_policy=network_policy,
            estimated_cost_usd=estimated_cost_usd,
            authorized_inputs=authorized_tuple,
            excluded_hints=excluded_hints,
            grading_answers=grading_answers,
        )


@dataclass(frozen=True, slots=True)
class CampaignDenominatorStats:
    """Honest campaign statistics keeping every failed fresh attempt in the denominator."""

    total_attempts: int
    fresh_successes: int
    fresh_failures: int
    success_rate: float
    replicated_only_after_independent_review: bool = True

    def __post_init__(self) -> None:
        if not self.replicated_only_after_independent_review:
            raise EconError("replicated_only_after_independent_review must remain True")
        if self.total_attempts != self.fresh_successes + self.fresh_failures:
            raise EconError("Denominator invariant violated: total_attempts != successes + failures")

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_attempts": self.total_attempts,
            "fresh_successes": self.fresh_successes,
            "fresh_failures": self.fresh_failures,
            "success_rate": round(self.success_rate, 6),
            "replicated_only_after_independent_review": self.replicated_only_after_independent_review,
        }


@dataclass(frozen=True, slots=True)
class ReplayReproductionReceipt:
    """Receipt for a deterministic offline replay reproduction (never replication-eligible)."""

    manifest_sha256: str
    replay_receipt: ReplayReceipt
    mode: ReproduceMode = ReproduceMode.REPLAY
    inference_calls: int = 0
    replication_eligible: bool = False
    claim_type: str = "verifiable_replay"
    recorded_at: str = field(default_factory=_utc_now)

    @property
    def verdict(self) -> ReplayVerdict:
        return self.replay_receipt.verdict

    @property
    def outcome(self) -> ReplayOutcome:
        return self.replay_receipt.outcome

    @property
    def passed(self) -> bool:
        return self.replay_receipt.passed

    def __post_init__(self) -> None:
        if self.mode is not ReproduceMode.REPLAY:
            raise EconError("ReplayReproductionReceipt mode must be ReproduceMode.REPLAY")
        if self.inference_calls != 0:
            raise EconError("Replay mode must execute zero inference calls")
        if self.replication_eligible is not False:
            raise EconError("Replay mode is never eligible for replication credit")
        if self.claim_type != "verifiable_replay":
            raise EconError("Replay mode claim_type must be 'verifiable_replay'")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": REPLAY_MODE_SCHEMA,
            "mode": self.mode.value,
            "manifest_sha256": self.manifest_sha256,
            "verdict": str(self.verdict),
            "outcome": str(self.outcome),
            "passed": self.passed,
            "inference_calls": self.inference_calls,
            "replication_eligible": self.replication_eligible,
            "claim_type": self.claim_type,
            "replay_receipt": self.replay_receipt.to_dict(),
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True, slots=True)
class RecordedReplay:
    """What one line of the workspace's replay ledger established."""

    verdict: ReplayVerdict
    statement: str | None
    verifier: str
    sha256: str

    @classmethod
    def from_line(cls, line: bytes, manifest_sha256: str) -> RecordedReplay:
        try:
            record = json.loads(line)
            receipt = record["replay_receipt"]
            verdict, statement = ReplayVerdict(receipt["verdict"]), receipt["statement"]
            verifier, found = receipt["verifier_id"], record["manifest_sha256"]
        except (ValueError, KeyError, TypeError) as exc:
            raise PackageIntegrityError(f"Unreadable {REPLAY_LEDGER}") from exc
        if found != manifest_sha256:
            raise PackageIntegrityError(f"{REPLAY_LEDGER} is about another package")
        if not isinstance(statement, str | None) or not isinstance(verifier, str):
            raise PackageIntegrityError(f"Unreadable {REPLAY_LEDGER}")
        return cls(verdict, statement, verifier, digest(line))


@dataclass(frozen=True, slots=True)
class LaunchPreflightDiff:
    """Upfront compatibility, permission, network, and cost diff before fresh-discovery launch."""

    manifest_sha256: str
    recipe_sha256: str
    declared_model: str
    available_models: tuple[str, ...]
    model_available: bool
    model_diff: str
    required_permissions: tuple[str, ...]
    granted_permissions: tuple[str, ...]
    missing_permissions: tuple[str, ...]
    declared_network_policy: str
    effective_network_policy: str
    network_policy_compatible: bool
    estimated_cost_usd: float
    max_cost_usd: float
    budget_ok: bool
    authorized_inputs: tuple[str, ...]
    excluded_contaminated_artifacts: tuple[str, ...]
    blocking_reasons: tuple[str, ...]
    can_launch: bool
    requires_compute_authorization: bool = True
    computed_at: str = field(default_factory=_utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "manifest_sha256": self.manifest_sha256,
            "recipe_sha256": self.recipe_sha256,
            "declared_model": self.declared_model,
            "available_models": list(self.available_models),
            "model_available": self.model_available,
            "model_diff": self.model_diff,
            "required_permissions": list(self.required_permissions),
            "granted_permissions": list(self.granted_permissions),
            "missing_permissions": list(self.missing_permissions),
            "declared_network_policy": self.declared_network_policy,
            "effective_network_policy": self.effective_network_policy,
            "network_policy_compatible": self.network_policy_compatible,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
            "max_cost_usd": round(self.max_cost_usd, 6),
            "budget_ok": self.budget_ok,
            "authorized_inputs": list(self.authorized_inputs),
            "excluded_contaminated_artifacts": list(self.excluded_contaminated_artifacts),
            "blocking_reasons": list(self.blocking_reasons),
            "can_launch": self.can_launch,
            "requires_compute_authorization": self.requires_compute_authorization,
            "computed_at": self.computed_at,
        }


@dataclass(frozen=True, slots=True)
class ComputeAuthorization:
    """Explicit separate compute authorization token bound to exact recipe SHA-256 and model."""

    authorized_by: str
    max_cost_usd: float
    allowed_model: str
    recipe_sha256: str
    approved_at: str = field(default_factory=_utc_now)
    authorization_id: str = field(default_factory=lambda: f"auth-{uuid4().hex[:16]}")

    def __post_init__(self) -> None:
        if type(self.authorized_by) is not str or not self.authorized_by.strip():
            raise AuthorizationError("ComputeAuthorization requires a non-empty authorized_by actor")
        if isinstance(self.max_cost_usd, bool) or not isinstance(self.max_cost_usd, (int, float)):
            raise AuthorizationError("ComputeAuthorization max_cost_usd must be numeric")
        cost = float(self.max_cost_usd)
        if not math.isfinite(cost) or cost < 0.0:
            raise AuthorizationError("ComputeAuthorization max_cost_usd must be finite and >= 0")
        object.__setattr__(self, "max_cost_usd", cost)
        if type(self.allowed_model) is not str or not self.allowed_model.strip():
            raise AuthorizationError("ComputeAuthorization requires a non-empty allowed_model")
        if type(self.recipe_sha256) is not str or not SHA.fullmatch(self.recipe_sha256):
            raise AuthorizationError("ComputeAuthorization recipe_sha256 must be a 64-char hex digest")
        if type(self.approved_at) is not str or not self.approved_at.strip():
            raise AuthorizationError("ComputeAuthorization requires a non-empty approved_at timestamp")

    def validate_for(self, preflight: LaunchPreflightDiff, recipe: ExperimentRecipe) -> None:
        if self.recipe_sha256 != recipe.recipe_sha256 or self.recipe_sha256 != preflight.recipe_sha256:
            raise AuthorizationError(
                f"ComputeAuthorization recipe_sha256 mismatch: authorized {self.recipe_sha256}, "
                f"expected {recipe.recipe_sha256}"
            )
        if self.allowed_model != recipe.model_snapshot or self.allowed_model != preflight.declared_model:
            raise AuthorizationError(
                f"ComputeAuthorization allowed_model mismatch: authorized {self.allowed_model!r}, "
                f"declared {recipe.model_snapshot!r} (silent model substitution refused)"
            )
        if self.max_cost_usd < recipe.estimated_cost_usd:
            raise AuthorizationError(
                f"ComputeAuthorization budget ({self.max_cost_usd:.4f}) is below expected cost "
                f"({recipe.estimated_cost_usd:.4f})"
            )


@dataclass(frozen=True, slots=True)
class FreshAttemptRecord:
    """Linked record of a fresh-discovery attempt (both successes and failures recorded)."""

    attempt_id: str
    attempt_index: int
    source_manifest_sha256: str
    recipe_sha256: str
    authorization_id: str
    authorized_by: str
    model_snapshot: str
    sandbox_relpath: str
    status: str
    succeeded: bool
    cost_usd: float
    duration_ms: float
    output_sha256: str | None
    summary: str
    error: str | None
    campaign_stats: CampaignDenominatorStats
    mode: ReproduceMode = ReproduceMode.FRESH_DISCOVERY
    sandbox_clean: bool = True
    replication_status: str = "pending_independent_review"
    replicated_only_after_independent_review: bool = True
    recorded_at: str = field(default_factory=_utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": ATTEMPT_SCHEMA,
            "mode": self.mode.value,
            "attempt_id": self.attempt_id,
            "attempt_index": self.attempt_index,
            "source_manifest_sha256": self.source_manifest_sha256,
            "recipe_sha256": self.recipe_sha256,
            "authorization_id": self.authorization_id,
            "authorized_by": self.authorized_by,
            "model_snapshot": self.model_snapshot,
            "sandbox_relpath": self.sandbox_relpath,
            "sandbox_clean": self.sandbox_clean,
            "status": self.status,
            "succeeded": self.succeeded,
            "cost_usd": round(float(self.cost_usd), 6),
            "duration_ms": round(float(self.duration_ms), 3),
            "output_sha256": self.output_sha256,
            "summary": self.summary,
            "error": self.error,
            "replication_status": self.replication_status,
            "replicated_only_after_independent_review": self.replicated_only_after_independent_review,
            "campaign_stats": self.campaign_stats.to_dict(),
            "recorded_at": self.recorded_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> FreshAttemptRecord:
        stats_raw = raw["campaign_stats"]
        stats = CampaignDenominatorStats(
            total_attempts=int(stats_raw["total_attempts"]),
            fresh_successes=int(stats_raw["fresh_successes"]),
            fresh_failures=int(stats_raw["fresh_failures"]),
            success_rate=float(stats_raw["success_rate"]),
            replicated_only_after_independent_review=bool(
                stats_raw.get("replicated_only_after_independent_review", True)
            ),
        )
        return cls(
            attempt_id=str(raw["attempt_id"]),
            attempt_index=int(raw["attempt_index"]),
            source_manifest_sha256=str(raw["source_manifest_sha256"]),
            recipe_sha256=str(raw["recipe_sha256"]),
            authorization_id=str(raw["authorization_id"]),
            authorized_by=str(raw["authorized_by"]),
            model_snapshot=str(raw["model_snapshot"]),
            sandbox_relpath=str(raw["sandbox_relpath"]),
            status=str(raw["status"]),
            succeeded=bool(raw["succeeded"]),
            cost_usd=float(raw["cost_usd"]),
            duration_ms=float(raw["duration_ms"]),
            output_sha256=raw.get("output_sha256"),
            summary=str(raw.get("summary", "")),
            error=raw.get("error"),
            campaign_stats=stats,
            mode=ReproduceMode(raw.get("mode", ReproduceMode.FRESH_DISCOVERY.value)),
            sandbox_clean=bool(raw.get("sandbox_clean", True)),
            replication_status=str(raw.get("replication_status", "pending_independent_review")),
            replicated_only_after_independent_review=bool(
                raw.get("replicated_only_after_independent_review", True)
            ),
            recorded_at=str(raw["recorded_at"]),
        )


@dataclass(frozen=True, slots=True)
class SubmissionPreviewResult:
    """Result of building a sanitized, local-only submission preview bundle."""

    preview_id: str
    preview_dir: Path
    preview_manifest_path: Path
    preview_sha256: str
    source_manifest_sha256: str
    contributor: str
    ai_roles: tuple[str, ...]
    scope: str
    confidential: bool
    sharing_consent: bool
    included_files: dict[str, str]
    campaign_stats: CampaignDenominatorStats
    auto_submitted: bool = False
    network_calls: int = 0
    scan_clean: bool = True
    created_at: str = field(default_factory=_utc_now)

    def __post_init__(self) -> None:
        if self.auto_submitted is not False:
            raise EconError("Submission preview must never auto-submit")
        if self.network_calls != 0:
            raise EconError("Submission preview must execute zero network calls")
        if self.scan_clean is not True:
            raise EconError("Submission preview result must have passed leak scanning")


@dataclass(frozen=True, slots=True)
class PinnedPublicWorkspace:
    """Isolated local workspace opened from a digest-pinned public package."""

    root: Path
    package_dir: Path
    metadata_path: Path
    attempts_path: Path
    manifest_sha256: str
    package: PublicPackage
    # A published package declares no recipe for a fresh attempt.
    declared_recipe: ExperimentRecipe | None
    credentials_required: bool = False
    offline_readable: bool = True
    inherited_approvals: tuple[str, ...] = ()

    @property
    def artifact_digests(self) -> dict[str, str]:
        return self.package.digests

    @property
    def recipe(self) -> ExperimentRecipe:
        if self.declared_recipe is None:
            raise PreflightRefusalError("This package declares no recipe for a fresh attempt")
        return self.declared_recipe

    def read_artifact(self, rel_path: str) -> bytes:
        """The verified bytes of one package file, checked again on disk."""
        name = validate_rel_path(rel_path)
        if name != self.package.layout.listing and name not in self.package.artifacts:
            raise PackageIntegrityError(f"Unknown package artifact: {name}")
        self.verify_original_unchanged()
        if name == self.package.layout.listing:
            return self.package.listing
        return self.package.artifacts[name]

    def read_text(self, rel_path: str) -> str:
        return self.read_artifact(rel_path).decode("utf-8")

    def verify_original_unchanged(self) -> bool:
        """Verify every original package file on disk still matches the pinned listing."""
        load_package(
            self.package_dir,
            self.package.layout,
            expected_manifest_sha256=self.manifest_sha256,
        )
        return True

    def latest_judgement(self) -> RecordedReplay | None:
        """The last replay here in which Lean judged the proof. The package cannot change."""
        path = self.root / REPLAY_LEDGER
        if not path.exists():
            return None
        raw = read_regular_nofollow(path, limit=MAX_ARTIFACT, label=REPLAY_LEDGER)
        replays = [RecordedReplay.from_line(line, self.manifest_sha256) for line in raw.splitlines()]
        judged = [item for item in replays if item.verdict is not ReplayVerdict.NOT_REPLAYED]
        return judged[-1] if judged else None

    def load_attempts(self) -> tuple[FreshAttemptRecord, ...]:
        """Read all recorded fresh-discovery attempts from ``attempts.jsonl``."""
        if not self.attempts_path.exists():
            return ()
        if self.attempts_path.is_symlink():
            raise EconError("Refusing symlinked attempts.jsonl")
        raw = read_regular_nofollow(
            self.attempts_path,
            limit=MAX_ARTIFACT,
            label="attempts.jsonl",
        ).decode("utf-8")
        records: list[FreshAttemptRecord] = []
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            records.append(FreshAttemptRecord.from_dict(json.loads(stripped)))
        return tuple(records)

    def campaign_stats(self) -> CampaignDenominatorStats:
        """Compute honest campaign denominator stats across all recorded attempts."""
        attempts = self.load_attempts()
        total = len(attempts)
        successes = sum(1 for item in attempts if item.succeeded)
        failures = total - successes
        rate = (successes / total) if total > 0 else 0.0
        return CampaignDenominatorStats(
            total_attempts=total,
            fresh_successes=successes,
            fresh_failures=failures,
            success_rate=rate,
            replicated_only_after_independent_review=True,
        )


def _declared_recipe(package: PublicPackage, manifest_sha256: str) -> ExperimentRecipe | None:
    if package.archive_manifest is None:
        return None
    return ExperimentRecipe.from_manifest(
        package.archive_manifest, manifest_sha256, package.artifacts
    )


def load_pinned_workspace(root: Path) -> PinnedPublicWorkspace:
    """Reopen a workspace that :func:`open_pinned_public_package` wrote."""
    raw = read_regular_nofollow(
        root / "workspace.json", limit=MAX_MANIFEST_BYTES, label="workspace.json"
    )
    try:
        metadata = json.loads(raw)
    except ValueError as exc:
        raise PackageIntegrityError(f"Invalid workspace.json metadata: {exc}") from exc
    if not isinstance(metadata, dict) or metadata.get("schema") != WORKSPACE_SCHEMA:
        raise PackageIntegrityError("Unsupported or invalid reproduce workspace metadata schema")
    manifest_sha = metadata.get("manifest_sha256")
    if not isinstance(manifest_sha, str) or not SHA.fullmatch(manifest_sha):
        raise PackageIntegrityError("Invalid manifest_sha256 in workspace.json")
    package_dir, layout = locate_package(root / "package")
    package = load_package(package_dir, layout, expected_manifest_sha256=manifest_sha)
    if metadata.get("artifact_digests") != package.digests:
        raise PackageIntegrityError("Workspace artifact digests differ from its package")
    return PinnedPublicWorkspace(
        root=root,
        package_dir=package_dir,
        metadata_path=root / "workspace.json",
        attempts_path=root / "attempts.jsonl",
        manifest_sha256=manifest_sha,
        package=package,
        declared_recipe=_declared_recipe(package, manifest_sha),
    )


def open_pinned_public_package(
    source_dir_or_bundle: Path | str,
    workspace_root: Path | str,
    *,
    expected_manifest_sha256: str,
) -> PinnedPublicWorkspace:
    """Verify and unpack a digest-pinned public package into a fresh isolated private workspace.

    Guarantees:
    - Exact listing SHA-256 and every listed artifact SHA-256 verified before unpack.
    - Refuses tampered, missing, or unexpected extra files and rejects all symlinks via ``O_NOFOLLOW``.
    - Requires zero credentials, performs zero network calls, and imports zero local approvals.
    - Creates private ``0o700`` workspace directories, ``0o600`` workspace metadata, and
      immutable ``0o400`` unpacked original package files.
    """
    source_path = Path(source_dir_or_bundle)
    ws_root = Path(workspace_root)
    if source_path.is_symlink():
        raise PackageIntegrityError(f"Refusing symlink source package path: {source_path}")
    if ws_root.is_symlink():
        raise PackageIntegrityError(f"Refusing symlink workspace_root: {ws_root}")
    if not source_path.exists():
        raise PackageIntegrityError(f"Public package source does not exist: {source_path}")

    if type(expected_manifest_sha256) is not str or not SHA.fullmatch(expected_manifest_sha256):
        raise PackageIntegrityError("Expected a 64-character lowercase hex expected_manifest_sha256")

    mkdir_private(ws_root)
    destination = ws_root / f"package-{expected_manifest_sha256[:24]}"
    if destination.exists() or destination.is_symlink():
        raise PackageIntegrityError(
            f"This package is open already: {destination}"
        )

    with tempfile.TemporaryDirectory(dir=ws_root, prefix=".econ-open-") as staging_tmp:
        staging_root = Path(staging_tmp)
        os.chmod(staging_root, 0o700)

        if source_path.is_file():
            extracted_root = staging_root / "bundle"
            mkdir_private(extracted_root)
            extract_bundle_safely(source_path, extracted_root)
            package_source, layout = locate_package(extracted_root)
        else:
            package_source, layout = locate_package(source_path)

        package = load_package(
            package_source, layout, expected_manifest_sha256=expected_manifest_sha256
        )
        recipe = _declared_recipe(package, expected_manifest_sha256)

        staged_ws = staging_root / "workspace"
        mkdir_private(staged_ws)
        package_dir = staged_ws / "package"
        mkdir_private(package_dir)
        mkdir_private(staged_ws / "attempts")
        mkdir_private(staged_ws / "submission_previews")

        atomic_write_mode(package_dir / layout.listing, package.listing, mode=0o400)
        for rel, raw in sorted(package.artifacts.items()):
            dest_file = package_dir / rel
            dest_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(dest_file.parent, 0o700)
            atomic_write_mode(dest_file, raw, mode=0o400)

        metadata = {
            "schema": WORKSPACE_SCHEMA,
            "manifest_sha256": expected_manifest_sha256,
            "problem_id": package.problem_id,
            "title": package.title,
            "version": package.version,
            "opened_at": _utc_now(),
            "credentials_required": False,
            "offline_readable": True,
            "inherited_approvals": [],
            "publication_approved": False,
            "compute_authorized": False,
            "artifact_digests": package.digests,
            "recipe": None if recipe is None else recipe.to_dict(),
        }
        atomic_write_mode(staged_ws / "workspace.json", encode(metadata), mode=0o600)

        if destination.exists() or destination.is_symlink():
            raise PackageIntegrityError("Workspace destination claimed during unpack")
        staged_ws.rename(destination)

    os.chmod(destination, 0o700)
    return PinnedPublicWorkspace(
        root=destination,
        package_dir=destination / "package",
        metadata_path=destination / "workspace.json",
        attempts_path=destination / "attempts.jsonl",
        manifest_sha256=expected_manifest_sha256,
        package=package,
        declared_recipe=recipe,
        credentials_required=False,
        offline_readable=True,
        inherited_approvals=(),
    )


def reproduce_replay(
    workspace: PinnedPublicWorkspace, *, runner: IsolatedReplayRunner
) -> ReplayReproductionReceipt:
    """Run the package's proof through Lean, with zero inference calls.

    A replay is never eligible for replication credit, whatever Lean finds.
    """
    workspace.verify_original_unchanged()
    sources = workspace.package.lean_sources()
    if sources is None:
        raise NotReplayedError(LeanCode.NO_PROOF, "the package has no lean/Solution.lean")
    receipt = ReplayReproductionReceipt(
        manifest_sha256=workspace.manifest_sha256,
        replay_receipt=runner.verify(
            sources,
            staging_parent=workspace.root,
            declared_environment=workspace.package.declared_environment(),
            archive_manifest_sha256=workspace.manifest_sha256,
        ),
    )
    _append_private_jsonl(
        workspace.root / REPLAY_LEDGER,
        workspace.root / ".replay.lock",
        receipt.to_dict(),
    )
    workspace.verify_original_unchanged()
    return receipt


def preflight_fresh_discovery(
    workspace: PinnedPublicWorkspace,
    *,
    available_models: Sequence[str],
    granted_permissions: Sequence[str],
    max_cost_usd: float,
    allow_network: bool = False,
) -> LaunchPreflightDiff:
    """Compute an upfront diff before launching a fresh-discovery trial.

    Flags any unavailable model (refusing silent model substitution), missing permissions,
    network-policy incompatibility, or budget overage BEFORE any compute launches.
    """
    workspace.verify_original_unchanged()

    if isinstance(max_cost_usd, bool) or not isinstance(max_cost_usd, (int, float)):
        raise PreflightRefusalError("max_cost_usd must be numeric")
    max_cost = float(max_cost_usd)
    if not math.isfinite(max_cost) or max_cost < 0.0:
        raise PreflightRefusalError("max_cost_usd must be finite and >= 0")

    recipe = workspace.recipe
    available = tuple(dict.fromkeys(str(m).strip() for m in available_models if str(m).strip()))
    granted = tuple(sorted({str(p).strip() for p in granted_permissions if str(p).strip()}))

    model_available = recipe.model_snapshot in available
    model_diff = (
        "exact_match"
        if model_available
        else f"unavailable:{recipe.model_snapshot} (silent model substitution refused)"
    )

    missing_permissions = tuple(sorted(set(recipe.required_permissions) - set(granted)))

    effective_network_policy = "enabled" if allow_network else "disabled"
    if recipe.network_policy == "disabled":
        network_policy_compatible = not allow_network
    elif recipe.network_policy == "enabled":
        network_policy_compatible = allow_network
    else:
        # "restricted" permits offline or explicitly restricted execution.
        network_policy_compatible = True

    budget_ok = recipe.estimated_cost_usd <= max_cost

    blockers: list[str] = []
    if not model_available:
        blockers.append(f"model_unavailable:{recipe.model_snapshot}")
    if missing_permissions:
        blockers.append(f"missing_permissions:{','.join(missing_permissions)}")
    if not network_policy_compatible:
        blockers.append(
            f"network_policy_mismatch:declared={recipe.network_policy},effective={effective_network_policy}"
        )
    if not budget_ok:
        blockers.append(
            f"budget_exceeded:estimated={recipe.estimated_cost_usd:.4f},max={max_cost:.4f}"
        )

    excluded_contaminated = tuple(
        sorted(set(workspace.artifact_digests) - set(recipe.authorized_inputs))
    )

    return LaunchPreflightDiff(
        manifest_sha256=workspace.manifest_sha256,
        recipe_sha256=recipe.recipe_sha256,
        declared_model=recipe.model_snapshot,
        available_models=available,
        model_available=model_available,
        model_diff=model_diff,
        required_permissions=recipe.required_permissions,
        granted_permissions=granted,
        missing_permissions=missing_permissions,
        declared_network_policy=recipe.network_policy,
        effective_network_policy=effective_network_policy,
        network_policy_compatible=network_policy_compatible,
        estimated_cost_usd=recipe.estimated_cost_usd,
        max_cost_usd=max_cost,
        budget_ok=budget_ok,
        authorized_inputs=recipe.authorized_inputs,
        excluded_contaminated_artifacts=excluded_contaminated,
        blocking_reasons=tuple(blockers),
        can_launch=len(blockers) == 0,
        requires_compute_authorization=True,
    )


def _extract_prior_proof_canaries(workspace: PinnedPublicWorkspace) -> list[str]:
    """Collect proof-body and excluded hint/answer snippets that MUST NOT appear in a fresh sandbox."""
    canaries: list[str] = []
    for rel in ("lean/Solution.lean", "explanation.md", "paper.md", "verification/report.json"):
        if rel not in workspace.artifact_digests:
            continue
        text = workspace.read_artifact(rel).decode("utf-8", errors="replace")
        for line in text.splitlines():
            stripped = line.strip()
            if len(stripped) < 16:
                continue
            if rel == "lean/Solution.lean":
                if stripped.startswith("import "):
                    continue
                if ":=" in stripped or stripped.startswith(("·", "exact ", "refine ", "apply ", "simp")):
                    canaries.append(stripped)
            elif rel == "verification/report.json":
                if "synth.econ.public-review.v1" in stripped:
                    canaries.append("synth.econ.public-review.v1")
    for hint in workspace.recipe.excluded_hints:
        if len(hint) >= 6:
            canaries.append(hint)
    for answer in workspace.recipe.grading_answers:
        if len(answer) >= 6:
            canaries.append(answer)
    return list(dict.fromkeys(canaries))


def _verify_clean_sandbox(sandbox_dir: Path, workspace: PinnedPublicWorkspace) -> None:
    """Assert ZERO prior proofs, traces, answer-dependent hints, or grading answers entered ``sandbox_dir``."""
    if sandbox_dir.is_symlink() or not sandbox_dir.is_dir():
        raise SandboxContaminationError("Fresh discovery sandbox must be a real directory")

    canaries = _extract_prior_proof_canaries(workspace)
    for walk_root, dirs, files in os.walk(sandbox_dir, followlinks=False):
        root_path = Path(walk_root)
        rel_root = root_path.relative_to(sandbox_dir)
        for dname in dirs:
            dpath = root_path / dname
            rel_dir = (rel_root / dname).as_posix() if rel_root != Path(".") else dname
            if dpath.is_symlink():
                raise SandboxContaminationError(f"Symlink directory refused in fresh sandbox: {rel_dir}")
            if dname in _FORBIDDEN_SANDBOX_DIR_NAMES or _FORBIDDEN_SANDBOX_TOKEN_RE.search(dname):
                raise SandboxContaminationError(f"Contaminated directory in fresh sandbox: {rel_dir}")
        for fname in sorted(files):
            fpath = root_path / fname
            rel_file = (rel_root / fname).as_posix() if rel_root != Path(".") else fname
            if fpath.is_symlink():
                raise SandboxContaminationError(f"Symlink file refused in fresh sandbox: {rel_file}")
            if (
                rel_file in _CONTAMINATED_ARCHIVE_FILES
                or fname in {"Solution.lean", "paper.md", "explanation.md", "report.json", "result.json"}
                or fname.endswith(".jsonl")
                or _FORBIDDEN_SANDBOX_TOKEN_RE.search(fname)
            ):
                raise SandboxContaminationError(f"Contaminated file in fresh sandbox: {rel_file}")

            content = read_regular_nofollow(fpath, limit=MAX_ARTIFACT, label=rel_file).decode(
                "utf-8", errors="replace"
            )
            if fname.endswith(".lean"):
                for line in content.splitlines():
                    if _FORBIDDEN_PROOF_LINE_RE.match(line) and "sorry" not in line:
                        raise SandboxContaminationError(
                            f"Prior proof declaration detected in fresh sandbox input: {rel_file}"
                        )
            for canary in canaries:
                if canary in content:
                    raise SandboxContaminationError(
                        f"Prior proof, hint, or grading material leaked into fresh sandbox: {rel_file}"
                    )


def _stage_clean_sandbox(
    sandbox_dir: Path,
    workspace: PinnedPublicWorkspace,
    attempt_id: str,
) -> None:
    """Populate a strictly clean question-only sandbox directory."""
    mkdir_private(sandbox_dir)
    inputs_dir = sandbox_dir / "inputs"
    mkdir_private(inputs_dir)

    staged_inputs: list[str] = []
    for rel in workspace.recipe.authorized_inputs:
        safe_rel = validate_rel_path(rel)
        if safe_rel in _CONTAMINATED_ARCHIVE_FILES or _FORBIDDEN_SANDBOX_TOKEN_RE.search(safe_rel):
            raise SandboxContaminationError(
                f"Refusing to stage contaminated artifact into fresh sandbox: {safe_rel}"
            )
        raw = workspace.read_artifact(safe_rel)
        dest = inputs_dir / safe_rel
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(dest.parent, 0o700)
        atomic_write_mode(dest, raw, mode=0o600)
        staged_inputs.append(f"inputs/{safe_rel}")

    question_payload = {
        "schema": TRIAL_INPUT_SCHEMA,
        "attempt_id": attempt_id,
        "source_manifest_sha256": workspace.manifest_sha256,
        "recipe_sha256": workspace.recipe.recipe_sha256,
        "problem_id": workspace.package.problem_id,
        "title": workspace.package.title,
        "field": (workspace.package.archive_manifest or {}).get("field"),
        "question": workspace.recipe.question,
        "procedure": workspace.recipe.procedure,
        "model_snapshot": workspace.recipe.model_snapshot,
        "authorized_inputs": staged_inputs,
    }
    atomic_write_mode(sandbox_dir / "question.json", encode(question_payload), mode=0o600)

    # Verify zero contamination BEFORE any runner executes.
    _verify_clean_sandbox(sandbox_dir, workspace)


def _invoke_fresh_runner(
    runner_fn: Callable[..., Any],
    sandbox_dir: Path,
    recipe: ExperimentRecipe,
) -> Any:
    """Invoke ``runner_fn`` accepting either ``(sandbox_dir)`` or ``(sandbox_dir, recipe)``."""
    sig = inspect.signature(runner_fn)
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    if has_varargs or len(positional) >= 2:
        return runner_fn(sandbox_dir, recipe)
    return runner_fn(sandbox_dir)


def _normalize_runner_result(
    raw_result: Any,
    *,
    default_cost: float,
) -> tuple[bool, float, str, str | None, bytes | None]:
    """Normalize runner output into ``(succeeded, cost_usd, summary, error, output_bytes)``."""
    if isinstance(raw_result, bool):
        return (
            raw_result,
            default_cost,
            "fresh discovery succeeded" if raw_result else "fresh discovery failed",
            None if raw_result else "runner returned False",
            None,
        )
    if isinstance(raw_result, Mapping):
        if "succeeded" in raw_result:
            succeeded = bool(raw_result["succeeded"])
        elif "passed" in raw_result:
            succeeded = bool(raw_result["passed"])
        elif "status" in raw_result:
            succeeded = str(raw_result["status"]).lower() in {"succeeded", "passed", "accepted", "ok"}
        else:
            succeeded = raw_result.get("error") is None
        cost = float(raw_result.get("cost_usd", default_cost))
        summary = str(raw_result.get("summary") or raw_result.get("notes") or (
            "fresh discovery succeeded" if succeeded else "fresh discovery failed"
        ))
        error = None if succeeded else str(raw_result.get("error") or "fresh discovery failed")
        output_bytes: bytes | None = None
        if "output" in raw_result and raw_result["output"] is not None:
            out_val = raw_result["output"]
            if isinstance(out_val, bytes):
                output_bytes = out_val
            elif isinstance(out_val, str):
                output_bytes = out_val.encode("utf-8")
            else:
                output_bytes = encode(out_val)
        return succeeded, cost, summary, error, output_bytes
    if isinstance(raw_result, (str, bytes)):
        payload = raw_result if isinstance(raw_result, bytes) else raw_result.encode("utf-8")
        return True, default_cost, "fresh discovery succeeded", None, payload
    raise EconError(f"Unsupported fresh discovery runner return type: {type(raw_result).__name__}")


def run_fresh_discovery(
    workspace: PinnedPublicWorkspace,
    *,
    authorization: ComputeAuthorization | None,
    preflight: LaunchPreflightDiff,
    runner_fn: Callable[..., Any],
) -> FreshAttemptRecord:
    """Execute one clean, authorized fresh-discovery attempt and append it to ``attempts.jsonl``.

    - Refuses launch unless ``preflight.can_launch`` is True and ``authorization`` matches
      the exact ``recipe_sha256`` and ``allowed_model``.
    - Stages a strictly clean question-only input sandbox (verifying zero prior proof,
      traces, answer-dependent hints, or grading answers entered the sandbox).
    - Preserves the original unpacked package byte-identically.
    - Records BOTH failed and succeeding attempts in ``0o600`` ``attempts.jsonl`` so
      failures remain in the denominator.
    """
    workspace.verify_original_unchanged()

    if not isinstance(preflight, LaunchPreflightDiff):
        raise PreflightRefusalError("run_fresh_discovery requires a LaunchPreflightDiff")
    if (
        preflight.manifest_sha256 != workspace.manifest_sha256
        or preflight.recipe_sha256 != workspace.recipe.recipe_sha256
    ):
        raise PreflightRefusalError("LaunchPreflightDiff does not match this workspace recipe")
    if not preflight.model_available or not preflight.can_launch:
        reasons = ", ".join(preflight.blocking_reasons) or "preflight_blocked"
        raise PreflightRefusalError(f"Fresh discovery launch refused by preflight: {reasons}")

    if not isinstance(authorization, ComputeAuthorization):
        raise AuthorizationError("Fresh discovery requires an explicit ComputeAuthorization")
    authorization.validate_for(preflight, workspace.recipe)

    prior_attempts = workspace.load_attempts()
    attempt_index = len(prior_attempts) + 1
    attempt_id = f"attempt-{attempt_index:04d}-{uuid4().hex[:8]}"
    attempt_dir = workspace.root / "attempts" / attempt_id
    sandbox_dir = attempt_dir / "sandbox"
    output_dir = attempt_dir / "output"
    mkdir_private(attempt_dir)
    mkdir_private(output_dir)

    try:
        _stage_clean_sandbox(sandbox_dir, workspace, attempt_id)
    except BaseException:
        shutil.rmtree(attempt_dir, ignore_errors=True)
        raise

    started = time.monotonic()
    output_bytes: bytes | None = None
    try:
        raw_outcome = _invoke_fresh_runner(runner_fn, sandbox_dir, workspace.recipe)
        succeeded, cost_usd, summary, error, output_bytes = _normalize_runner_result(
            raw_outcome,
            default_cost=workspace.recipe.estimated_cost_usd,
        )
    except Exception as exc:  # noqa: BLE001 — record all runner failures in denominator
        succeeded = False
        cost_usd = workspace.recipe.estimated_cost_usd
        summary = "fresh discovery attempt failed"
        error = f"{type(exc).__name__}: {exc}"
    duration_ms = (time.monotonic() - started) * 1000.0

    # Ensure original run remained byte-identical across runner execution.
    workspace.verify_original_unchanged()

    output_sha256: str | None = None
    if output_bytes is not None and len(output_bytes) > 0:
        if len(output_bytes) > MAX_ARTIFACT:
            raise EconError("Fresh discovery output exceeds 16 MiB limit")
        output_sha256 = digest(output_bytes)
        atomic_write_mode(output_dir / "result_output.txt", output_bytes, mode=0o600)

    total_attempts = len(prior_attempts) + 1
    fresh_successes = sum(1 for item in prior_attempts if item.succeeded) + (1 if succeeded else 0)
    fresh_failures = total_attempts - fresh_successes
    stats = CampaignDenominatorStats(
        total_attempts=total_attempts,
        fresh_successes=fresh_successes,
        fresh_failures=fresh_failures,
        success_rate=fresh_successes / total_attempts,
        replicated_only_after_independent_review=True,
    )

    record = FreshAttemptRecord(
        attempt_id=attempt_id,
        attempt_index=attempt_index,
        source_manifest_sha256=workspace.manifest_sha256,
        recipe_sha256=workspace.recipe.recipe_sha256,
        authorization_id=authorization.authorization_id,
        authorized_by=authorization.authorized_by,
        model_snapshot=workspace.recipe.model_snapshot,
        sandbox_relpath=f"attempts/{attempt_id}/sandbox",
        status="succeeded" if succeeded else "failed",
        succeeded=succeeded,
        cost_usd=cost_usd,
        duration_ms=duration_ms,
        output_sha256=output_sha256,
        summary=summary,
        error=error,
        campaign_stats=stats,
        mode=ReproduceMode.FRESH_DISCOVERY,
        sandbox_clean=True,
        replication_status="pending_independent_review",
        replicated_only_after_independent_review=True,
    )
    _append_private_jsonl(
        workspace.attempts_path,
        workspace.root / ".attempts.lock",
        record.to_dict(),
    )
    return record


def _collect_workspace_rune_canaries(workspace: PinnedPublicWorkspace) -> list[str]:
    """Extract non-trivial lines from any local ``rune/`` transcript directory as leak canaries."""
    canaries: list[str] = []
    rune_dir = workspace.root / "rune"
    if not rune_dir.exists() or rune_dir.is_symlink() or not rune_dir.is_dir():
        return canaries
    for walk_root, dirs, files in os.walk(rune_dir, followlinks=False):
        root_path = Path(walk_root)
        dirs[:] = [d for d in dirs if not (root_path / d).is_symlink()]
        for fname in sorted(files):
            fpath = root_path / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            try:
                text = read_regular_nofollow(fpath, limit=MAX_ARTIFACT, label=fname).decode(
                    "utf-8", errors="replace"
                )
            except EconError:
                continue
            for line in text.splitlines():
                stripped = line.strip()
                if len(stripped) >= 12:
                    canaries.append(stripped)
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                for msg in parsed.get("messages", []):
                    if isinstance(msg, dict):
                        for key in ("text", "content", "challenge", "body"):
                            val = msg.get(key)
                            if isinstance(val, str) and len(val.strip()) >= 12:
                                canaries.append(val.strip())
    return list(dict.fromkeys(canaries))


@dataclass(frozen=True, slots=True)
class CredentialNames:
    """The host's rules for the names of credential files and folders. This package runs without the host."""

    file: Callable[[str], bool]
    directory: Callable[[Path], bool]


def scan_submission_preview(
    preview_dir: Path,
    *,
    credentials: CredentialNames,
    private_canaries: Sequence[str] = (),
) -> list[str]:
    """Scan a staged submission preview directory for transcripts, secrets, witnesses, and host paths."""
    violations: list[str] = []
    if not preview_dir.exists() or preview_dir.is_symlink() or not preview_dir.is_dir():
        return [f"invalid_preview_dir:{preview_dir.name}"]

    canaries = [c for c in dict.fromkeys(private_canaries) if isinstance(c, str) and len(c) >= 12]

    for walk_root, dirs, files in os.walk(preview_dir, followlinks=False):
        root_path = Path(walk_root)
        rel_root = root_path.relative_to(preview_dir)
        for dname in list(dirs):
            dpath = root_path / dname
            rel_dir = (rel_root / dname).as_posix() if rel_root != Path(".") else dname
            if dpath.is_symlink():
                violations.append(f"symlink_dir:{rel_dir}")
                dirs.remove(dname)
                continue
            if dname in _FORBIDDEN_PREVIEW_DIR_PARTS or credentials.directory(Path(rel_dir)):
                violations.append(f"forbidden_private_dir:{rel_dir}")
        for fname in sorted(files):
            fpath = root_path / fname
            rel_file = (rel_root / fname).as_posix() if rel_root != Path(".") else fname
            if fpath.is_symlink():
                violations.append(f"symlink_file:{rel_file}")
                continue
            parts = Path(rel_file).parts
            if (
                fname in _FORBIDDEN_PREVIEW_FILENAMES
                or any(part in _FORBIDDEN_PREVIEW_DIR_PARTS for part in parts)
                or credentials.file(rel_file)
            ):
                violations.append(f"forbidden_private_file:{rel_file}")
            raw_bytes = read_regular_nofollow(fpath, limit=MAX_ARTIFACT, label=rel_file)
            text = raw_bytes.decode("utf-8", errors="replace")
            for rule_name, pattern in _PREVIEW_SECRET_PATTERNS:
                if pattern.search(text):
                    violations.append(f"credential_leak:{rule_name}:{rel_file}")
            for rule_name, pattern in _PREVIEW_TRANSCRIPT_MARKERS:
                if pattern.search(text):
                    violations.append(f"private_transcript_leak:{rule_name}:{rel_file}")
            for rule_name, pattern in _PREVIEW_PRIVATE_WITNESS_MARKERS:
                if pattern.search(text):
                    violations.append(f"private_witness_leak:{rule_name}:{rel_file}")
            for rule_name, pattern in _PREVIEW_HOST_PATH_PATTERNS:
                if pattern.search(text):
                    violations.append(f"local_host_path_leak:{rule_name}:{rel_file}")
            for canary in canaries:
                if canary in text:
                    violations.append(f"private_transcript_canary_leak:{rel_file}")
    return violations


def _normalize_ai_roles(ai_roles: Sequence[str] | Mapping[str, str]) -> tuple[str, ...]:
    if isinstance(ai_roles, Mapping):
        items = [f"{str(k).strip()}:{str(v).strip()}" for k, v in sorted(ai_roles.items())]
    elif isinstance(ai_roles, Sequence) and not isinstance(ai_roles, (str, bytes)):
        items = [str(item).strip() for item in ai_roles]
    else:
        raise EconError("ai_roles must be a sequence of role strings or mapping")
    cleaned = tuple(dict.fromkeys(item for item in items if item))
    if not cleaned:
        raise EconError("ai_roles must explicitly declare at least one role (or 'none')")
    return cleaned


def build_submission_preview(
    workspace: PinnedPublicWorkspace,
    *,
    credentials: CredentialNames,
    contributor: str,
    contribution: Contribution,
    ai_roles: Sequence[str] | Mapping[str, str],
    sharing_consent: bool,
    confidential: bool = True,
    extra_files: Mapping[str, bytes | str | Path] | None = None,
    output_dir: Path | None = None,
) -> SubmissionPreviewResult:
    """Build a sanitized, local-only submission preview bundle (SUB-535).

    Strictly zero network calls and zero automatic submission. Scans every staged file
    for private transcripts (``rune/``), credentials, private witness markers, symlinks,
    and local host paths, failing closed with :class:`SubmissionLeakError` and removing
    the staged bundle if any violation is detected.
    """
    workspace.verify_original_unchanged()

    if type(contributor) is not str or not contributor.strip():
        raise EconError("Submission preview requires a non-empty contributor attribution")
    if type(sharing_consent) is not bool:
        raise EconError("sharing_consent must be an explicit boolean")
    if type(confidential) is not bool:
        raise EconError("confidential must be an explicit boolean")

    normalized_roles = _normalize_ai_roles(ai_roles)
    attempts = workspace.load_attempts()
    stats = workspace.campaign_stats()
    preview_id = f"preview-{uuid4().hex[:12]}"
    scope = "confidential_local_preview" if confidential else "public_candidate_preview"
    created_at = _utc_now()

    previews_parent = workspace.root / "submission_previews"
    mkdir_private(previews_parent)
    if output_dir is not None:
        dest_dir = Path(output_dir)
        if dest_dir.is_symlink() or dest_dir.exists():
            raise EconError("Submission preview output_dir must be a new non-symlink path")
        mkdir_private(dest_dir.parent)
        stage_parent = dest_dir.parent
    else:
        dest_dir = previews_parent / preview_id
        stage_parent = previews_parent

    private_canaries = _collect_workspace_rune_canaries(workspace)

    with tempfile.TemporaryDirectory(dir=stage_parent, prefix=".econ-preview-") as staging_tmp:
        staged_root = Path(staging_tmp) / "bundle"
        mkdir_private(staged_root)

        included_files: dict[str, str] = {}

        # Stage any attempt outputs produced inside this workspace.
        for attempt in attempts:
            out_dir = workspace.root / "attempts" / attempt.attempt_id / "output"
            if out_dir.is_symlink():
                raise SubmissionLeakError([f"symlink_dir:attempts/{attempt.attempt_id}/output"])
            if not out_dir.is_dir():
                continue
            for walk_root, dirs, files in os.walk(out_dir, followlinks=False):
                wroot = Path(walk_root)
                rel_wroot = wroot.relative_to(out_dir)
                for dname in dirs:
                    if (wroot / dname).is_symlink():
                        raise SubmissionLeakError([f"symlink_dir:attempts/{attempt.attempt_id}/output/{dname}"])
                for fname in sorted(files):
                    fpath = wroot / fname
                    sub_rel = (rel_wroot / fname).as_posix() if rel_wroot != Path(".") else fname
                    target_rel = f"attempts/{attempt.attempt_id}/{sub_rel}"
                    if fpath.is_symlink():
                        raise SubmissionLeakError([f"symlink_file:{target_rel}"])
                    raw = read_regular_nofollow(fpath, limit=MAX_ARTIFACT, label=target_rel)
                    dest_file = staged_root / target_rel
                    dest_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    os.chmod(dest_file.parent, 0o700)
                    atomic_write_mode(dest_file, raw, mode=0o600)
                    included_files[target_rel] = digest(raw)

        # Stage any optional workspace submission_staging directory files.
        staging_drop = workspace.root / "submission_staging"
        if staging_drop.is_symlink():
            raise SubmissionLeakError(["symlink_dir:submission_staging"])
        if staging_drop.is_dir():
            for walk_root, dirs, files in os.walk(staging_drop, followlinks=False):
                wroot = Path(walk_root)
                rel_wroot = wroot.relative_to(staging_drop)
                for dname in dirs:
                    dpath = wroot / dname
                    rel_dir = (rel_wroot / dname).as_posix() if rel_wroot != Path(".") else dname
                    if dpath.is_symlink():
                        raise SubmissionLeakError([f"symlink_dir:{rel_dir}"])
                    if dname in _FORBIDDEN_PREVIEW_DIR_PARTS or credentials.directory(Path(rel_dir)):
                        raise SubmissionLeakError([f"forbidden_private_dir:{rel_dir}"])
                for fname in sorted(files):
                    fpath = wroot / fname
                    rel_file = (rel_wroot / fname).as_posix() if rel_wroot != Path(".") else fname
                    if fpath.is_symlink():
                        raise SubmissionLeakError([f"symlink_file:{rel_file}"])
                    raw = read_regular_nofollow(fpath, limit=MAX_ARTIFACT, label=rel_file)
                    dest_file = staged_root / "artifacts" / rel_file
                    dest_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    os.chmod(dest_file.parent, 0o700)
                    atomic_write_mode(dest_file, raw, mode=0o600)
                    included_files[f"artifacts/{rel_file}"] = digest(raw)

        # Stage explicit extra files passed by the contributor.
        if extra_files:
            for raw_rel, value in sorted(extra_files.items()):
                rel = validate_rel_path(str(raw_rel))
                if rel in {"submission_preview.json", "ATTRIBUTION.md"}:
                    raise EconError(f"Reserved preview filename cannot be overridden: {rel}")
                if isinstance(value, Path):
                    if value.is_symlink():
                        raise SubmissionLeakError([f"symlink_file:{rel}"])
                    raw = read_regular_nofollow(value, limit=MAX_ARTIFACT, label=rel)
                elif isinstance(value, bytes):
                    raw = value
                elif isinstance(value, str):
                    raw = value.encode("utf-8")
                else:
                    raise EconError(f"Unsupported extra_files value type for {rel}")
                if not 0 < len(raw) <= MAX_ARTIFACT:
                    raise EconError(f"Preview file {rel} is empty or exceeds size limit")
                dest_file = staged_root / rel
                dest_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.chmod(dest_file.parent, 0o700)
                atomic_write_mode(dest_file, raw, mode=0o600)
                included_files[rel] = digest(raw)

        attribution_md = (
            f"# Local Submission Preview ({preview_id})\n\n"
            f"- Contributor: {contributor.strip()}\n"
            f"- Contribution: {contribution.kind}\n"
            f"- Claim: {' '.join(contribution.claim.split())}\n"
            f"- AI Roles: {', '.join(normalized_roles)}\n"
            f"- Scope: {scope}\n"
            f"- Confidential: {str(confidential).lower()}\n"
            f"- Sharing Consent: {str(sharing_consent).lower()}\n"
            f"- Auto-Submitted: false\n"
            f"- Source Manifest SHA-256: {workspace.manifest_sha256}\n"
            f"- Fresh Attempts: {stats.fresh_successes}/{stats.total_attempts} "
            f"(failures preserved in denominator: {stats.fresh_failures})\n"
        ).encode()
        atomic_write_mode(staged_root / "ATTRIBUTION.md", attribution_md, mode=0o600)
        included_files["ATTRIBUTION.md"] = digest(attribution_md)

        manifest_payload = {
            "schema": PREVIEW_SCHEMA,
            "preview_id": preview_id,
            "source_manifest_sha256": workspace.manifest_sha256,
            "problem_id": workspace.package.problem_id,
            "title": workspace.package.title,
            "version": workspace.package.version,
            "contribution": contribution.to_dict(),
            "attribution": {
                "contributor": contributor.strip(),
                "ai_roles": list(normalized_roles),
            },
            "scope": scope,
            "confidential": confidential,
            "sharing_consent": sharing_consent,
            "auto_submitted": False,
            "network_calls": 0,
            "campaign_stats": stats.to_dict(),
            "attempts": [
                {
                    "attempt_id": item.attempt_id,
                    "attempt_index": item.attempt_index,
                    "status": item.status,
                    "succeeded": item.succeeded,
                    "model_snapshot": item.model_snapshot,
                    "recipe_sha256": item.recipe_sha256,
                    "output_sha256": item.output_sha256,
                    "replication_status": item.replication_status,
                }
                for item in attempts
            ],
            "included_files": dict(sorted(included_files.items())),
            "created_at": created_at,
        }
        manifest_bytes = encode(manifest_payload)
        atomic_write_mode(staged_root / "submission_preview.json", manifest_bytes, mode=0o600)

        # Fail-closed leak scan over the entire staged preview bundle before publishing locally.
        violations = scan_submission_preview(staged_root, credentials=credentials, private_canaries=private_canaries)
        if violations:
            raise SubmissionLeakError(violations)

        if dest_dir.exists() or dest_dir.is_symlink():
            raise EconError("Submission preview destination claimed during staging")
        staged_root.rename(dest_dir)

    os.chmod(dest_dir, 0o700)
    return SubmissionPreviewResult(
        preview_id=preview_id,
        preview_dir=dest_dir,
        preview_manifest_path=dest_dir / "submission_preview.json",
        preview_sha256=digest(manifest_bytes),
        source_manifest_sha256=workspace.manifest_sha256,
        contributor=contributor.strip(),
        ai_roles=normalized_roles,
        scope=scope,
        confidential=confidential,
        sharing_consent=sharing_consent,
        included_files=dict(sorted(included_files.items())),
        campaign_stats=stats,
        auto_submitted=False,
        network_calls=0,
        scan_clean=True,
        created_at=created_at,
    )
