"""Measurements, attribution and research inputs."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from ._research_states import MetricState, SourceKind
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
    "AttributionEntry",
    "ExperimentPayload",
    "IdeaPayload",
    "MetricMeasurement",
    "QuestionPayload",
    "SourcePayload",
)


@dataclass(frozen=True, slots=True)
class MetricMeasurement:
    """Explicit measured-vs-unavailable metric value (missing_measurement_is_never_zero)."""

    name: str
    unit: str
    state: MetricState
    value: float | None = None
    unavailable_reason: str | None = None

    def __post_init__(self) -> None:
        _req_slug(self.name, "metric.name")
        _req_slug(self.unit, "metric.unit")
        _require(
            isinstance(self.state, MetricState), ContractErrorCode.INVALID_FIELD, "metric.state", "expected MetricState"
        )
        if self.state is MetricState.MEASURED:
            _require(
                type(self.value) in (int, float) and math.isfinite(float(self.value)),
                ContractErrorCode.MISSING_MEASUREMENT_COERCION,
                "metric.value",
                "measured metric requires finite number",
            )
            object.__setattr__(self, "value", float(self.value))
            _require(
                self.unavailable_reason is None,
                ContractErrorCode.INVALID_FIELD,
                "metric.unavailable_reason",
                "must be None when measured",
            )
        else:
            _require(
                self.value is None,
                ContractErrorCode.MISSING_MEASUREMENT_COERCION,
                "metric.value",
                "unavailable metric must have value=None",
            )
            _req_slug(self.unavailable_reason, "metric.unavailable_reason")

    def to_dict(self) -> dict[str, Any]:
        return to_plain_dict(self)

    @classmethod
    def from_dict(cls, raw: object, where: str = "metric") -> MetricMeasurement:
        d = check_exact_keys(raw, frozenset({"name", "unit", "state", "value", "unavailable_reason"}), where)
        val = d["value"]
        if val is not None:
            _require(
                type(val) in (int, float) and math.isfinite(float(val)),
                ContractErrorCode.INVALID_FIELD,
                f"{where}.value",
                "expected finite number or None",
            )
        return cls(
            _req_slug(d["name"], f"{where}.name"),
            _req_slug(d["unit"], f"{where}.unit"),
            _req_enum(MetricState, d["state"], f"{where}.state"),
            None if val is None else float(val),
            None
            if d["unavailable_reason"] is None
            else _req_slug(d["unavailable_reason"], f"{where}.unavailable_reason"),
        )


@dataclass(frozen=True, slots=True)
class AttributionEntry:
    author_id: str
    author_kind: AuthorKind
    role: str

    def __post_init__(self) -> None:
        _req_slug(self.author_id, "attribution.author_id")
        _require(
            isinstance(self.author_kind, AuthorKind),
            ContractErrorCode.INVALID_FIELD,
            "attribution.author_kind",
            "expected AuthorKind",
        )
        _req_slug(self.role, "attribution.role")

    def to_dict(self) -> dict[str, Any]:
        return to_plain_dict(self)

    @classmethod
    def from_dict(cls, raw: object, where: str = "attribution") -> AttributionEntry:
        d = check_exact_keys(raw, frozenset({"author_id", "author_kind", "role"}), where)
        return cls(
            _req_slug(d["author_id"], f"{where}.author_id"),
            _req_enum(AuthorKind, d["author_kind"], f"{where}.author_kind"),
            _req_slug(d["role"], f"{where}.role"),
        )


@dataclass(frozen=True, slots=True)
class QuestionPayload:
    title: str
    statement: str
    domain_tags: tuple[str, ...] = ()
    parent_question_ref: ObjectRef | None = None
    acceptance_criteria: tuple[str, ...] = ()
    issue_key: str | None = None

    def __post_init__(self) -> None:
        _req_str(self.title, "question.title", max_len=LIMITS.max_title_len)
        _req_str(self.statement, "question.statement", max_len=LIMITS.max_text_len, allow_newlines=True)
        _decode_str_tuple(
            self.domain_tags, "question.domain_tags", max_items=LIMITS.max_tags_per_object, max_len=64, slug=True
        )
        _decode_str_tuple(self.acceptance_criteria, "question.acceptance_criteria", max_items=32, max_len=512)
        if self.parent_question_ref is not None:
            _require(
                self.parent_question_ref.kind is ResearchObjectKind.QUESTION,
                ContractErrorCode.INVALID_ID,
                "question.parent_question_ref",
                "must reference Question",
            )
        if self.issue_key is not None:
            _req_slug(self.issue_key, "question.issue_key")

    def to_dict(self) -> dict[str, Any]:
        return to_plain_dict(self)

    @classmethod
    def from_dict(cls, raw: object) -> QuestionPayload:
        d = check_exact_keys(
            raw,
            frozenset(
                {
                    "title",
                    "statement",
                    "domain_tags",
                    "parent_question_ref",
                    "acceptance_criteria",
                    "issue_key",
                }
            ),
            "question",
        )
        return cls(
            _req_str(d["title"], "question.title", max_len=LIMITS.max_title_len),
            _req_str(d["statement"], "question.statement", max_len=LIMITS.max_text_len, allow_newlines=True),
            _decode_str_tuple(
                d["domain_tags"], "question.domain_tags", max_items=LIMITS.max_tags_per_object, max_len=64, slug=True
            ),
            None
            if d["parent_question_ref"] is None
            else ObjectRef.from_dict(d["parent_question_ref"], "question.parent_question_ref"),
            _decode_str_tuple(d["acceptance_criteria"], "question.acceptance_criteria", max_items=32, max_len=512),
            None if d["issue_key"] is None else _req_slug(d["issue_key"], "question.issue_key"),
        )


@dataclass(frozen=True, slots=True)
class IdeaPayload:
    title: str
    hypothesis: str
    question_ref: ObjectRef
    expected_signal: str
    source_refs: tuple[ObjectRef, ...] = ()

    def __post_init__(self) -> None:
        _req_str(self.title, "idea.title", max_len=LIMITS.max_title_len)
        _req_str(self.hypothesis, "idea.hypothesis", max_len=LIMITS.max_text_len, allow_newlines=True)
        _require(
            self.question_ref.kind is ResearchObjectKind.QUESTION,
            ContractErrorCode.INVALID_ID,
            "idea.question_ref",
            "must reference Question",
        )
        _req_str(self.expected_signal, "idea.expected_signal", max_len=1_024)
        _decode_refs(self.source_refs, "idea.source_refs", expected_kind=ResearchObjectKind.SOURCE)

    def to_dict(self) -> dict[str, Any]:
        return to_plain_dict(self)

    @classmethod
    def from_dict(cls, raw: object) -> IdeaPayload:
        d = check_exact_keys(
            raw, frozenset({"title", "hypothesis", "question_ref", "expected_signal", "source_refs"}), "idea"
        )
        return cls(
            _req_str(d["title"], "idea.title", max_len=LIMITS.max_title_len),
            _req_str(d["hypothesis"], "idea.hypothesis", max_len=LIMITS.max_text_len, allow_newlines=True),
            ObjectRef.from_dict(d["question_ref"], "idea.question_ref"),
            _req_str(d["expected_signal"], "idea.expected_signal", max_len=1_024),
            _decode_refs(d["source_refs"], "idea.source_refs", expected_kind=ResearchObjectKind.SOURCE),
        )


@dataclass(frozen=True, slots=True)
class SourcePayload:
    title: str
    source_kind: SourceKind
    locator: str
    content_sha256: str
    citation_key: str

    def __post_init__(self) -> None:
        _req_str(self.title, "source.title", max_len=LIMITS.max_title_len)
        _require(
            isinstance(self.source_kind, SourceKind),
            ContractErrorCode.INVALID_FIELD,
            "source.source_kind",
            "expected SourceKind",
        )
        _req_str(self.locator, "source.locator", max_len=LIMITS.max_locator_len)
        _req_sha256(self.content_sha256, "source.content_sha256")
        _req_slug(self.citation_key, "source.citation_key")

    def to_dict(self) -> dict[str, Any]:
        return to_plain_dict(self)

    @classmethod
    def from_dict(cls, raw: object) -> SourcePayload:
        d = check_exact_keys(
            raw, frozenset({"title", "source_kind", "locator", "content_sha256", "citation_key"}), "source"
        )
        return cls(
            _req_str(d["title"], "source.title", max_len=LIMITS.max_title_len),
            _req_enum(SourceKind, d["source_kind"], "source.source_kind"),
            _req_str(d["locator"], "source.locator", max_len=LIMITS.max_locator_len),
            _req_sha256(d["content_sha256"], "source.content_sha256"),
            _req_slug(d["citation_key"], "source.citation_key"),
        )


@dataclass(frozen=True, slots=True)
class ExperimentPayload:
    title: str
    idea_ref: ObjectRef
    config_digest_sha256: str
    seed_count: int
    job_refs: tuple[ObjectRef, ...] = ()
    baseline_ref: ObjectRef | None = None

    def __post_init__(self) -> None:
        _req_str(self.title, "experiment.title", max_len=LIMITS.max_title_len)
        _require(
            self.idea_ref.kind is ResearchObjectKind.IDEA,
            ContractErrorCode.INVALID_ID,
            "experiment.idea_ref",
            "must reference Idea",
        )
        _req_sha256(self.config_digest_sha256, "experiment.config_digest_sha256")
        _req_int(self.seed_count, "experiment.seed_count", low=1, high=LIMITS.max_seed_count)
        _decode_refs(self.job_refs, "experiment.job_refs", expected_kind=ResearchObjectKind.JOB)
        if self.baseline_ref is not None:
            _require(
                self.baseline_ref.kind is ResearchObjectKind.EXPERIMENT,
                ContractErrorCode.INVALID_ID,
                "experiment.baseline_ref",
                "must reference Experiment",
            )

    def to_dict(self) -> dict[str, Any]:
        return to_plain_dict(self)

    @classmethod
    def from_dict(cls, raw: object) -> ExperimentPayload:
        d = check_exact_keys(
            raw,
            frozenset({"title", "idea_ref", "config_digest_sha256", "seed_count", "job_refs", "baseline_ref"}),
            "experiment",
        )
        return cls(
            _req_str(d["title"], "experiment.title", max_len=LIMITS.max_title_len),
            ObjectRef.from_dict(d["idea_ref"], "experiment.idea_ref"),
            _req_sha256(d["config_digest_sha256"], "experiment.config_digest_sha256"),
            _req_int(d["seed_count"], "experiment.seed_count", low=1, high=LIMITS.max_seed_count),
            _decode_refs(d["job_refs"], "experiment.job_refs", expected_kind=ResearchObjectKind.JOB),
            None if d["baseline_ref"] is None else ObjectRef.from_dict(d["baseline_ref"], "experiment.baseline_ref"),
        )
