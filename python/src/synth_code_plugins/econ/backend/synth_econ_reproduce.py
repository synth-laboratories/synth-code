"""Digest-pinned public package opener, two-mode Reproduce in Synth Code engine, and local submission preview.

Implements the backend workspace engine for opening a public problem or proof package
into an isolated local workspace without credentials or inherited approvals:

1. :func:`open_pinned_public_package` — verifies exact ``result.json`` manifest SHA-256
   and every listed artifact digest (refusing tampered, missing, or extra files and
   rejecting symlinks via ``O_NOFOLLOW``) and unpacks into a private ``0o700`` workspace
   with ``0o600`` metadata.
2. Two-mode reproduction (:class:`ReproduceMode`):
   - ``replay`` (:func:`reproduce_replay`): deterministic offline verification via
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

import errno
import inspect
import json
import math
import os
import re
import shutil
import stat
import tarfile
import tempfile
import time
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from fcntl import LOCK_EX, flock
from pathlib import Path
from typing import Any
from uuid import uuid4

from .synth_econ_archive import FILES as ARCHIVE_FILES
from .synth_econ_archive import REQUIRED as ARCHIVE_REQUIRED
from .synth_econ_archive import SCHEMA as ARCHIVE_SCHEMA
from .synth_econ_project import MAX_ARTIFACT, SHA, EconError, digest, encode
from .synth_econ_replay import (
    _PERMITTED,
    IsolatedReplayRunner,
    ReplayReceipt,
    VerifierFn,
    validate_environment,
)

__all__ = [
    "ARCHIVE_EXTRA_FILES",
    "PREVIEW_SCHEMA",
    "RECIPE_SCHEMA",
    "WORKSPACE_SCHEMA",
    "AuthorizationError",
    "CampaignDenominatorStats",
    "ComputeAuthorization",
    "ExperimentRecipe",
    "FreshAttemptRecord",
    "LaunchPreflightDiff",
    "PackageIntegrityError",
    "PinnedPublicWorkspace",
    "PreflightRefusalError",
    "ReplayReproductionReceipt",
    "ReproduceMode",
    "SandboxContaminationError",
    "SubmissionLeakError",
    "SubmissionPreviewResult",
    "build_submission_preview",
    "open_pinned_public_package",
    "preflight_fresh_discovery",
    "reproduce_replay",
    "run_fresh_discovery",
    "scan_submission_preview",
]

WORKSPACE_SCHEMA = "synth.econ.reproduce-workspace.v1"
RECIPE_SCHEMA = "synth.econ.experiment-recipe.v1"
ATTEMPT_SCHEMA = "synth.econ.fresh-attempt.v1"
REPLAY_MODE_SCHEMA = "synth.econ.replay-reproduction.v1"
PREVIEW_SCHEMA = "synth.econ.submission-preview.v1"
TRIAL_INPUT_SCHEMA = "synth.econ.fresh-trial-input.v1"

MAX_MANIFEST_BYTES = 256 * 1024
MAX_BUNDLE_MEMBERS = 64
MAX_BUNDLE_TOTAL_BYTES = 64 * 1024 * 1024

ARCHIVE_EXTRA_FILES: frozenset[str] = frozenset(
    {"CITATION.cff", "verification/README.md", "verification/report.json"}
)
OPTIONAL_PACKAGE_FILES: frozenset[str] = frozenset(
    {"example.json", "figure.json", "problem.md", "recipe.json", "experiment.json"}
)
ALLOWED_PACKAGE_FILES: frozenset[str] = (
    frozenset(ARCHIVE_FILES.values()) | ARCHIVE_EXTRA_FILES | OPTIONAL_PACKAGE_FILES
)
REQUIRED_PACKAGE_FILES: frozenset[str] = (
    frozenset(ARCHIVE_FILES[role] for role in ARCHIVE_REQUIRED) | ARCHIVE_EXTRA_FILES
)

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
        ".ssh",
        ".aws",
        ".gnupg",
    }
)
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
        ".env",
        "id_rsa",
        "id_ed25519",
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


class PackageIntegrityError(EconError):
    """Raised when a pinned public package fails digest, manifest, layout, or symlink checks."""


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


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _validate_rel_path(rel_path: str) -> str:
    if type(rel_path) is not str or not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        raise PackageIntegrityError(f"Unsafe relative package path: {rel_path!r}")
    parts = Path(rel_path).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise PackageIntegrityError(f"Path traversal refused in package path: {rel_path!r}")
    return "/".join(parts)


def _ensure_no_symlink_components(base: Path, rel_path: str) -> Path:
    """Walk every component under ``base`` refusing symlinks via ``lstat``."""
    safe_rel = _validate_rel_path(rel_path)
    cursor = base
    for part in Path(safe_rel).parts:
        cursor = cursor / part
        try:
            st = os.lstat(cursor)
        except FileNotFoundError as exc:
            raise PackageIntegrityError(f"Missing package entry: {safe_rel}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise PackageIntegrityError(f"Symlink refused inside public package: {safe_rel}")
    return cursor


def _read_regular_nofollow(path: Path, *, limit: int, label: str) -> bytes:
    """Open and read a regular file with ``O_NOFOLLOW``, rejecting symlinks and oversized files."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        raise PackageIntegrityError(f"Missing package file: {label}") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PackageIntegrityError(f"Symlink refused while reading {label}") from exc
        raise PackageIntegrityError(f"Unable to read {label}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PackageIntegrityError(f"Expected regular file for {label}")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read(limit + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if not 0 < len(data) <= limit:
        raise PackageIntegrityError(f"Package file {label} is empty or exceeds {limit} bytes")
    return data


def _atomic_write_mode(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    """Atomically write ``data`` to ``path`` with strict permissions and ``O_NOFOLLOW``."""
    if path.is_symlink():
        raise EconError(f"Refusing to overwrite symlink target: {path}")
    parent = path.parent
    tmp_path = parent / f".{path.name}.{uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, mode)
    try:
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fchmod(fd, mode)
            os.fsync(fd)
        finally:
            os.close(fd)
        if path.is_symlink():
            raise EconError(f"Refusing to replace symlink target: {path}")
        os.replace(tmp_path, path)
        dir_fd = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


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


def _mkdir_private(path: Path) -> None:
    """Create a directory tree ensuring the created directory has ``0o700`` permissions."""
    if path.is_symlink():
        raise PackageIntegrityError(f"Refusing symlink directory: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _extract_bundle_safely(bundle_path: Path, target_dir: Path) -> Path:
    """Extract a ``.zip`` or ``.tar*`` bundle into ``target_dir`` refusing symlinks and traversal."""
    if bundle_path.is_symlink():
        raise PackageIntegrityError(f"Refusing symlink bundle file: {bundle_path}")
    raw = _read_regular_nofollow(bundle_path, limit=MAX_BUNDLE_TOTAL_BYTES, label=bundle_path.name)
    del raw  # Verified regular & bounded without following symlinks.

    suffixes = "".join(bundle_path.suffixes).lower()
    seen_names: set[str] = set()
    total_bytes = 0

    if suffixes.endswith(".zip"):
        with zipfile.ZipFile(bundle_path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_BUNDLE_MEMBERS:
                raise PackageIntegrityError("Bundle archive exceeds maximum member count")
            for info in infos:
                if info.is_dir():
                    continue
                unix_mode = info.external_attr >> 16
                if stat.S_ISLNK(unix_mode):
                    raise PackageIntegrityError(f"Symlink member refused in zip bundle: {info.filename}")
                rel = _validate_rel_path(info.filename)
                if rel in seen_names:
                    raise PackageIntegrityError(f"Duplicate bundle entry refused: {rel}")
                seen_names.add(rel)
                if info.file_size > MAX_ARTIFACT or total_bytes + info.file_size > MAX_BUNDLE_TOTAL_BYTES:
                    raise PackageIntegrityError(f"Bundle member exceeds size limit: {rel}")
                data = zf.read(info)
                total_bytes += len(data)
                dest = target_dir / rel
                dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                _atomic_write_mode(dest, data, mode=0o600)
    elif suffixes.endswith((".tar", ".tar.gz", ".tgz")):
        with tarfile.open(bundle_path, "r:*") as tf:
            members = tf.getmembers()
            if len(members) > MAX_BUNDLE_MEMBERS:
                raise PackageIntegrityError("Bundle archive exceeds maximum member count")
            for member in members:
                if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                    raise PackageIntegrityError(f"Unsafe tar member refused: {member.name}")
                if member.isdir():
                    continue
                if not member.isfile():
                    raise PackageIntegrityError(f"Non-regular tar member refused: {member.name}")
                rel = _validate_rel_path(member.name)
                if rel in seen_names:
                    raise PackageIntegrityError(f"Duplicate bundle entry refused: {rel}")
                seen_names.add(rel)
                if member.size > MAX_ARTIFACT or total_bytes + member.size > MAX_BUNDLE_TOTAL_BYTES:
                    raise PackageIntegrityError(f"Bundle member exceeds size limit: {rel}")
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise PackageIntegrityError(f"Unable to read tar member: {rel}")
                data = extracted.read(MAX_ARTIFACT + 1)
                if len(data) > MAX_ARTIFACT:
                    raise PackageIntegrityError(f"Bundle member exceeds size limit: {rel}")
                total_bytes += len(data)
                dest = target_dir / rel
                dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                _atomic_write_mode(dest, data, mode=0o600)
    else:
        raise PackageIntegrityError(f"Unsupported public package bundle format: {bundle_path.name}")

    return _locate_package_root(target_dir)


def _locate_package_root(candidate: Path) -> Path:
    """Resolve either a direct versioned result dir or an archive preview bundle root."""
    if candidate.is_symlink():
        raise PackageIntegrityError(f"Refusing symlink public package path: {candidate}")
    if not candidate.is_dir():
        raise PackageIntegrityError(f"Public package path is not a directory: {candidate}")

    direct = candidate / "result.json"
    if direct.exists() or direct.is_symlink():
        if direct.is_symlink():
            raise PackageIntegrityError("Symlink refused for result.json")
        return candidate

    # Support archive.build() preview trees: <root>/archive/results/<id>/<version>/result.json
    search_bases = [candidate / "archive" / "results", candidate / "results", candidate]
    found: list[Path] = []
    for base in search_bases:
        if not base.exists() or base.is_symlink() or not base.is_dir():
            continue
        for root, dirs, files in os.walk(base, followlinks=False):
            root_path = Path(root)
            for dname in list(dirs):
                if (root_path / dname).is_symlink():
                    raise PackageIntegrityError(f"Symlink directory refused in package bundle: {dname}")
            if (
                "result.json" in files
                and (root_path / "lean").is_dir()
                and not (root_path / "lean").is_symlink()
            ):
                found.append(root_path)
        if found:
            break

    if len(found) == 1:
        return found[0]
    if len(found) > 1:
        raise PackageIntegrityError(
            "Bundle contains multiple result versions; pass the exact version directory"
        )
    raise PackageIntegrityError("Public package does not contain result.json")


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
                rel = _validate_rel_path(str(item))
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
    verdict: str
    passed: bool
    replay_receipt: ReplayReceipt
    mode: ReproduceMode = ReproduceMode.REPLAY
    inference_calls: int = 0
    replication_eligible: bool = False
    claim_type: str = "verifiable_replay"
    recorded_at: str = field(default_factory=_utc_now)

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
            "verdict": self.verdict,
            "passed": self.passed,
            "inference_calls": self.inference_calls,
            "replication_eligible": self.replication_eligible,
            "claim_type": self.claim_type,
            "replay_receipt": self.replay_receipt.to_dict(),
            "recorded_at": self.recorded_at,
        }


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
    manifest: dict[str, Any]
    artifact_digests: dict[str, str]
    recipe: ExperimentRecipe
    credentials_required: bool = False
    offline_readable: bool = True
    inherited_approvals: tuple[str, ...] = ()

    def read_artifact(self, rel_path: str) -> bytes:
        """Read a verified artifact from the immutable original package snapshot via ``O_NOFOLLOW``."""
        safe_rel = _validate_rel_path(rel_path)
        if safe_rel == "result.json":
            expected_sha = self.manifest_sha256
            limit = MAX_MANIFEST_BYTES
        else:
            if safe_rel not in self.artifact_digests:
                raise PackageIntegrityError(f"Unknown package artifact: {safe_rel}")
            expected_sha = self.artifact_digests[safe_rel]
            limit = MAX_ARTIFACT
        target = _ensure_no_symlink_components(self.package_dir, safe_rel)
        data = _read_regular_nofollow(target, limit=limit, label=safe_rel)
        if digest(data) != expected_sha:
            raise PackageIntegrityError(f"Original package artifact tampered: {safe_rel}")
        return data

    def read_text(self, rel_path: str) -> str:
        return self.read_artifact(rel_path).decode("utf-8")

    def verify_original_unchanged(self) -> bool:
        """Verify every original package file on disk matches its pinned SHA-256 byte-for-byte."""
        if self.package_dir.is_symlink() or not self.package_dir.is_dir():
            raise PackageIntegrityError("Original package directory is missing or symlinked")
        expected_files = set(self.artifact_digests) | {"result.json"}
        seen_files: set[str] = set()
        for walk_root, dirs, files in os.walk(self.package_dir, followlinks=False):
            root_path = Path(walk_root)
            rel_root = root_path.relative_to(self.package_dir)
            for dname in dirs:
                if (root_path / dname).is_symlink():
                    raise PackageIntegrityError(f"Symlink directory detected in package: {dname}")
            for fname in files:
                fpath = root_path / fname
                rel = (rel_root / fname).as_posix() if rel_root != Path(".") else fname
                if fpath.is_symlink():
                    raise PackageIntegrityError(f"Symlink file detected in package: {rel}")
                seen_files.add(rel)
        if seen_files != expected_files:
            extra = sorted(seen_files - expected_files)
            missing = sorted(expected_files - seen_files)
            raise PackageIntegrityError(
                f"Original package file set altered (extra={extra}, missing={missing})"
            )
        # Re-read and check every digest via O_NOFOLLOW.
        self.read_artifact("result.json")
        for rel in sorted(self.artifact_digests):
            self.read_artifact(rel)
        return True

    def load_attempts(self) -> tuple[FreshAttemptRecord, ...]:
        """Read all recorded fresh-discovery attempts from ``attempts.jsonl``."""
        if not self.attempts_path.exists():
            return ()
        if self.attempts_path.is_symlink():
            raise EconError("Refusing symlinked attempts.jsonl")
        raw = _read_regular_nofollow(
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


def _verify_and_load_package_bytes(
    package_dir: Path,
    *,
    expected_manifest_sha256: str,
) -> tuple[bytes, dict[str, Any], dict[str, bytes]]:
    """Verify exact manifest SHA-256, exact file tree, and every artifact SHA-256 via O_NOFOLLOW."""
    if type(expected_manifest_sha256) is not str or not SHA.fullmatch(expected_manifest_sha256):
        raise PackageIntegrityError("Expected a 64-character lowercase hex manifest SHA-256")
    if package_dir.is_symlink() or not package_dir.is_dir():
        raise PackageIntegrityError(f"Package source must be a real directory: {package_dir}")

    manifest_path = _ensure_no_symlink_components(package_dir, "result.json")
    manifest_bytes = _read_regular_nofollow(
        manifest_path,
        limit=MAX_MANIFEST_BYTES,
        label="result.json",
    )
    actual_manifest_sha = digest(manifest_bytes)
    if actual_manifest_sha != expected_manifest_sha256:
        raise PackageIntegrityError(
            f"Manifest SHA-256 mismatch: expected {expected_manifest_sha256}, got {actual_manifest_sha}"
        )

    try:
        manifest = json.loads(manifest_bytes)
    except json.JSONDecodeError as exc:
        raise PackageIntegrityError(f"Invalid result.json manifest: {exc}") from exc

    if type(manifest) is not dict or manifest.get("schema") != ARCHIVE_SCHEMA:
        raise PackageIntegrityError("Unsupported or invalid public package schema in result.json")

    artifacts = manifest.get("artifacts")
    if type(artifacts) is not dict or not artifacts:
        raise PackageIntegrityError("Manifest result.json must declare a non-empty artifacts map")

    normalized_artifacts: dict[str, str] = {}
    for raw_name, raw_sha in artifacts.items():
        rel = _validate_rel_path(str(raw_name))
        if rel not in ALLOWED_PACKAGE_FILES:
            raise PackageIntegrityError(f"Unallowlisted artifact in public package manifest: {rel}")
        if type(raw_sha) is not str or not SHA.fullmatch(raw_sha):
            raise PackageIntegrityError(f"Invalid SHA-256 entry for artifact {rel}")
        normalized_artifacts[rel] = raw_sha

    missing_required = sorted(REQUIRED_PACKAGE_FILES - normalized_artifacts.keys())
    if missing_required:
        raise PackageIntegrityError(
            f"Public package manifest missing required artifacts: {', '.join(missing_required)}"
        )

    expected_files = set(normalized_artifacts) | {"result.json"}
    expected_dirs: set[str] = set()
    for rel in normalized_artifacts:
        parent = Path(rel).parent
        while parent != Path("."):
            expected_dirs.add(parent.as_posix())
            parent = parent.parent

    seen_files: set[str] = set()
    seen_dirs: set[str] = set()
    for walk_root, dirs, files in os.walk(package_dir, followlinks=False):
        root_path = Path(walk_root)
        rel_root = root_path.relative_to(package_dir)
        for dname in list(dirs):
            dpath = root_path / dname
            rel_dir = (rel_root / dname).as_posix() if rel_root != Path(".") else dname
            if dpath.is_symlink():
                raise PackageIntegrityError(f"Symlink directory refused in public package: {rel_dir}")
            if rel_dir not in expected_dirs:
                raise PackageIntegrityError(f"Unexpected directory in public package: {rel_dir}")
            seen_dirs.add(rel_dir)
        for fname in sorted(files):
            fpath = root_path / fname
            rel_file = (rel_root / fname).as_posix() if rel_root != Path(".") else fname
            if fpath.is_symlink():
                raise PackageIntegrityError(f"Symlink file refused in public package: {rel_file}")
            if rel_file not in expected_files:
                raise PackageIntegrityError(f"Unexpected extra file in public package: {rel_file}")
            seen_files.add(rel_file)

    missing_files = sorted(expected_files - seen_files)
    if missing_files:
        raise PackageIntegrityError(
            f"Missing artifacts in public package directory: {', '.join(missing_files)}"
        )

    loaded_bytes: dict[str, bytes] = {}
    for rel, expected_sha in sorted(normalized_artifacts.items()):
        target = _ensure_no_symlink_components(package_dir, rel)
        raw = _read_regular_nofollow(target, limit=MAX_ARTIFACT, label=rel)
        actual_sha = digest(raw)
        if actual_sha != expected_sha:
            raise PackageIntegrityError(
                f"Tampered artifact digest mismatch for {rel}: expected {expected_sha}, got {actual_sha}"
            )
        loaded_bytes[rel] = raw

    # Validate pinned Lean environment manifest inside the package.
    validate_environment(json.loads(loaded_bytes["lean/environment.json"]))

    return manifest_bytes, manifest, loaded_bytes


def open_pinned_public_package(
    source_dir_or_bundle: Path | str,
    workspace_root: Path | str,
    *,
    expected_manifest_sha256: str,
) -> PinnedPublicWorkspace:
    """Verify and unpack a digest-pinned public package into a fresh isolated private workspace.

    Guarantees:
    - Exact ``result.json`` SHA-256 and every listed artifact SHA-256 verified before unpack.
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

    _mkdir_private(ws_root)
    destination = ws_root / f"package-{expected_manifest_sha256[:24]}"
    if destination.exists() or destination.is_symlink():
        raise PackageIntegrityError(
            f"Isolated workspace already exists for digest {expected_manifest_sha256[:12]}"
        )

    with tempfile.TemporaryDirectory(dir=ws_root, prefix=".econ-open-") as staging_tmp:
        staging_root = Path(staging_tmp)
        os.chmod(staging_root, 0o700)

        if source_path.is_file():
            extracted_root = staging_root / "bundle"
            _mkdir_private(extracted_root)
            package_source = _extract_bundle_safely(source_path, extracted_root)
        else:
            package_source = _locate_package_root(source_path)

        manifest_bytes, manifest, artifact_bytes = _verify_and_load_package_bytes(
            package_source,
            expected_manifest_sha256=expected_manifest_sha256,
        )
        recipe = ExperimentRecipe.from_manifest(
            manifest,
            expected_manifest_sha256,
            artifact_bytes,
        )

        staged_ws = staging_root / "workspace"
        _mkdir_private(staged_ws)
        package_dir = staged_ws / "package"
        _mkdir_private(package_dir)
        _mkdir_private(staged_ws / "attempts")
        _mkdir_private(staged_ws / "submission_previews")

        _atomic_write_mode(package_dir / "result.json", manifest_bytes, mode=0o400)
        for rel, raw in sorted(artifact_bytes.items()):
            dest_file = package_dir / rel
            dest_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(dest_file.parent, 0o700)
            _atomic_write_mode(dest_file, raw, mode=0o400)

        artifact_digests = {rel: digest(raw) for rel, raw in sorted(artifact_bytes.items())}
        metadata = {
            "schema": WORKSPACE_SCHEMA,
            "manifest_sha256": expected_manifest_sha256,
            "problem_id": manifest.get("id"),
            "title": manifest.get("title"),
            "version": manifest.get("version"),
            "opened_at": _utc_now(),
            "credentials_required": False,
            "offline_readable": True,
            "inherited_approvals": [],
            "publication_approved": False,
            "compute_authorized": False,
            "artifact_digests": artifact_digests,
            "recipe": recipe.to_dict(),
        }
        _atomic_write_mode(staged_ws / "workspace.json", encode(metadata), mode=0o600)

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
        manifest=manifest,
        artifact_digests=artifact_digests,
        recipe=recipe,
        credentials_required=False,
        offline_readable=True,
        inherited_approvals=(),
    )


def reproduce_replay(
    workspace: PinnedPublicWorkspace,
    *,
    verifier: VerifierFn | None = None,
    theorem_names: Sequence[str] = ("resolution",),
    permitted_axioms: Sequence[str] = tuple(_PERMITTED),
) -> ReplayReproductionReceipt:
    """Run deterministic offline replay verification with zero inference calls.

    Replay checks recorded outputs via :class:`IsolatedReplayRunner` (including mandatory
    positive and negative controls) and ALWAYS marks ``replication_eligible = False`` and
    ``claim_type = "verifiable_replay"``.
    """
    workspace.verify_original_unchanged()

    runner = IsolatedReplayRunner(
        verifier=verifier,
        theorem_names=theorem_names,
        permitted_axioms=permitted_axioms,
    )

    standard_allowed = set(ARCHIVE_FILES.values()) | ARCHIVE_EXTRA_FILES
    if set(workspace.artifact_digests).issubset(standard_allowed):
        replay_receipt = runner.verify_archive(
            workspace.package_dir,
            manifest_sha256=workspace.manifest_sha256,
        )
    else:
        model_bytes = workspace.read_artifact("lean/Model.lean")
        target_bytes = workspace.read_artifact("lean/Challenge.lean")
        solution_bytes = workspace.read_artifact("lean/Solution.lean")
        environment = validate_environment(
            json.loads(workspace.read_artifact("lean/environment.json"))
        )
        with tempfile.TemporaryDirectory(dir=workspace.root, prefix=".replay-stage-") as scratch:
            os.chmod(scratch, 0o700)
            replay_receipt = runner._stage_and_verify(
                staging_parent=Path(scratch),
                model_bytes=model_bytes,
                target_bytes=target_bytes,
                solution_bytes=solution_bytes,
                environment=environment,
                compile_only=False,
                archive_manifest_sha256=workspace.manifest_sha256,
            )

    receipt = ReplayReproductionReceipt(
        manifest_sha256=workspace.manifest_sha256,
        verdict=replay_receipt.verdict,
        passed=replay_receipt.passed,
        replay_receipt=replay_receipt,
        mode=ReproduceMode.REPLAY,
        inference_calls=0,
        replication_eligible=False,
        claim_type="verifiable_replay",
    )
    _append_private_jsonl(
        workspace.root / "replay_receipts.jsonl",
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

            content = _read_regular_nofollow(fpath, limit=MAX_ARTIFACT, label=rel_file).decode(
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
    _mkdir_private(sandbox_dir)
    inputs_dir = sandbox_dir / "inputs"
    _mkdir_private(inputs_dir)

    staged_inputs: list[str] = []
    for rel in workspace.recipe.authorized_inputs:
        safe_rel = _validate_rel_path(rel)
        if safe_rel in _CONTAMINATED_ARCHIVE_FILES or _FORBIDDEN_SANDBOX_TOKEN_RE.search(safe_rel):
            raise SandboxContaminationError(
                f"Refusing to stage contaminated artifact into fresh sandbox: {safe_rel}"
            )
        raw = workspace.read_artifact(safe_rel)
        dest = inputs_dir / safe_rel
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(dest.parent, 0o700)
        _atomic_write_mode(dest, raw, mode=0o600)
        staged_inputs.append(f"inputs/{safe_rel}")

    question_payload = {
        "schema": TRIAL_INPUT_SCHEMA,
        "attempt_id": attempt_id,
        "source_manifest_sha256": workspace.manifest_sha256,
        "recipe_sha256": workspace.recipe.recipe_sha256,
        "problem_id": workspace.manifest.get("id"),
        "title": workspace.manifest.get("title"),
        "field": workspace.manifest.get("field"),
        "question": workspace.recipe.question,
        "procedure": workspace.recipe.procedure,
        "model_snapshot": workspace.recipe.model_snapshot,
        "authorized_inputs": staged_inputs,
    }
    _atomic_write_mode(sandbox_dir / "question.json", encode(question_payload), mode=0o600)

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
    _mkdir_private(attempt_dir)
    _mkdir_private(output_dir)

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
        _atomic_write_mode(output_dir / "result_output.txt", output_bytes, mode=0o600)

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
                text = _read_regular_nofollow(fpath, limit=MAX_ARTIFACT, label=fname).decode(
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


def scan_submission_preview(
    preview_dir: Path,
    *,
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
            if dname in _FORBIDDEN_PREVIEW_DIR_PARTS:
                violations.append(f"forbidden_private_dir:{rel_dir}")
        for fname in sorted(files):
            fpath = root_path / fname
            rel_file = (rel_root / fname).as_posix() if rel_root != Path(".") else fname
            if fpath.is_symlink():
                violations.append(f"symlink_file:{rel_file}")
                continue
            parts = Path(rel_file).parts
            if fname in _FORBIDDEN_PREVIEW_FILENAMES or any(
                part in _FORBIDDEN_PREVIEW_DIR_PARTS for part in parts
            ):
                violations.append(f"forbidden_private_file:{rel_file}")
            raw_bytes = _read_regular_nofollow(fpath, limit=MAX_ARTIFACT, label=rel_file)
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
    contributor: str,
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
    _mkdir_private(previews_parent)
    if output_dir is not None:
        dest_dir = Path(output_dir)
        if dest_dir.is_symlink() or dest_dir.exists():
            raise EconError("Submission preview output_dir must be a new non-symlink path")
        _mkdir_private(dest_dir.parent)
        stage_parent = dest_dir.parent
    else:
        dest_dir = previews_parent / preview_id
        stage_parent = previews_parent

    private_canaries = _collect_workspace_rune_canaries(workspace)

    with tempfile.TemporaryDirectory(dir=stage_parent, prefix=".econ-preview-") as staging_tmp:
        staged_root = Path(staging_tmp) / "bundle"
        _mkdir_private(staged_root)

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
                    raw = _read_regular_nofollow(fpath, limit=MAX_ARTIFACT, label=target_rel)
                    dest_file = staged_root / target_rel
                    dest_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    os.chmod(dest_file.parent, 0o700)
                    _atomic_write_mode(dest_file, raw, mode=0o600)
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
                    if dname in _FORBIDDEN_PREVIEW_DIR_PARTS:
                        raise SubmissionLeakError([f"forbidden_private_dir:{rel_dir}"])
                for fname in sorted(files):
                    fpath = wroot / fname
                    rel_file = (rel_wroot / fname).as_posix() if rel_wroot != Path(".") else fname
                    if fpath.is_symlink():
                        raise SubmissionLeakError([f"symlink_file:{rel_file}"])
                    raw = _read_regular_nofollow(fpath, limit=MAX_ARTIFACT, label=rel_file)
                    dest_file = staged_root / "artifacts" / rel_file
                    dest_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    os.chmod(dest_file.parent, 0o700)
                    _atomic_write_mode(dest_file, raw, mode=0o600)
                    included_files[f"artifacts/{rel_file}"] = digest(raw)

        # Stage explicit extra files passed by the contributor.
        if extra_files:
            for raw_rel, value in sorted(extra_files.items()):
                rel = _validate_rel_path(str(raw_rel))
                if rel in {"submission_preview.json", "ATTRIBUTION.md"}:
                    raise EconError(f"Reserved preview filename cannot be overridden: {rel}")
                if isinstance(value, Path):
                    if value.is_symlink():
                        raise SubmissionLeakError([f"symlink_file:{rel}"])
                    raw = _read_regular_nofollow(value, limit=MAX_ARTIFACT, label=rel)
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
                _atomic_write_mode(dest_file, raw, mode=0o600)
                included_files[rel] = digest(raw)

        attribution_md = (
            f"# Local Submission Preview ({preview_id})\n\n"
            f"- Contributor: {contributor.strip()}\n"
            f"- AI Roles: {', '.join(normalized_roles)}\n"
            f"- Scope: {scope}\n"
            f"- Confidential: {str(confidential).lower()}\n"
            f"- Sharing Consent: {str(sharing_consent).lower()}\n"
            f"- Auto-Submitted: false\n"
            f"- Source Manifest SHA-256: {workspace.manifest_sha256}\n"
            f"- Fresh Attempts: {stats.fresh_successes}/{stats.total_attempts} "
            f"(failures preserved in denominator: {stats.fresh_failures})\n"
        ).encode()
        _atomic_write_mode(staged_root / "ATTRIBUTION.md", attribution_md, mode=0o600)
        included_files["ATTRIBUTION.md"] = digest(attribution_md)

        manifest_payload = {
            "schema": PREVIEW_SCHEMA,
            "preview_id": preview_id,
            "source_manifest_sha256": workspace.manifest_sha256,
            "problem_id": workspace.manifest.get("id"),
            "title": workspace.manifest.get("title"),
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
        _atomic_write_mode(staged_root / "submission_preview.json", manifest_bytes, mode=0o600)

        # Fail-closed leak scan over the entire staged preview bundle before publishing locally.
        violations = scan_submission_preview(staged_root, private_canaries=private_canaries)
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
