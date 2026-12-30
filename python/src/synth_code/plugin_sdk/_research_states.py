"""Research lifecycle states and transitions."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType

from ._research_wire import ResearchObjectKind

__all__ = (
    "ALLOWED_TRANSITIONS",
    "ContributionState",
    "DecisionState",
    "DecisionVerdict",
    "EvidenceTier",
    "ExperimentState",
    "IdeaState",
    "JobCleanupStatus",
    "JobExecutionStatus",
    "MetricState",
    "NoteKind",
    "ProofState",
    "QuestionState",
    "ResearchNoteState",
    "ResultState",
    "SourceKind",
    "SourceState",
)


class QuestionState(StrEnum):
    OPEN = "open"
    INVESTIGATING = "investigating"
    ANSWERED = "answered"
    PARKED = "parked"
    SUPERSEDED = "superseded"


class IdeaState(StrEnum):
    DRAFT = "draft"
    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


class SourceState(StrEnum):
    REGISTERED = "registered"
    VERIFIED = "verified"
    STALE = "stale"
    REVOKED = "revoked"


class SourceKind(StrEnum):
    PAPER = "paper"
    DATASET = "dataset"
    REPO_COMMIT = "repo_commit"
    ARTIFACT_BUNDLE = "artifact_bundle"
    EXTERNAL_URL = "external_url"
    BENCHMARK = "benchmark"


class ExperimentState(StrEnum):
    DESIGNED = "designed"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    ABORTED = "aborted"
    SUPERSEDED = "superseded"


class ResultState(StrEnum):
    RECORDED = "recorded"
    VERIFIED = "verified"
    DISPUTED = "disputed"
    SUPERSEDED = "superseded"
    WITHDRAWN = "withdrawn"


class EvidenceTier(StrEnum):
    ONE_RUN = "one_run"
    PAIRED = "paired"
    REPLICATED = "replicated"


class MetricState(StrEnum):
    MEASURED = "measured"
    UNAVAILABLE = "unavailable"


class ProofState(StrEnum):
    STAGED = "staged"
    VERIFYING = "verifying"
    VERIFIED = "verified"
    REFUTED = "refuted"
    IN_DOUBT = "in_doubt"
    INVALIDATED = "invalidated"


class JobExecutionStatus(StrEnum):
    PREPARED = "prepared"
    SUBMITTED = "submitted"
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    IN_DOUBT = "in_doubt"


class JobCleanupStatus(StrEnum):
    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    CLEANED = "cleaned"
    CLEANUP_FAILED = "cleanup_failed"
    IN_DOUBT = "in_doubt"


class DecisionState(StrEnum):
    PROPOSED = "proposed"
    RATIFIED = "ratified"
    SUPERSEDED = "superseded"
    REVOKED = "revoked"


class DecisionVerdict(StrEnum):
    KEEP = "keep"
    DISCARD = "discard"
    PROMOTE = "promote"
    DEFER = "defer"
    BLOCK = "block"
    PUBLISH = "publish"


class ResearchNoteState(StrEnum):
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    WITHDRAWN = "withdrawn"


class NoteKind(StrEnum):
    OBSERVATION = "observation"
    DEAD_END = "dead_end"
    STANDARD_NOTE = "standard_note"
    WALKTHROUGH = "walkthrough"
    LOGLINE_ANNOTATION = "logline_annotation"


class ContributionState(StrEnum):
    DRAFT = "draft"
    STAGED_FOR_REVIEW = "staged_for_review"
    PUBLISHED = "published"
    RETRACTED = "retracted"


_STATE_ENUM_BY_KIND: Mapping[ResearchObjectKind, type[StrEnum]] = MappingProxyType(
    {
        ResearchObjectKind.QUESTION: QuestionState,
        ResearchObjectKind.IDEA: IdeaState,
        ResearchObjectKind.SOURCE: SourceState,
        ResearchObjectKind.EXPERIMENT: ExperimentState,
        ResearchObjectKind.RESULT: ResultState,
        ResearchObjectKind.PROOF: ProofState,
        ResearchObjectKind.JOB: JobExecutionStatus,
        ResearchObjectKind.DECISION: DecisionState,
        ResearchObjectKind.RESEARCH_NOTE: ResearchNoteState,
        ResearchObjectKind.CONTRIBUTION: ContributionState,
    }
)

ALLOWED_TRANSITIONS: Mapping[ResearchObjectKind, Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        ResearchObjectKind.QUESTION: MappingProxyType(
            {
                "open": frozenset({"open", "investigating", "parked", "superseded"}),
                "investigating": frozenset({"investigating", "answered", "parked", "superseded"}),
                "answered": frozenset({"answered", "investigating", "superseded"}),
                "parked": frozenset({"parked", "investigating", "superseded"}),
                "superseded": frozenset(),
            }
        ),
        ResearchObjectKind.IDEA: MappingProxyType(
            {
                "draft": frozenset({"draft", "proposed", "rejected"}),
                "proposed": frozenset({"proposed", "accepted", "rejected", "superseded"}),
                "accepted": frozenset({"accepted", "superseded", "rejected"}),
                "rejected": frozenset({"rejected", "superseded"}),
                "superseded": frozenset(),
            }
        ),
        ResearchObjectKind.SOURCE: MappingProxyType(
            {
                "registered": frozenset({"registered", "verified", "stale", "revoked"}),
                "verified": frozenset({"verified", "stale", "revoked"}),
                "stale": frozenset({"stale", "verified", "revoked"}),
                "revoked": frozenset(),
            }
        ),
        ResearchObjectKind.EXPERIMENT: MappingProxyType(
            {
                "designed": frozenset({"designed", "running", "aborted", "superseded"}),
                "running": frozenset({"running", "completed", "failed", "aborted"}),
                "completed": frozenset({"completed", "superseded"}),
                "failed": frozenset({"failed", "superseded"}),
                "aborted": frozenset({"aborted", "superseded"}),
                "superseded": frozenset(),
            }
        ),
        ResearchObjectKind.RESULT: MappingProxyType(
            {
                "recorded": frozenset({"recorded", "verified", "disputed", "superseded", "withdrawn"}),
                "verified": frozenset({"verified", "disputed", "superseded", "withdrawn"}),
                "disputed": frozenset({"disputed", "verified", "superseded", "withdrawn"}),
                "superseded": frozenset(),
                "withdrawn": frozenset(),
            }
        ),
        ResearchObjectKind.PROOF: MappingProxyType(
            {
                "staged": frozenset({"staged", "verifying", "invalidated"}),
                "verifying": frozenset({"verifying", "verified", "refuted", "in_doubt", "invalidated"}),
                "in_doubt": frozenset({"in_doubt", "verifying", "verified", "refuted", "invalidated"}),
                "verified": frozenset({"verified", "invalidated"}),
                "refuted": frozenset({"refuted", "invalidated"}),
                "invalidated": frozenset(),
            }
        ),
        ResearchObjectKind.JOB: MappingProxyType(
            {
                "prepared": frozenset({"prepared", "submitted", "cancelled", "in_doubt"}),
                "submitted": frozenset(
                    {"submitted", "queued", "running", "succeeded", "failed", "cancelled", "in_doubt"}
                ),
                "queued": frozenset({"queued", "running", "succeeded", "failed", "cancelled", "in_doubt"}),
                "running": frozenset({"running", "succeeded", "failed", "cancelled", "in_doubt"}),
                "in_doubt": frozenset({"in_doubt", "queued", "running", "succeeded", "failed", "cancelled"}),
                "succeeded": frozenset({"succeeded"}),
                "failed": frozenset({"failed"}),
                "cancelled": frozenset({"cancelled"}),
            }
        ),
        ResearchObjectKind.DECISION: MappingProxyType(
            {
                "proposed": frozenset({"proposed", "ratified", "revoked"}),
                "ratified": frozenset({"ratified", "superseded", "revoked"}),
                "superseded": frozenset(),
                "revoked": frozenset(),
            }
        ),
        ResearchObjectKind.RESEARCH_NOTE: MappingProxyType(
            {
                "active": frozenset({"active", "superseded", "withdrawn"}),
                "superseded": frozenset(),
                "withdrawn": frozenset(),
            }
        ),
        ResearchObjectKind.CONTRIBUTION: MappingProxyType(
            {
                "draft": frozenset({"draft", "staged_for_review", "retracted"}),
                "staged_for_review": frozenset({"staged_for_review", "published", "draft", "retracted"}),
                "published": frozenset({"published", "retracted"}),
                "retracted": frozenset(),
            }
        ),
    }
)
