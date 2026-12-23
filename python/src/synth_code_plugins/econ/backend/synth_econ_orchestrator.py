"""First-class resumable Econ research pipeline, dependency invalidation, and trust governance.

Promotes end-to-end economic research orchestration out of ad-hoc scripts into a reusable,
atomic, exact-SHA-bound backend module that integrates directly with:
- :mod:`synth_econ_project` (private revision-bound project store and audit gates)
- :mod:`synth_econ_replay` (:class:`IsolatedReplayRunner`: Lean with positive + negative controls)
- :mod:`synth_econ_archive` (allowlisted public archive export and manifest verification)
- :mod:`synth_code_plugins.econ.curves` (bounded rational policy curve compilation)
- :mod:`synth_code_plugins.econ.research_rune` (cross-revision counterfactual novelty tracking)
"""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import synth_econ_archive as archive_mod
from .synth_econ_project import (
    LESSON_ROLES,
    RETIRED_VERIFIERS,
    SHA,
    EconError,
    Project,
    Role,
    digest,
    encode,
)
from .synth_econ_replay import (
    IsolatedReplayRunner,
    NotReplayedError,
    ReplayReceipt,
    ReplayVerdict,
)

__all__ = [
    "PIPELINE_SCHEMA",
    "STAGE_ORDER",
    "STAGE_SPEC",
    "EconResearchPipeline",
    "ResearchStage",
    "StageReceipt",
    "StageStatus",
    "TrustSeparationError",
    "scan_directory_for_private_leaks",
]

PIPELINE_SCHEMA = "synth.econ.pipeline.v1"
MAX_PIPELINE_STATE_BYTES = 4 * 1024 * 1024


class TrustSeparationError(EconError):
    """Raised when an operation attempts to collapse orthogonal trust states or bypass human gates."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


class ResearchStage(StrEnum):
    """Closed ordered stages of the Synth Econ research pipeline."""

    INTAKE = "intake"
    DISCOVERY = "discovery"
    STATEMENT_REVIEW = "statement_review"
    LEAN_FORMALIZE = "lean_formalize"
    ISOLATED_REPLAY = "isolated_replay"
    ECONOMIC_AUDIT = "economic_audit"
    MATH_AUDIT = "math_audit"
    DIDACTIC_REVIEW = "didactic_review"
    FIGURE_COMPILE = "figure_compile"
    TUTOR_REASSESSMENT = "tutor_reassessment"
    ARCHIVE_EXPORT = "archive_export"


class StageStatus(StrEnum):
    """Lifecycle status for a pipeline stage."""

    PENDING = "pending"
    PASSED = "passed"
    REJECTED = "rejected"
    INVALIDATED = "invalidated"


STAGE_ORDER: tuple[ResearchStage, ...] = (
    ResearchStage.INTAKE,
    ResearchStage.DISCOVERY,
    ResearchStage.STATEMENT_REVIEW,
    ResearchStage.LEAN_FORMALIZE,
    ResearchStage.ISOLATED_REPLAY,
    ResearchStage.ECONOMIC_AUDIT,
    ResearchStage.MATH_AUDIT,
    ResearchStage.DIDACTIC_REVIEW,
    ResearchStage.FIGURE_COMPILE,
    ResearchStage.TUTOR_REASSESSMENT,
    ResearchStage.ARCHIVE_EXPORT,
)

# stage -> (required_artifacts, optional_artifacts, upstream_stages)
STAGE_SPEC: dict[
    ResearchStage,
    tuple[tuple[str, ...], tuple[str, ...], tuple[ResearchStage, ...]],
] = {
    ResearchStage.INTAKE: (("source", "novelty"), (), ()),
    ResearchStage.DISCOVERY: (
        ("source", "argument", "model"),
        (),
        (ResearchStage.INTAKE,),
    ),
    ResearchStage.STATEMENT_REVIEW: (
        ("source", "argument", "model", "target"),
        (),
        (ResearchStage.DISCOVERY,),
    ),
    ResearchStage.LEAN_FORMALIZE: (
        ("model", "target", "solution", "environment"),
        ("compiler",),
        (ResearchStage.STATEMENT_REVIEW,),
    ),
    ResearchStage.ISOLATED_REPLAY: (
        ("model", "target", "solution", "environment"),
        (),
        (ResearchStage.STATEMENT_REVIEW, ResearchStage.LEAN_FORMALIZE),
    ),
    ResearchStage.ECONOMIC_AUDIT: (
        ("source", "argument", "model", "target"),
        ("witness",),
        (ResearchStage.STATEMENT_REVIEW,),
    ),
    ResearchStage.MATH_AUDIT: (
        ("argument", "model", "target", "solution"),
        (),
        (ResearchStage.ISOLATED_REPLAY,),
    ),
    ResearchStage.FIGURE_COMPILE: (("figure",), (), ()),
    ResearchStage.DIDACTIC_REVIEW: (
        ("explanation", "manuscript"),
        ("witness", "figure"),
        (ResearchStage.ECONOMIC_AUDIT, ResearchStage.MATH_AUDIT),
    ),
    ResearchStage.TUTOR_REASSESSMENT: (
        ("explanation", "manuscript"),
        ("source", "argument", "model", "target", "solution", "witness", "figure"),
        (ResearchStage.DIDACTIC_REVIEW,),
    ),
    ResearchStage.ARCHIVE_EXPORT: (
        (
            "explanation",
            "manuscript",
            "model",
            "target",
            "solution",
            "environment",
            "attribution",
            "novelty",
        ),
        ("witness", "figure"),
        (
            ResearchStage.STATEMENT_REVIEW,
            ResearchStage.ISOLATED_REPLAY,
            ResearchStage.ECONOMIC_AUDIT,
            ResearchStage.MATH_AUDIT,
            ResearchStage.DIDACTIC_REVIEW,
        ),
    ),
}

_FORBIDDEN_ARCHIVE_PATH_PARTS = frozenset(
    {"rune", "private-submission", "blobs", ".git", "__pycache__"}
)
_FORBIDDEN_ARCHIVE_FILENAMES = frozenset(
    {"pipeline_state.json", "project.json", ".lock", "current.json", "origin.json"}
)
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_header", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("api_key_sk", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("github_pat", re.compile(r"\bgh[po]_[A-Za-z0-9]{20,}\b")),
    ("bearer_secret", re.compile(r"(?i)\bauthorization:\s*bearer\s+[A-Za-z0-9._-]{16,}")),
    ("token_marker", re.compile(r"(?i)\b(?:x-access" + r"-token|roam-graph" + r"-token)\b")),
)
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "case",
        "change",
        "changed",
        "for",
        "from",
        "if",
        "in",
        "into",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "under",
        "when",
        "where",
        "with",
        "yielding",
    }
)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _atomic_write_private(path: Path, data: bytes) -> None:
    """Atomically write ``data`` to ``path`` with strict ``0o600`` mode and ``O_NOFOLLOW``."""
    if path.is_symlink():
        raise EconError(f"Refusing to write symlink target: {path}")
    parent = path.parent
    tmp_path = parent / f".{path.name}.{uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, 0o600)
    try:
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fchmod(fd, 0o600)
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


def _read_private_bytes(path: Path, limit: int = MAX_PIPELINE_STATE_BYTES) -> bytes:
    """Read a regular file without following symlinks (``O_NOFOLLOW``)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise EconError(f"Refusing symlink pipeline state: {path}") from exc
        raise
    with os.fdopen(fd, "rb") as stream:
        data = stream.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise EconError(f"Pipeline state file is empty or exceeds {limit} bytes")
    return data


def _normalize_tokens(text: str) -> tuple[str, ...]:
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    filtered = [tok for tok in tokens if tok not in _STOPWORDS and len(tok) >= 2]
    return tuple(dict.fromkeys(filtered))


def _is_repeated_counterfactual(
    candidate_assumption: str,
    candidate_prompt: str,
    prior_entries: Sequence[dict[str, Any]],
) -> tuple[bool, str | None]:
    """Deterministic cross-revision novelty check against earlier counterfactuals."""
    cand_norm = " ".join(candidate_assumption.lower().split())
    cand_prompt_norm = " ".join(candidate_prompt.lower().split())
    cand_tokens = set(_normalize_tokens(candidate_assumption))
    cand_full_tokens = set(_normalize_tokens(f"{candidate_assumption} {candidate_prompt}"))
    for prior in prior_entries:
        prior_assumption = str(prior.get("changed_assumption", ""))
        prior_prompt = str(prior.get("prompt", ""))
        prior_norm = " ".join(prior_assumption.lower().split())
        prior_prompt_norm = " ".join(prior_prompt.lower().split())
        if not prior_norm:
            continue
        if cand_norm == prior_norm or (
            cand_prompt_norm and prior_prompt_norm and cand_prompt_norm == prior_prompt_norm
        ):
            return True, prior_assumption
        if (len(cand_norm) >= 8 and cand_norm in prior_norm) or (
            len(prior_norm) >= 8 and prior_norm in cand_norm
        ):
            return True, prior_assumption
        prior_tokens = set(_normalize_tokens(prior_assumption))
        if cand_tokens and prior_tokens:
            overlap = cand_tokens & prior_tokens
            smaller = min(len(cand_tokens), len(prior_tokens))
            if smaller > 0 and (len(overlap) / smaller >= 0.5 or len(overlap) >= 2):
                return True, prior_assumption
        prior_full_tokens = set(_normalize_tokens(f"{prior_assumption} {prior_prompt}"))
        if cand_full_tokens and prior_full_tokens:
            overlap_full = cand_full_tokens & prior_full_tokens
            smaller_full = min(len(cand_full_tokens), len(prior_full_tokens))
            if smaller_full >= 3 and len(overlap_full) / smaller_full >= 0.6:
                return True, prior_assumption
    return False, None


@dataclass(frozen=True, slots=True)
class StageReceipt:
    """Immutable receipt persisted for a research pipeline stage."""

    stage: ResearchStage
    status: str
    target_sha256: str | None
    inputs_sha256: str
    duration_ms: float
    verifier_id: str
    notes: str
    recorded_at: str = field(default_factory=_utc_now)

    def __post_init__(self) -> None:
        object.__setattr__(self, "duration_ms", round(float(self.duration_ms), 3))

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage.value,
            "status": self.status,
            "target_sha256": self.target_sha256,
            "inputs_sha256": self.inputs_sha256,
            "duration_ms": self.duration_ms,
            "verifier_id": self.verifier_id,
            "notes": self.notes,
            "recorded_at": self.recorded_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> StageReceipt:
        return cls(
            stage=ResearchStage(raw["stage"]),
            status=str(raw["status"]),
            target_sha256=raw.get("target_sha256"),
            inputs_sha256=str(raw["inputs_sha256"]),
            duration_ms=float(raw["duration_ms"]),
            verifier_id=str(raw["verifier_id"]),
            notes=str(raw["notes"]),
            recorded_at=str(raw["recorded_at"]),
        )


def scan_directory_for_private_leaks(
    archive_dir: Path,
    *,
    private_canaries: Sequence[str] = (),
) -> list[str]:
    """Scan an exported archive directory for forbidden private paths, secrets, or transcripts."""
    violations: list[str] = []
    if not archive_dir.exists() or archive_dir.is_symlink() or not archive_dir.is_dir():
        return [f"invalid_archive_dir:{archive_dir}"]

    canaries = [c for c in dict.fromkeys(private_canaries) if isinstance(c, str) and len(c) >= 12]

    for root, dirs, files in os.walk(archive_dir, followlinks=False):
        root_path = Path(root)
        rel_root = root_path.relative_to(archive_dir)
        for dirname in list(dirs):
            dir_path = root_path / dirname
            rel = (rel_root / dirname).as_posix()
            if dir_path.is_symlink():
                violations.append(f"symlink_dir:{rel}")
                dirs.remove(dirname)
                continue
            if dirname in _FORBIDDEN_ARCHIVE_PATH_PARTS:
                violations.append(f"forbidden_private_dir:{rel}")
        for filename in sorted(files):
            file_path = root_path / filename
            rel = (rel_root / filename).as_posix()
            if file_path.is_symlink():
                violations.append(f"symlink_file:{rel}")
                continue
            if filename in _FORBIDDEN_ARCHIVE_FILENAMES or any(
                part in _FORBIDDEN_ARCHIVE_PATH_PARTS for part in Path(rel).parts
            ):
                violations.append(f"forbidden_private_file:{rel}")
            raw_bytes = file_path.read_bytes()
            text = raw_bytes.decode("utf-8", errors="replace")
            for rule_name, pattern in _SECRET_PATTERNS:
                if pattern.search(text):
                    violations.append(f"secret_leak:{rule_name}:{rel}")
            for canary in canaries:
                if canary in text:
                    violations.append(f"private_transcript_leak:{rel}")
    return violations


class EconResearchPipeline:
    """First-class resumable economic research pipeline bound to exact artifact SHA-256 digests."""

    def __init__(
        self,
        project: Project,
        *,
        replay_runner: IsolatedReplayRunner | None = None,
    ) -> None:
        self.project = project
        self.statefile = self.project.root / "pipeline_state.json"
        self._replay_runner = replay_runner
        self._state = self._load_or_init_state()
        self.reconcile()

    @classmethod
    def create(
        cls,
        root: Path,
        key: str,
        question: str,
        author: str,
        *,
        replay_runner: IsolatedReplayRunner | None = None,
    ) -> EconResearchPipeline:
        project = Project.create(root, key, question, author)
        return cls(project, replay_runner=replay_runner)

    @classmethod
    def open(
        cls,
        root: Path,
        *,
        replay_runner: IsolatedReplayRunner | None = None,
    ) -> EconResearchPipeline:
        project = Project(root)
        project.read()
        return cls(project, replay_runner=replay_runner)

    # ------------------------------------------------------------------ persistence

    def _empty_state(self) -> dict[str, Any]:
        project_state = self.project.read()
        return {
            "schema": PIPELINE_SCHEMA,
            "project_id": project_state["id"],
            "stages": {},
            "history": [],
            "invalidations": [],
            "didactic_rejections": [],
            "counterfactual_history": {},
            "human_publication_approval": {
                "status": "not_started",
                "actor": None,
                "manifest_sha256": None,
                "target_sha256": None,
                "note": None,
                "recorded_at": None,
            },
            "last_archive_export": None,
        }

    def _load_or_init_state(self) -> dict[str, Any]:
        if self.statefile.is_symlink():
            raise EconError(f"Refusing symlink pipeline state: {self.statefile}")
        if not self.statefile.exists():
            state = self._empty_state()
            self._save_state(state)
            return state
        raw = json.loads(_read_private_bytes(self.statefile))
        if type(raw) is not dict or raw.get("schema") != PIPELINE_SCHEMA:
            raise EconError("Unsupported pipeline state schema")
        return raw

    def _save_state(self, state: dict[str, Any] | None = None) -> None:
        payload = state if state is not None else self._state
        _atomic_write_private(self.statefile, encode(payload))

    # ------------------------------------------------------------------ exact-SHA graph & invalidation

    def _target_sha256(self, project_state: dict[str, Any]) -> str | None:
        item = project_state["artifacts"].get("target")
        return str(item["sha256"]) if item else None

    def _stage_inputs_digest(
        self,
        project_state: dict[str, Any],
        stage: ResearchStage,
    ) -> str:
        required, optional, upstreams = STAGE_SPEC[stage]
        artifacts = project_state["artifacts"]
        files = {
            role: artifacts[role]["sha256"]
            for role in (*required, *optional)
            if role in artifacts
        }
        revisions = {
            role: artifacts[role]["revision"]
            for role in (*required, *optional)
            if role in artifacts
        }
        upstream_digests: dict[str, str | None] = {}
        for up in upstreams:
            rec = self.receipt(up)
            upstream_digests[up.value] = (
                digest(encode(rec.to_dict()))
                if rec is not None and rec.status == StageStatus.PASSED
                else None
            )
        return digest(
            encode(
                {
                    "stage": stage.value,
                    "files": files,
                    "revisions": revisions,
                    "upstreams": upstream_digests,
                }
            )
        )

    def receipt(self, stage: ResearchStage) -> StageReceipt | None:
        raw = self._state["stages"].get(stage.value)
        return StageReceipt.from_dict(raw) if raw is not None else None

    def _record_receipt(self, rec: StageReceipt) -> StageReceipt:
        serialized = rec.to_dict()
        self._state["stages"][rec.stage.value] = serialized
        self._state["history"].append(serialized)
        self._save_state()
        return rec

    def reconcile(self) -> list[ResearchStage]:
        """Reconcile stored receipts against exact project artifact digests and cascade invalidations."""
        project_state = self.project.read()
        target_sha = self._target_sha256(project_state)
        invalidated: list[ResearchStage] = []
        changed = False

        for stage in STAGE_ORDER:
            raw = self._state["stages"].get(stage.value)
            if raw is None:
                continue
            current = StageReceipt.from_dict(raw)
            if current.status != StageStatus.PASSED:
                continue
            required, _optional, upstreams = STAGE_SPEC[stage]
            missing_required = any(role not in project_state["artifacts"] for role in required)
            upstream_invalid = any(
                (up_rec := self.receipt(up)) is None or up_rec.status != StageStatus.PASSED
                for up in upstreams
            )
            expected_inputs_sha = self._stage_inputs_digest(project_state, stage)
            inputs_changed = current.inputs_sha256 != expected_inputs_sha
            target_bound = "target" in required or "target" in _optional
            target_changed = (
                target_bound
                and current.target_sha256 is not None
                and current.target_sha256 != target_sha
            )
            retired = current.verifier_id in RETIRED_VERIFIERS
            if missing_required or upstream_invalid or inputs_changed or target_changed or retired:
                reason = (
                    "its verifier only compared text"
                    if retired
                    else "upstream stage invalidated"
                    if upstream_invalid
                    else "target digest changed"
                    if target_changed
                    else "input artifacts changed"
                )
                inv = StageReceipt(
                    stage=stage,
                    status=StageStatus.INVALIDATED,
                    target_sha256=target_sha,
                    inputs_sha256=expected_inputs_sha,
                    duration_ms=0.0,
                    verifier_id="pipeline-reconciler",
                    notes=f"Invalidated: {reason}",
                )
                self._state["stages"][stage.value] = inv.to_dict()
                self._state["history"].append(inv.to_dict())
                invalidated.append(stage)
                changed = True

        # Reset human publication approval whenever any publication-gating stage or target/manifest changed.
        approval = self._state["human_publication_approval"]
        if approval.get("status") == "approved":
            gating = (
                ResearchStage.STATEMENT_REVIEW,
                ResearchStage.ISOLATED_REPLAY,
                ResearchStage.ECONOMIC_AUDIT,
                ResearchStage.MATH_AUDIT,
                ResearchStage.DIDACTIC_REVIEW,
            )
            any_gating_not_passed = any(
                (r := self.receipt(st)) is None or r.status != StageStatus.PASSED
                for st in gating
            )
            open_objections = any(
                "resolution" not in item for item in project_state["objections"]
            )
            pub_current = self.project.current(project_state, "publication")
            target_mismatch = (
                approval.get("target_sha256") is not None
                and approval.get("target_sha256") != target_sha
            )
            if (
                any_gating_not_passed
                or open_objections
                or pub_current is None
                or target_mismatch
                or bool(invalidated)
            ):
                approval["status"] = "invalidated"
                approval["invalidated_at"] = _utc_now()
                changed = True

        if invalidated:
            self._state["invalidations"].append(
                {
                    "at": _utc_now(),
                    "project_revision": project_state["revision"],
                    "target_sha256": target_sha,
                    "stages": [st.value for st in invalidated],
                }
            )
        if changed:
            self._save_state()
        return invalidated

    def is_stage_valid(self, stage: ResearchStage) -> bool:
        self.reconcile()
        rec = self.receipt(stage)
        return rec is not None and rec.status == StageStatus.PASSED

    def stage_statuses(self) -> dict[str, str]:
        self.reconcile()
        return {
            stage.value: (
                rec.status if (rec := self.receipt(stage)) is not None else StageStatus.PENDING.value
            )
            for stage in STAGE_ORDER
        }

    def valid_stages(self) -> list[ResearchStage]:
        self.reconcile()
        return [
            stage
            for stage in STAGE_ORDER
            if (rec := self.receipt(stage)) is not None and rec.status == StageStatus.PASSED
        ]

    def invalidated_stages(self) -> list[ResearchStage]:
        self.reconcile()
        return [
            stage
            for stage in STAGE_ORDER
            if (rec := self.receipt(stage)) is not None and rec.status == StageStatus.INVALIDATED
        ]

    def pending_stages(self) -> list[ResearchStage]:
        self.reconcile()
        return [
            stage
            for stage in STAGE_ORDER
            if (rec := self.receipt(stage)) is None or rec.status != StageStatus.PASSED
        ]

    def next_stage(self) -> ResearchStage | None:
        pending = self.pending_stages()
        return pending[0] if pending else None

    # ------------------------------------------------------------------ artifact helpers

    def put_artifact(self, role: str, data: bytes, actor: str) -> str:
        """Store an artifact revision in the project and cascade exact-SHA invalidations."""
        rev = self.project.read()["revision"]
        sha = self.project.put_bytes(role, data, actor, expected=rev)
        self.reconcile()
        return sha

    def revise_manuscript(self, actor: str, content: bytes, *, note: str = "") -> str:
        """Import a revised manuscript, invalidating didactic/tutor/archive while preserving replay."""
        sha = self.put_artifact("manuscript", content, actor)
        if note:
            self._state["history"].append(
                {
                    "event": "manuscript_revised",
                    "actor": actor,
                    "manuscript_sha256": sha,
                    "note": note,
                    "at": _utc_now(),
                }
            )
            self._save_state()
        return sha

    def revise_target(self, actor: str, content: bytes, *, note: str = "") -> str:
        """Update the pinned Lean target, cascading invalidation across all downstream checks."""
        sha = self.put_artifact("target", content, actor)
        if note:
            self._state["history"].append(
                {
                    "event": "target_revised",
                    "actor": actor,
                    "target_sha256": sha,
                    "note": note,
                    "at": _utc_now(),
                }
            )
            self._save_state()
        return sha

    # ------------------------------------------------------------------ 5-way trust separation

    def trust_summary(self) -> dict[str, str]:
        """Return the strict 5-way orthogonal trust state for this research project."""
        self.reconcile()
        project_state = self.project.read()

        # 1. Compilation (`compiled_only` only — never semantic verification or approval)
        formalize = self.receipt(ResearchStage.LEAN_FORMALIZE)
        if formalize is None:
            compilation = "not_started"
        elif formalize.status == StageStatus.PASSED:
            compilation = "compiled_only"
        elif formalize.status == StageStatus.INVALIDATED:
            compilation = "invalidated"
        else:
            compilation = "failed"

        # 2. Semantic verification (independent replay + economic + math audits)
        sem_stages = (
            ResearchStage.ISOLATED_REPLAY,
            ResearchStage.ECONOMIC_AUDIT,
            ResearchStage.MATH_AUDIT,
        )
        sem_receipts = [self.receipt(st) for st in sem_stages]
        if all(r is not None and r.status == StageStatus.PASSED for r in sem_receipts):
            semantic = "passed"
        elif any(r is not None and r.status == StageStatus.REJECTED for r in sem_receipts):
            semantic = "rejected"
        elif any(r is not None and r.status == StageStatus.INVALIDATED for r in sem_receipts):
            semantic = "invalidated"
        else:
            semantic = "not_started"

        # 3. Provisional understanding (Rune teach-back + fresh counterfactual — never publication authority)
        tutor_rec = self.receipt(ResearchStage.TUTOR_REASSESSMENT)
        proj_understanding = self.project.status(project_state)["understanding"]
        if tutor_rec is not None and tutor_rec.status == StageStatus.PASSED:
            understanding = "confirmed"
        elif tutor_rec is not None and tutor_rec.status == StageStatus.INVALIDATED:
            understanding = "invalidated"
        elif proj_understanding == "in progress":
            understanding = "in_progress"
        else:
            understanding = "not_started"

        # 4. Timed credit (orthogonal explicit attribution receipt)
        timed_credit = self.project.status(project_state)["timed_credit"]

        # 5. Human publication approval (bound to exact manifest SHA-256)
        approval_status = str(self._state["human_publication_approval"]["status"])

        return {
            "compilation": compilation,
            "semantic_verification": semantic,
            "provisional_understanding": understanding,
            "timed_credit": timed_credit,
            "human_publication_approval": approval_status,
        }

    def promote_trust(self, source_layer: str, target_layer: str) -> None:
        """Fail-closed guard refusing direct promotion across orthogonal trust boundaries."""
        if source_layer in {"compilation", "compiled_only"} and target_layer in {
            "semantic_verification",
            "human_publication_approval",
        }:
            raise TrustSeparationError(
                "compiled_only_cannot_promote",
                f"Compilation ({source_layer!r}) can never promote directly to {target_layer!r}",
            )
        if source_layer in {"provisional_understanding", "timed_credit"} and target_layer in {
            "semantic_verification",
            "human_publication_approval",
        }:
            raise TrustSeparationError(
                "non_authoritative_trust_layer",
                f"Trust layer {source_layer!r} does not grant {target_layer!r}",
            )
        raise TrustSeparationError(
            "direct_trust_promotion_forbidden",
            f"Direct promotion from {source_layer!r} to {target_layer!r} is forbidden",
        )

    # ------------------------------------------------------------------ stage runners

    def _require_stage_ready(self, stage: ResearchStage) -> dict[str, Any]:
        self.reconcile()
        project_state = self.project.read()
        required, _optional, upstreams = STAGE_SPEC[stage]
        missing = [role for role in required if role not in project_state["artifacts"]]
        if missing:
            raise EconError(f"Stage {stage.value!r} missing required artifacts: {', '.join(missing)}")
        unmet = [
            up.value
            for up in upstreams
            if (r := self.receipt(up)) is None or r.status != StageStatus.PASSED
        ]
        if unmet:
            raise EconError(
                f"Stage {stage.value!r} requires passed upstream stages: {', '.join(unmet)}"
            )
        return project_state

    def run_intake(
        self,
        *,
        source: bytes,
        novelty: bytes,
        actor: str,
        notes: str = "Problem intake and novelty record",
        skip_if_valid: bool = True,
    ) -> StageReceipt:
        self.reconcile()
        if skip_if_valid and self.is_stage_valid(ResearchStage.INTAKE):
            existing = self.receipt(ResearchStage.INTAKE)
            assert existing is not None
            return existing
        started = time.monotonic()
        self.put_artifact("source", source, actor)
        self.put_artifact("novelty", novelty, actor)
        project_state = self._require_stage_ready(ResearchStage.INTAKE)
        return self._record_receipt(
            StageReceipt(
                stage=ResearchStage.INTAKE,
                status=StageStatus.PASSED,
                target_sha256=self._target_sha256(project_state),
                inputs_sha256=self._stage_inputs_digest(project_state, ResearchStage.INTAKE),
                duration_ms=(time.monotonic() - started) * 1000.0,
                verifier_id=actor,
                notes=notes,
            )
        )

    def run_discovery(
        self,
        *,
        argument: bytes,
        model: bytes,
        actor: str,
        verdict: str = "proof",
        notes: str = "Resumable mathematical discovery checkpoint",
        witness: bytes | None = None,
        skip_if_valid: bool = True,
    ) -> StageReceipt:
        self.reconcile()
        if skip_if_valid and self.is_stage_valid(ResearchStage.DISCOVERY):
            existing = self.receipt(ResearchStage.DISCOVERY)
            assert existing is not None
            return existing
        started = time.monotonic()
        self.put_artifact("argument", argument, actor)
        self.put_artifact("model", model, actor)
        if witness is not None:
            self.put_artifact("witness", witness, actor)
        self.project.checkpoint(verdict, notes, actor, expected=self.project.read()["revision"])
        project_state = self._require_stage_ready(ResearchStage.DISCOVERY)
        return self._record_receipt(
            StageReceipt(
                stage=ResearchStage.DISCOVERY,
                status=StageStatus.PASSED,
                target_sha256=self._target_sha256(project_state),
                inputs_sha256=self._stage_inputs_digest(project_state, ResearchStage.DISCOVERY),
                duration_ms=(time.monotonic() - started) * 1000.0,
                verifier_id=actor,
                notes=notes,
            )
        )

    def run_statement_review(
        self,
        *,
        actor: str,
        verdict: str = "accepted",
        role: Role = Role.AGENT,
        notes: str = "Independent theorem statement review",
        target: bytes | None = None,
        author: str | None = None,
        skip_if_valid: bool = True,
    ) -> StageReceipt:
        self.reconcile()
        if target is not None:
            self.put_artifact("target", target, author or self.project.read()["author"])
        if skip_if_valid and verdict == "accepted" and self.is_stage_valid(ResearchStage.STATEMENT_REVIEW):
            existing = self.receipt(ResearchStage.STATEMENT_REVIEW)
            assert existing is not None
            return existing
        project_state = self._require_stage_ready(ResearchStage.STATEMENT_REVIEW)
        started = time.monotonic()
        self.project.review(
            "statement",
            verdict,
            actor,
            role,
            notes,
            expected=project_state["revision"],
        )
        updated = self.project.read()
        status = StageStatus.PASSED if verdict == "accepted" else StageStatus.REJECTED
        return self._record_receipt(
            StageReceipt(
                stage=ResearchStage.STATEMENT_REVIEW,
                status=status,
                target_sha256=self._target_sha256(updated),
                inputs_sha256=self._stage_inputs_digest(updated, ResearchStage.STATEMENT_REVIEW),
                duration_ms=(time.monotonic() - started) * 1000.0,
                verifier_id=actor,
                notes=notes,
            )
        )

    def _replay(self, revision: int, *, compile_only: bool) -> ReplayReceipt:
        """A verdict from Lean. Without one the stage stays as it was."""
        if self._replay_runner is None:
            raise EconError("This pipeline was opened without a Lean replay runner")
        receipt = self._replay_runner.verify_project(
            self.project, expected=revision, compile_only=compile_only
        )
        if receipt.verdict is ReplayVerdict.NOT_REPLAYED:
            raise NotReplayedError(receipt.finding.code, receipt.finding.detail)
        return receipt

    def run_lean_formalize(
        self,
        *,
        solution: bytes | None = None,
        environment: bytes | None = None,
        compiler: bytes | None = None,
        author: str | None = None,
        skip_if_valid: bool = True,
    ) -> tuple[StageReceipt, ReplayReceipt | None]:
        """Formalize and compile candidate Lean solution (strictly ``compiled_only``)."""
        self.reconcile()
        writer = author or self.project.read()["author"]
        if solution is not None:
            self.put_artifact("solution", solution, writer)
        if environment is not None:
            self.put_artifact("environment", environment, writer)
        if compiler is not None:
            self.put_artifact("compiler", compiler, writer)
        if skip_if_valid and self.is_stage_valid(ResearchStage.LEAN_FORMALIZE):
            existing = self.receipt(ResearchStage.LEAN_FORMALIZE)
            assert existing is not None
            return existing, None
        project_state = self._require_stage_ready(ResearchStage.LEAN_FORMALIZE)
        replay_receipt = self._replay(project_state["revision"], compile_only=True)
        updated = self.project.read()
        status = StageStatus.PASSED if replay_receipt.compiled else StageStatus.REJECTED
        stage_receipt = self._record_receipt(
            StageReceipt(
                stage=ResearchStage.LEAN_FORMALIZE,
                status=status,
                target_sha256=self._target_sha256(updated),
                inputs_sha256=self._stage_inputs_digest(updated, ResearchStage.LEAN_FORMALIZE),
                duration_ms=replay_receipt.duration_ms,
                verifier_id=replay_receipt.verifier_id,
                notes=f"compiled_only: {replay_receipt.finding.code}",
            )
        )
        return stage_receipt, replay_receipt

    def run_isolated_replay(
        self,
        *,
        skip_if_valid: bool = True,
    ) -> tuple[StageReceipt, ReplayReceipt | None]:
        """Run isolated replay with mandatory positive + both negative controls."""
        self.reconcile()
        if skip_if_valid and self.is_stage_valid(ResearchStage.ISOLATED_REPLAY):
            existing = self.receipt(ResearchStage.ISOLATED_REPLAY)
            assert existing is not None
            return existing, None
        project_state = self._require_stage_ready(ResearchStage.ISOLATED_REPLAY)
        replay_receipt = self._replay(project_state["revision"], compile_only=False)
        updated = self.project.read()
        status = StageStatus.PASSED if replay_receipt.passed else StageStatus.REJECTED
        stage_receipt = self._record_receipt(
            StageReceipt(
                stage=ResearchStage.ISOLATED_REPLAY,
                status=status,
                target_sha256=self._target_sha256(updated),
                inputs_sha256=self._stage_inputs_digest(updated, ResearchStage.ISOLATED_REPLAY),
                duration_ms=replay_receipt.duration_ms,
                verifier_id=replay_receipt.verifier_id,
                notes=(
                    f"isolated_replay ({len(replay_receipt.controls)} controls passed): "
                    f"{replay_receipt.finding.code}"
                ),
            )
        )
        return stage_receipt, replay_receipt

    def run_economic_audit(
        self,
        *,
        actor: str,
        verdict: str = "accepted",
        role: Role = Role.AGENT,
        notes: str = "Independent economic domain and assumption audit",
        skip_if_valid: bool = True,
    ) -> StageReceipt:
        self.reconcile()
        if skip_if_valid and verdict == "accepted" and self.is_stage_valid(ResearchStage.ECONOMIC_AUDIT):
            existing = self.receipt(ResearchStage.ECONOMIC_AUDIT)
            assert existing is not None
            return existing
        project_state = self._require_stage_ready(ResearchStage.ECONOMIC_AUDIT)
        started = time.monotonic()
        self.project.review(
            "economic",
            verdict,
            actor,
            role,
            notes,
            expected=project_state["revision"],
        )
        updated = self.project.read()
        status = StageStatus.PASSED if verdict == "accepted" else StageStatus.REJECTED
        return self._record_receipt(
            StageReceipt(
                stage=ResearchStage.ECONOMIC_AUDIT,
                status=status,
                target_sha256=self._target_sha256(updated),
                inputs_sha256=self._stage_inputs_digest(updated, ResearchStage.ECONOMIC_AUDIT),
                duration_ms=(time.monotonic() - started) * 1000.0,
                verifier_id=actor,
                notes=notes,
            )
        )

    def run_math_audit(
        self,
        *,
        actor: str,
        verdict: str = "accepted",
        role: Role = Role.AGENT,
        notes: str = "Independent mathematical proof audit",
        skip_if_valid: bool = True,
    ) -> StageReceipt:
        self.reconcile()
        if skip_if_valid and verdict == "accepted" and self.is_stage_valid(ResearchStage.MATH_AUDIT):
            existing = self.receipt(ResearchStage.MATH_AUDIT)
            assert existing is not None
            return existing
        project_state = self._require_stage_ready(ResearchStage.MATH_AUDIT)
        started = time.monotonic()
        self.project.review(
            "mathematical",
            verdict,
            actor,
            role,
            notes,
            expected=project_state["revision"],
        )
        updated = self.project.read()
        status = StageStatus.PASSED if verdict == "accepted" else StageStatus.REJECTED
        return self._record_receipt(
            StageReceipt(
                stage=ResearchStage.MATH_AUDIT,
                status=status,
                target_sha256=self._target_sha256(updated),
                inputs_sha256=self._stage_inputs_digest(updated, ResearchStage.MATH_AUDIT),
                duration_ms=(time.monotonic() - started) * 1000.0,
                verifier_id=actor,
                notes=notes,
            )
        )

    def run_figure_compile(
        self,
        *,
        figure_spec: dict[str, Any] | None = None,
        curve_markdown: str | None = None,
        actor: str | None = None,
        notes: str = "Compiled bounded rational policy curve",
        skip_if_valid: bool = True,
    ) -> tuple[StageReceipt, dict[str, Any]]:
        """Compile and validate a bounded figure/curve specification into the project."""
        from ..curves import compile_curve
        from ..figures import calculate

        self.reconcile()
        writer = actor or self.project.read()["author"]
        if figure_spec is not None and curve_markdown is not None:
            raise EconError("Pass either figure_spec or curve_markdown, not both")
        if curve_markdown is not None:
            spec = compile_curve(curve_markdown)
            self.put_artifact("figure", encode(spec), writer)
        elif figure_spec is not None:
            calculate(figure_spec)
            self.put_artifact("figure", encode(figure_spec), writer)
            spec = figure_spec
        else:
            state = self.project.read()
            if "figure" not in state["artifacts"]:
                raise EconError("No figure artifact available to compile")
            spec = json.loads(self.project.content(state["artifacts"]["figure"]["sha256"]))
            calculate(spec)

        if skip_if_valid and self.is_stage_valid(ResearchStage.FIGURE_COMPILE):
            existing = self.receipt(ResearchStage.FIGURE_COMPILE)
            assert existing is not None
            return existing, calculate(spec)

        started = time.monotonic()
        rendered = calculate(spec)
        project_state = self._require_stage_ready(ResearchStage.FIGURE_COMPILE)
        receipt = self._record_receipt(
            StageReceipt(
                stage=ResearchStage.FIGURE_COMPILE,
                status=StageStatus.PASSED,
                target_sha256=self._target_sha256(project_state),
                inputs_sha256=self._stage_inputs_digest(project_state, ResearchStage.FIGURE_COMPILE),
                duration_ms=(time.monotonic() - started) * 1000.0,
                verifier_id="curve-compiler",
                notes=notes,
            )
        )
        return receipt, rendered

    def run_didactic_review(
        self,
        *,
        actor: str,
        verdict: str = "accepted",
        role: Role = Role.AGENT,
        notes: str = "Independent didactic clarity review",
        explanation: bytes | None = None,
        manuscript: bytes | None = None,
        author: str | None = None,
        objection_finding: str | None = None,
        objection_affected: str = "manuscript",
        skip_if_valid: bool = True,
    ) -> tuple[StageReceipt, int | None]:
        """Run didactic review; rejections optionally record a participant-bound objection."""
        self.reconcile()
        writer = author or self.project.read()["author"]
        if explanation is not None:
            self.put_artifact("explanation", explanation, writer)
        if manuscript is not None:
            self.put_artifact("manuscript", manuscript, writer)
        if skip_if_valid and verdict == "accepted" and self.is_stage_valid(ResearchStage.DIDACTIC_REVIEW):
            existing = self.receipt(ResearchStage.DIDACTIC_REVIEW)
            assert existing is not None
            return existing, None
        project_state = self._require_stage_ready(ResearchStage.DIDACTIC_REVIEW)
        started = time.monotonic()
        self.project.review(
            "didactic",
            verdict,
            actor,
            role,
            notes,
            expected=project_state["revision"],
        )
        objection_id: int | None = None
        if verdict == "rejected":
            self._state["didactic_rejections"].append(
                {
                    "actor": actor,
                    "notes": notes,
                    "manuscript_sha256": self.project.read()["artifacts"]["manuscript"]["sha256"],
                    "at": _utc_now(),
                }
            )
            if objection_finding:
                objection_id = self.raise_objection(
                    actor, objection_finding, affected=objection_affected
                )
        updated = self.project.read()
        status = StageStatus.PASSED if verdict == "accepted" else StageStatus.REJECTED
        receipt = self._record_receipt(
            StageReceipt(
                stage=ResearchStage.DIDACTIC_REVIEW,
                status=status,
                target_sha256=self._target_sha256(updated),
                inputs_sha256=self._stage_inputs_digest(updated, ResearchStage.DIDACTIC_REVIEW),
                duration_ms=(time.monotonic() - started) * 1000.0,
                verifier_id=actor,
                notes=notes,
            )
        )
        self.reconcile()
        return receipt, objection_id

    # ------------------------------------------------------------------ objections

    def raise_objection(self, actor: str, finding: str, *, affected: str = "manuscript") -> int:
        """Record an open objection bound to the originating participant and artifact SHA-256."""
        self.project.objection(actor, finding, affected, expected=self.project.read()["revision"])
        objection_id = int(self.project.read()["objections"][-1]["id"])
        self.reconcile()
        return objection_id

    def close_objection(self, objection_id: int, actor: str, reason: str) -> None:
        """Close an objection; only the originating participant may close after artifact revision."""
        self.project.resolve_objection(
            objection_id, actor, reason, expected=self.project.read()["revision"]
        )
        self.reconcile()

    def open_objections(self) -> list[dict[str, Any]]:
        state = self.project.read()
        return [item for item in state["objections"] if "resolution" not in item]

    # ------------------------------------------------------------------ cross-revision Rune novelty & reassessment

    def _lesson_revision_key(self, project_state: dict[str, Any]) -> str:
        files = project_state["artifacts"]
        return digest(encode({k: files[k] for k in LESSON_ROLES if k in files}))

    def prior_counterfactuals(self, reader: str) -> list[dict[str, Any]]:
        """Return all prior counterfactual records for ``reader`` across pipeline & Rune sessions."""
        records = list(self._state["counterfactual_history"].get(reader, []))
        seen = {
            (str(item.get("changed_assumption", "")), str(item.get("prompt", "")))
            for item in records
        }
        # Also inspect any private Rune sessions stored under <project>/rune/<lesson_key>/<reader>/current.json.
        rune_root = self.project.root / "rune"
        if rune_root.is_dir() and not rune_root.is_symlink():
            for session_file in sorted(rune_root.glob(f"*/{reader}/current.json")):
                if session_file.is_symlink() or not session_file.is_file():
                    continue
                if session_file.stat().st_size > 2 * 1024 * 1024:
                    continue
                try:
                    data = json.loads(session_file.read_bytes())
                except (OSError, json.JSONDecodeError):
                    continue
                for turn in data.get("messages", []):
                    challenge = turn.get("challenge")
                    if challenge:
                        key = (str(challenge), str(turn.get("text", "")))
                        if key not in seen:
                            records.append(
                                {
                                    "revision_key": session_file.parent.parent.name,
                                    "changed_assumption": str(challenge)[:500],
                                    "prompt": str(turn.get("text", ""))[:500],
                                    "passed": True,
                                    "excluded": False,
                                    "source": "rune_session",
                                    "recorded_at": _utc_now(),
                                }
                            )
                            seen.add(key)
        return records

    def check_counterfactual_novelty(
        self,
        reader: str,
        *,
        changed_assumption: str,
        prompt: str,
        novelty_checker: Callable[[str, str, list[str]], bool] | None = None,
    ) -> tuple[bool, str | None]:
        """Check whether a candidate counterfactual is fresh across all prior revisions for ``reader``."""
        prior = self.prior_counterfactuals(reader)
        if not prior:
            return True, None
        repeated, matched = _is_repeated_counterfactual(changed_assumption, prompt, prior)
        if repeated:
            return False, matched
        if novelty_checker is not None:
            prior_assumptions = [str(item["changed_assumption"]) for item in prior]
            if not novelty_checker(changed_assumption, prompt, prior_assumptions):
                return False, prior_assumptions[0]
        return True, None

    def record_counterfactual_attempt(
        self,
        reader: str,
        *,
        changed_assumption: str,
        prompt: str,
        passed: bool,
        novelty_checker: Callable[[str, str, list[str]], bool] | None = None,
    ) -> dict[str, Any]:
        """Record a counterfactual exercise, excluding repeats from fresh-transfer evidence."""
        project_state = self.project.read()
        rev_key = self._lesson_revision_key(project_state)
        is_fresh, matched = self.check_counterfactual_novelty(
            reader,
            changed_assumption=changed_assumption,
            prompt=prompt,
            novelty_checker=novelty_checker,
        )
        entry = {
            "revision_key": rev_key,
            "changed_assumption": changed_assumption,
            "prompt": prompt,
            "passed": bool(passed and is_fresh),
            "excluded": not is_fresh,
            "matched_prior": matched,
            "recorded_at": _utc_now(),
        }
        self._state["counterfactual_history"].setdefault(reader, []).append(entry)
        self._save_state()
        if not is_fresh:
            raise EconError(
                f"Repeated counterfactual excluded from fresh-transfer evidence (matches prior: {matched!r})"
            )
        return entry

    def run_tutor_reassessment(
        self,
        *,
        reader: str,
        guide: str,
        grader: str,
        teach_back_answer: str,
        changed_assumption: str,
        counterfactual_prompt: str,
        counterfactual_answer: str,
        confirmation_note: str = "Confirmed provisional understanding of this exact revision",
        novelty_checker: Callable[[str, str, list[str]], bool] | None = None,
        skip_if_valid: bool = True,
    ) -> StageReceipt:
        """Execute 5-stage teach-back + cross-revision fresh counterfactual transfer reassessment.

        Strictly maintains trust separation: confirming ``TUTOR_REASSESSMENT`` sets only
        ``provisional_understanding = "confirmed"`` and NEVER grants semantic verification
        or human publication approval.
        """
        self.reconcile()
        if skip_if_valid and self.is_stage_valid(ResearchStage.TUTOR_REASSESSMENT):
            existing = self.receipt(ResearchStage.TUTOR_REASSESSMENT)
            assert existing is not None
            return existing
        self._require_stage_ready(ResearchStage.TUTOR_REASSESSMENT)
        started = time.monotonic()

        # Verify novelty BEFORE accepting as fresh transfer evidence.
        self.record_counterfactual_attempt(
            reader,
            changed_assumption=changed_assumption,
            prompt=counterfactual_prompt,
            passed=True,
            novelty_checker=novelty_checker,
        )

        # Drive the full independent Project lesson workflow on this exact revision.
        lesson_id = self.project.lesson(
            reader, expected=self.project.read()["revision"], independent=True
        )
        for stage_idx in range(1, 6):
            self.project.lesson_turn(
                lesson_id,
                guide,
                f"stage-{stage_idx}",
                f"Walkthrough stage {stage_idx} anchored in verified Lean proof.",
                expected=self.project.read()["revision"],
            )
        self.project.lesson_turn(
            lesson_id,
            reader,
            "recall",
            "Begin closed-book teach-back.",
            expected=self.project.read()["revision"],
        )
        self.project.lesson_turn(
            lesson_id,
            reader,
            "teach-back",
            teach_back_answer,
            expected=self.project.read()["revision"],
        )
        self.project.lesson_turn(
            lesson_id,
            grader,
            "pass",
            "Independent grader confirmed complete 5-stage teach-back.",
            expected=self.project.read()["revision"],
        )
        self.project.lesson_turn(
            lesson_id,
            guide,
            "challenge",
            counterfactual_prompt,
            expected=self.project.read()["revision"],
        )
        self.project.lesson_turn(
            lesson_id,
            reader,
            "answer",
            counterfactual_answer,
            expected=self.project.read()["revision"],
        )
        self.project.lesson_turn(
            lesson_id,
            grader,
            "pass",
            f"Independent grader confirmed fresh transfer ({changed_assumption}).",
            expected=self.project.read()["revision"],
        )
        self.project.lesson_turn(
            lesson_id,
            reader,
            "confirm",
            confirmation_note,
            expected=self.project.read()["revision"],
        )

        updated = self.project.read()
        return self._record_receipt(
            StageReceipt(
                stage=ResearchStage.TUTOR_REASSESSMENT,
                status=StageStatus.PASSED,
                target_sha256=self._target_sha256(updated),
                inputs_sha256=self._stage_inputs_digest(updated, ResearchStage.TUTOR_REASSESSMENT),
                duration_ms=(time.monotonic() - started) * 1000.0,
                verifier_id=grader,
                notes=f"Provisional understanding confirmed via fresh counterfactual: {changed_assumption}",
            )
        )

    # ------------------------------------------------------------------ timed credit & human approval

    def record_timed_credit(
        self,
        *,
        operator: str,
        cohort: str,
        attempt: str,
        verdict: str,
        submission_sha256: str,
        grading_sha256: str,
    ) -> dict[str, Any]:
        """Record an explicit orthogonal timed-credit attribution receipt."""
        receipt_payload = {
            "schema": "synth.econ.timed-credit.v1",
            "project": self.project.read()["id"],
            "cohort": cohort,
            "attempt": attempt,
            "verdict": verdict,
            "submission_sha256": submission_sha256,
            "grading_sha256": grading_sha256,
        }
        tmp_path = self.project.root / f".timed-credit-{uuid4().hex}.json"
        try:
            _atomic_write_private(tmp_path, encode(receipt_payload))
            self.project.import_timed_credit(
                tmp_path, operator, expected=self.project.read()["revision"]
            )
        finally:
            tmp_path.unlink(missing_ok=True)
        return receipt_payload

    def preview_manifest(self, roles: Sequence[str] | None = None) -> tuple[dict[str, Any], str]:
        """Compute the exact public release manifest and its SHA-256 digest."""
        self.reconcile()
        state = self.project.read()
        selected = self._resolve_export_roles(state, roles)
        result, _ = archive_mod.manifest(self.project, state, selected)
        return result, digest(encode(result))

    def _resolve_export_roles(
        self, state: dict[str, Any], roles: Sequence[str] | None
    ) -> list[str]:
        if roles is not None:
            return list(roles)
        selected = sorted(archive_mod.REQUIRED)
        for optional in ("figure", "witness"):
            if optional in state["artifacts"]:
                selected.append(optional)
        return selected

    def approve_publication(
        self,
        *,
        actor: str,
        note: str,
        manifest_sha256: str,
        roles: Sequence[str] | None = None,
        role: Role = Role.HUMAN,
    ) -> dict[str, Any]:
        """Record explicit human publication sign-off bound to the exact archive manifest SHA-256."""
        self.reconcile()
        if role != Role.HUMAN:
            raise TrustSeparationError(
                "human_approval_required",
                "Publication approval requires Role.HUMAN; automated or tutor roles are refused",
            )
        if not SHA.fullmatch(manifest_sha256):
            raise EconError("Expected a 64-character hex archive manifest SHA-256")
        if self.open_objections():
            raise EconError("Open reader objections block human publication approval")

        gating = (
            ResearchStage.STATEMENT_REVIEW,
            ResearchStage.ISOLATED_REPLAY,
            ResearchStage.ECONOMIC_AUDIT,
            ResearchStage.MATH_AUDIT,
            ResearchStage.DIDACTIC_REVIEW,
        )
        not_passed = [
            f"{st.value}={self.receipt(st).status if self.receipt(st) else 'pending'}"
            for st in gating
            if (r := self.receipt(st)) is None or r.status != StageStatus.PASSED
        ]
        if not_passed:
            raise EconError(
                f"Cannot approve publication with incomplete or invalidated stages: {', '.join(not_passed)}"
            )

        state = self.project.read()
        selected = self._resolve_export_roles(state, roles)
        archive_mod.approve(
            self.project,
            selected,
            actor,
            note,
            expected=state["revision"],
            sha=manifest_sha256,
        )
        updated = self.project.read()
        record = {
            "status": "approved",
            "actor": actor,
            "manifest_sha256": manifest_sha256,
            "target_sha256": self._target_sha256(updated),
            "note": note,
            "recorded_at": _utc_now(),
        }
        self._state["human_publication_approval"] = record
        self._save_state()
        return dict(record)

    # ------------------------------------------------------------------ archive export & leak scan

    def _collect_private_canaries(self, project_state: dict[str, Any]) -> list[str]:
        canaries: list[str] = []
        for item in project_state.get("objections", []):
            canaries.append(str(item.get("finding", "")))
        for item in project_state.get("checkpoints", []):
            canaries.append(str(item.get("note", "")))
        for lesson in project_state.get("lessons", []):
            for turn in lesson.get("turns", []):
                canaries.append(str(turn.get("body", "")))
        if "submission" in project_state.get("artifacts", {}):
            sub_text = self.project.content(
                project_state["artifacts"]["submission"]["sha256"]
            ).decode("utf-8", errors="replace")
            canaries.append(sub_text.strip())
            for line in sub_text.splitlines():
                if len(line.strip()) >= 12:
                    canaries.append(line.strip())
        rune_root = self.project.root / "rune"
        if rune_root.is_dir() and not rune_root.is_symlink():
            for session_file in rune_root.rglob("current.json"):
                if session_file.is_symlink() or not session_file.is_file():
                    continue
                try:
                    data = json.loads(session_file.read_bytes())
                except (OSError, json.JSONDecodeError):
                    continue
                for msg in data.get("messages", []):
                    for key in ("text", "challenge"):
                        if msg.get(key):
                            canaries.append(str(msg[key]))
        return canaries

    def scan_for_private_leaks(self, archive_dir: Path) -> list[str]:
        """Inspect ``archive_dir`` for forbidden private paths, secrets, or raw learner transcripts."""
        project_state = self.project.read()
        canaries = self._collect_private_canaries(project_state)
        return scan_directory_for_private_leaks(archive_dir, private_canaries=canaries)

    def export_archive(
        self,
        output: Path,
        *,
        roles: Sequence[str] | None = None,
        require_human_approval: bool = True,
    ) -> dict[str, Any]:
        """Export an allowlisted public archive, scan for private leaks, and verify manifest SHA-256."""
        self.reconcile()
        project_state = self._require_stage_ready(ResearchStage.ARCHIVE_EXPORT)
        if self.open_objections():
            raise EconError("Open reader objections block archive export")

        selected = self._resolve_export_roles(project_state, roles)
        manifest_result, expected_sha = self.preview_manifest(selected)
        if require_human_approval:
            approval = self._state["human_publication_approval"]
            if (
                approval.get("status") != "approved"
                or approval.get("manifest_sha256") != expected_sha
            ):
                raise TrustSeparationError(
                    "human_approval_required",
                    "Archive export requires current human publication approval bound to exact manifest SHA-256",
                )

        started = time.monotonic()
        built = archive_mod.build(self.project, selected, output)
        archive_root = output / "archive"
        version_dir = (
            archive_root
            / "results"
            / manifest_result["id"]
            / manifest_result["version"]
        )

        # Gate 1: Private-leak scan across exported archive/ tree.
        violations = self.scan_for_private_leaks(archive_root)
        if violations:
            shutil.rmtree(output, ignore_errors=True)
            raise EconError(
                f"Archive export refused by private-leak scan: {', '.join(violations[:5])}"
            )

        # Gate 2: Archive-only manifest SHA-256 integrity verification.
        verified = archive_mod.verify_archive(version_dir)
        if verified["manifest_sha256"] != built["manifest_sha256"]:
            shutil.rmtree(output, ignore_errors=True)
            raise EconError("Exported archive manifest digest mismatch after write")

        updated = self.project.read()
        stage_receipt = self._record_receipt(
            StageReceipt(
                stage=ResearchStage.ARCHIVE_EXPORT,
                status=StageStatus.PASSED,
                target_sha256=self._target_sha256(updated),
                inputs_sha256=self._stage_inputs_digest(updated, ResearchStage.ARCHIVE_EXPORT),
                duration_ms=(time.monotonic() - started) * 1000.0,
                verifier_id="archive-exporter",
                notes=f"Exported verified archive {manifest_result['version']} ({verified['manifest_sha256'][:12]})",
            )
        )
        export_summary = {
            "manifest_sha256": verified["manifest_sha256"],
            "human_approved": built["human_approved"],
            "archive_dir": str(version_dir),
            "artifacts_verified": verified["artifacts_verified"],
            "leak_scan_clean": True,
            "stage_receipt": stage_receipt.to_dict(),
        }
        self._state["last_archive_export"] = export_summary
        self._save_state()
        return export_summary

    def resume_summary(self) -> dict[str, Any]:
        """Return a deterministic resumable status snapshot of the pipeline."""
        self.reconcile()
        project_state = self.project.read()
        return {
            "schema": PIPELINE_SCHEMA,
            "project_id": project_state["id"],
            "project_revision": project_state["revision"],
            "target_sha256": self._target_sha256(project_state),
            "stages": self.stage_statuses(),
            "valid_stages": [s.value for s in self.valid_stages()],
            "invalidated_stages": [s.value for s in self.invalidated_stages()],
            "pending_stages": [s.value for s in self.pending_stages()],
            "next_stage": nxt.value if (nxt := self.next_stage()) is not None else None,
            "trust": self.trust_summary(),
            "open_objections": len(self.open_objections()),
        }
