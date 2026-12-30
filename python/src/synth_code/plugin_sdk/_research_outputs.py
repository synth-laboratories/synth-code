"""Results, proofs, jobs and decisions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ._research_inputs import AttributionEntry, MetricMeasurement
from ._research_states import DecisionVerdict, EvidenceTier, JobCleanupStatus, MetricState, NoteKind
from ._research_wire import (
    LIMITS,
    AuthorKind,
    ContractErrorCode,
    ObjectRef,
    ResearchObjectKind,
    _decode_refs,
    _decode_str_tuple,
    _req_enum,
    _req_int,
    _req_sha256,
    _req_slug,
    _req_str,
    _require,
    check_exact_keys,
    to_plain_dict,
)

__all__ = (
    "ContributionPayload",
    "DecisionPayload",
    "JobPayload",
    "ProofPayload",
    "ResearchNotePayload",
    "ResultPayload",
)


@dataclass(frozen=True, slots=True)
class ResultPayload:
    experiment_ref: ObjectRef
    evidence_tier: EvidenceTier
    metrics: tuple[MetricMeasurement, ...]
    job_ref: ObjectRef | None = None
    artifact_digests: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require(
            self.experiment_ref.kind is ResearchObjectKind.EXPERIMENT,
            ContractErrorCode.INVALID_ID,
            "result.experiment_ref",
            "must reference Experiment",
        )
        _require(
            isinstance(self.evidence_tier, EvidenceTier),
            ContractErrorCode.INVALID_FIELD,
            "result.evidence_tier",
            "expected EvidenceTier",
        )
        _require(
            1 <= len(self.metrics) <= LIMITS.max_metrics_per_result,
            ContractErrorCode.LIMIT_EXCEEDED,
            "result.metrics",
            "1..128 metrics required",
        )
        if self.job_ref is not None:
            _require(
                self.job_ref.kind is ResearchObjectKind.JOB,
                ContractErrorCode.INVALID_ID,
                "result.job_ref",
                "must reference Job",
            )
        for i, dig in enumerate(self.artifact_digests):
            _req_sha256(dig, f"result.artifact_digests[{i}]")

    def to_dict(self) -> dict[str, Any]:
        return to_plain_dict(self)

    @classmethod
    def from_dict(cls, raw: object) -> ResultPayload:
        d = check_exact_keys(
            raw, frozenset({"experiment_ref", "evidence_tier", "metrics", "job_ref", "artifact_digests"}), "result"
        )
        _require(
            isinstance(d["metrics"], list) and isinstance(d["artifact_digests"], list),
            ContractErrorCode.INVALID_FIELD,
            "result",
            "expected lists",
        )
        return cls(
            ObjectRef.from_dict(d["experiment_ref"], "result.experiment_ref"),
            _req_enum(EvidenceTier, d["evidence_tier"], "result.evidence_tier"),
            tuple(MetricMeasurement.from_dict(m, f"result.metrics[{i}]") for i, m in enumerate(d["metrics"])),
            None if d["job_ref"] is None else ObjectRef.from_dict(d["job_ref"], "result.job_ref"),
            tuple(_req_sha256(x, f"result.artifact_digests[{i}]") for i, x in enumerate(d["artifact_digests"])),
        )


@dataclass(frozen=True, slots=True)
class ProofPayload:
    theorem_name: str
    verifier_kind: str
    statement_sha256: str
    checker_version: str
    job_ref: ObjectRef
    target_ref: ObjectRef | None = None

    def __post_init__(self) -> None:
        _req_slug(self.theorem_name, "proof.theorem_name")
        _req_slug(self.verifier_kind, "proof.verifier_kind")
        _req_sha256(self.statement_sha256, "proof.statement_sha256")
        _req_slug(self.checker_version, "proof.checker_version")
        _require(
            self.job_ref.kind is ResearchObjectKind.JOB,
            ContractErrorCode.INVALID_ID,
            "proof.job_ref",
            "must reference Job",
        )

    def to_dict(self) -> dict[str, Any]:
        return to_plain_dict(self)

    @classmethod
    def from_dict(cls, raw: object) -> ProofPayload:
        d = check_exact_keys(
            raw,
            frozenset(
                {"theorem_name", "verifier_kind", "statement_sha256", "checker_version", "job_ref", "target_ref"}
            ),
            "proof",
        )
        return cls(
            _req_slug(d["theorem_name"], "proof.theorem_name"),
            _req_slug(d["verifier_kind"], "proof.verifier_kind"),
            _req_sha256(d["statement_sha256"], "proof.statement_sha256"),
            _req_slug(d["checker_version"], "proof.checker_version"),
            ObjectRef.from_dict(d["job_ref"], "proof.job_ref"),
            None if d["target_ref"] is None else ObjectRef.from_dict(d["target_ref"], "proof.target_ref"),
        )


@dataclass(frozen=True, slots=True)
class JobPayload:
    """Provider-agnostic projection of a `synth.compute.job.v1` job into the Research Graph."""

    provider: str
    job_kind: str
    provider_job_id: str
    spec_digest_sha256: str
    attempt: int
    generation: int
    cleanup_status: JobCleanupStatus
    cost_state: MetricState
    cost_usd_micros: int | None = None
    cost_unavailable_reason: str | None = None
    receipt_digest_sha256: str | None = None

    def __post_init__(self) -> None:
        _req_slug(self.provider, "job.provider")
        _req_slug(self.job_kind, "job.job_kind")
        _req_slug(self.provider_job_id, "job.provider_job_id")
        _req_sha256(self.spec_digest_sha256, "job.spec_digest_sha256")
        _req_int(self.attempt, "job.attempt", low=1, high=10_000)
        _req_int(self.generation, "job.generation", low=1, high=1_000_000)
        _require(
            isinstance(self.cleanup_status, JobCleanupStatus),
            ContractErrorCode.INVALID_FIELD,
            "job.cleanup_status",
            "expected JobCleanupStatus",
        )
        _require(
            isinstance(self.cost_state, MetricState),
            ContractErrorCode.INVALID_FIELD,
            "job.cost_state",
            "expected MetricState",
        )
        if self.cost_state is MetricState.MEASURED:
            _req_int(self.cost_usd_micros, "job.cost_usd_micros", low=0, high=10**15)
            _require(
                self.cost_unavailable_reason is None,
                ContractErrorCode.INVALID_FIELD,
                "job.cost_unavailable_reason",
                "must be None when measured",
            )
        else:
            _require(
                self.cost_usd_micros is None,
                ContractErrorCode.MISSING_MEASUREMENT_COERCION,
                "job.cost_usd_micros",
                "must be None when unavailable",
            )
            _req_slug(self.cost_unavailable_reason, "job.cost_unavailable_reason")
        if self.receipt_digest_sha256 is not None:
            _req_sha256(self.receipt_digest_sha256, "job.receipt_digest_sha256")

    def to_dict(self) -> dict[str, Any]:
        return to_plain_dict(self)

    @classmethod
    def from_dict(cls, raw: object) -> JobPayload:
        d = check_exact_keys(
            raw,
            frozenset(
                {
                    "provider",
                    "job_kind",
                    "provider_job_id",
                    "spec_digest_sha256",
                    "attempt",
                    "generation",
                    "cleanup_status",
                    "cost_state",
                    "cost_usd_micros",
                    "cost_unavailable_reason",
                    "receipt_digest_sha256",
                }
            ),
            "job",
        )
        return cls(
            _req_slug(d["provider"], "job.provider"),
            _req_slug(d["job_kind"], "job.job_kind"),
            _req_slug(d["provider_job_id"], "job.provider_job_id"),
            _req_sha256(d["spec_digest_sha256"], "job.spec_digest_sha256"),
            _req_int(d["attempt"], "job.attempt", low=1, high=10_000),
            _req_int(d["generation"], "job.generation", low=1, high=1_000_000),
            _req_enum(JobCleanupStatus, d["cleanup_status"], "job.cleanup_status"),
            _req_enum(MetricState, d["cost_state"], "job.cost_state"),
            None
            if d["cost_usd_micros"] is None
            else _req_int(d["cost_usd_micros"], "job.cost_usd_micros", low=0, high=10**15),
            None
            if d["cost_unavailable_reason"] is None
            else _req_slug(d["cost_unavailable_reason"], "job.cost_unavailable_reason"),
            None
            if d["receipt_digest_sha256"] is None
            else _req_sha256(d["receipt_digest_sha256"], "job.receipt_digest_sha256"),
        )


@dataclass(frozen=True, slots=True)
class DecisionPayload:
    title: str
    verdict: DecisionVerdict
    rationale: str
    target_refs: tuple[ObjectRef, ...]
    evidence_refs: tuple[ObjectRef, ...]
    decided_by_kind: AuthorKind

    def __post_init__(self) -> None:
        _req_str(self.title, "decision.title", max_len=LIMITS.max_title_len)
        _require(
            isinstance(self.verdict, DecisionVerdict),
            ContractErrorCode.INVALID_FIELD,
            "decision.verdict",
            "expected DecisionVerdict",
        )
        _req_str(self.rationale, "decision.rationale", max_len=LIMITS.max_text_len, allow_newlines=True)
        _require(
            1 <= len(self.target_refs) <= LIMITS.max_refs_per_object,
            ContractErrorCode.LIMIT_EXCEEDED,
            "decision.target_refs",
            "at least one target_ref required",
        )
        _decode_refs(self.target_refs, "decision.target_refs")
        _decode_refs(self.evidence_refs, "decision.evidence_refs")
        _require(
            isinstance(self.decided_by_kind, AuthorKind),
            ContractErrorCode.INVALID_FIELD,
            "decision.decided_by_kind",
            "expected AuthorKind",
        )
        if self.verdict in (DecisionVerdict.PROMOTE, DecisionVerdict.PUBLISH):
            _require(
                self.decided_by_kind is AuthorKind.HUMAN,
                ContractErrorCode.PERMISSION_DENIED,
                "decision.decided_by_kind",
                "promote/publish decisions require human authority",
            )

    def to_dict(self) -> dict[str, Any]:
        return to_plain_dict(self)

    @classmethod
    def from_dict(cls, raw: object) -> DecisionPayload:
        d = check_exact_keys(
            raw,
            frozenset({"title", "verdict", "rationale", "target_refs", "evidence_refs", "decided_by_kind"}),
            "decision",
        )
        return cls(
            _req_str(d["title"], "decision.title", max_len=LIMITS.max_title_len),
            _req_enum(DecisionVerdict, d["verdict"], "decision.verdict"),
            _req_str(d["rationale"], "decision.rationale", max_len=LIMITS.max_text_len, allow_newlines=True),
            _decode_refs(d["target_refs"], "decision.target_refs"),
            _decode_refs(d["evidence_refs"], "decision.evidence_refs"),
            _req_enum(AuthorKind, d["decided_by_kind"], "decision.decided_by_kind"),
        )


@dataclass(frozen=True, slots=True)
class ResearchNotePayload:
    title: str
    body_markdown: str
    note_kind: NoteKind
    linked_refs: tuple[ObjectRef, ...] = ()
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _req_str(self.title, "research_note.title", max_len=LIMITS.max_title_len)
        _req_str(self.body_markdown, "research_note.body_markdown", max_len=LIMITS.max_text_len, allow_newlines=True)
        _require(
            isinstance(self.note_kind, NoteKind),
            ContractErrorCode.INVALID_FIELD,
            "research_note.note_kind",
            "expected NoteKind",
        )
        _decode_refs(self.linked_refs, "research_note.linked_refs")
        _decode_str_tuple(self.tags, "research_note.tags", max_items=LIMITS.max_tags_per_object, max_len=64, slug=True)

    def to_dict(self) -> dict[str, Any]:
        return to_plain_dict(self)

    @classmethod
    def from_dict(cls, raw: object) -> ResearchNotePayload:
        d = check_exact_keys(
            raw, frozenset({"title", "body_markdown", "note_kind", "linked_refs", "tags"}), "research_note"
        )
        return cls(
            _req_str(d["title"], "research_note.title", max_len=LIMITS.max_title_len),
            _req_str(
                d["body_markdown"], "research_note.body_markdown", max_len=LIMITS.max_text_len, allow_newlines=True
            ),
            _req_enum(NoteKind, d["note_kind"], "research_note.note_kind"),
            _decode_refs(d["linked_refs"], "research_note.linked_refs"),
            _decode_str_tuple(
                d["tags"], "research_note.tags", max_items=LIMITS.max_tags_per_object, max_len=64, slug=True
            ),
        )


@dataclass(frozen=True, slots=True)
class ContributionPayload:
    title: str
    summary: str
    bundle_refs: tuple[ObjectRef, ...]
    attribution: tuple[AttributionEntry, ...]
    bundle_digest_sha256: str
    license_spdx: str

    def __post_init__(self) -> None:
        _req_str(self.title, "contribution.title", max_len=LIMITS.max_title_len)
        _req_str(self.summary, "contribution.summary", max_len=LIMITS.max_text_len, allow_newlines=True)
        _require(
            1 <= len(self.bundle_refs) <= LIMITS.max_refs_per_object,
            ContractErrorCode.LIMIT_EXCEEDED,
            "contribution.bundle_refs",
            "at least one bundle_ref required",
        )
        _decode_refs(self.bundle_refs, "contribution.bundle_refs")
        _require(
            1 <= len(self.attribution) <= LIMITS.max_attributions,
            ContractErrorCode.LIMIT_EXCEEDED,
            "contribution.attribution",
            "at least one attribution required",
        )
        _req_sha256(self.bundle_digest_sha256, "contribution.bundle_digest_sha256")
        _req_slug(self.license_spdx, "contribution.license_spdx")

    def to_dict(self) -> dict[str, Any]:
        return to_plain_dict(self)

    @classmethod
    def from_dict(cls, raw: object) -> ContributionPayload:
        d = check_exact_keys(
            raw,
            frozenset({"title", "summary", "bundle_refs", "attribution", "bundle_digest_sha256", "license_spdx"}),
            "contribution",
        )
        _require(
            isinstance(d["attribution"], list),
            ContractErrorCode.INVALID_FIELD,
            "contribution.attribution",
            "expected list",
        )
        return cls(
            _req_str(d["title"], "contribution.title", max_len=LIMITS.max_title_len),
            _req_str(d["summary"], "contribution.summary", max_len=LIMITS.max_text_len, allow_newlines=True),
            _decode_refs(d["bundle_refs"], "contribution.bundle_refs"),
            tuple(
                AttributionEntry.from_dict(a, f"contribution.attribution[{i}]") for i, a in enumerate(d["attribution"])
            ),
            _req_sha256(d["bundle_digest_sha256"], "contribution.bundle_digest_sha256"),
            _req_slug(d["license_spdx"], "contribution.license_spdx"),
        )
