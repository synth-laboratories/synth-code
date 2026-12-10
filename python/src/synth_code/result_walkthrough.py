"""Structured finished-result walk-through compiler (`SYN-6647`, `synth.result-walkthrough.v1`).

Compiles an evidence-cited walk-through from typed run/comparison inputs, keeps
missing metrics and costs strictly as ``None`` (rendered ``unavailable``, never ``0``),
files entries idempotently into ``ResearchRecordStore``, and exports anonymized
``<= 10``-pair blind comparison studies compatible with ``rater``.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .memory.redact import SecretKind
from .research_record import (
    AppendReceipt,
    BuildProvenance,
    EntryKind,
    EvidenceStatus,
    RecordCitation,
    RecordErrorCode,
    RecordLifecycleStatus,
    ResearchEntry,
    ResearchRecordError,
    ResearchRecordStore,
    _DictMixin,
    atomic_write_dir_fd,
    canonical_json_bytes,
    check_keys,
    loads_strict_json,
    open_private_dir_nofollow,
    opt_sha256,
    opt_str,
    redact_text,
    req_artifact_ref,
    req_sha256,
    req_slug,
    req_str,
    to_plain_dict,
    walkthrough_doc_ref,
)

__all__ = [
    "BLIND_KEY_SCHEMA", "BLIND_STUDY_SCHEMA", "MAX_BLIND_PAIRS", "WALKTHROUGH_SCHEMA",
    "ArtifactViewRef", "BlindPairPacket", "CitedStatement", "CompiledWalkthrough",
    "MetricAvailability", "MetricComparison", "MetricDelta", "MetricValue", "SocraticCheck",
    "SocraticPredictionPrompt", "StoredWalkthrough", "WalkthroughInput", "build_blind_pair_packet",
    "build_socratic_prediction_prompt", "compile_walkthrough",
    "export_blind_pair_study", "file_walkthrough", "read_walkthrough",
    "render_daily_summary_markdown", "render_plain_summary_baseline", "render_walkthrough_markdown",
]

_b = MappingProxyType({
    "max_metrics": 32, "max_artifacts": 64, "max_items": 32, "max_refs_per_item": 16,
    "max_tags": 28, "max_entities": 32, "max_blind_pairs": 10, "title_max": 256,
    "text_max": 2_048, "label_max": 256, "unit_max": 48, "rev_max": 128, "seed_max": 256,
    "idem_max": 160, "idem_digest_chars": 32, "short_digest_chars": 12,
    "delta_decimals": 10, "micros_per_usd": 1_000_000, "dir_mode": 0o700,
})
_NOT_PROVIDED = "not_provided"

WALKTHROUGH_SCHEMA = "synth.result-walkthrough.v1"
BLIND_STUDY_SCHEMA = "synth.report-blind-study.v1"
BLIND_KEY_SCHEMA = "synth.report-blind-key.v1"
MAX_BLIND_PAIRS: int = _b["max_blind_pairs"]

_PREDICTIONS = frozenset({"up", "flat", "down"})
_STUDY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_FORBIDDEN_BLIND_TERMS = ("walkthrough", "walk-through", "plain_summary", "plain summary", "baseline", "treatment")
_ARTIFACT_KEYS = frozenset({"ref_id", "label", "artifact_ref", "artifact_sha256", "run_id", "trial_id", "revision", "excerpt_hash", "view_id"})
_ARTIFACT_OPT = _ARTIFACT_KEYS - frozenset({"ref_id", "label", "artifact_ref"})
_METRIC_VALUE_KEYS = frozenset({"status", "value", "reason", "citation_ref_id", "metric_name", "basis"})
_METRIC_VALUE_OPT = _METRIC_VALUE_KEYS - frozenset({"status"})
_METRIC_DELTA_KEYS = frozenset({"status", "value", "reason"})
_METRIC_DELTA_OPT = _METRIC_DELTA_KEYS - frozenset({"status"})
_METRIC_KEYS = frozenset({"name", "unit", "basis", "observed", "floor", "control", "starter_floor", "matched_control", "higher_is_better", "unavailable_reason", "citation_ref_id"})
_METRIC_OPT = _METRIC_KEYS - frozenset({"name"})
_COMPILED_METRIC_KEYS = frozenset({"name", "unit", "basis", "higher_is_better", "observed", "floor", "control", "delta_vs_floor", "delta_vs_control"})
_COMPILED_KEYS = frozenset({
    "schema", "walkthrough_digest_sha256", "run_id", "title", "evidence_status", "build", "cost_usd_micros",
    "run_summary", "metrics", "key_artifacts", "anomalies_or_failures", "anomalies_none_ref_ids", "ruled_out",
    "open_questions", "open_questions_none_ref_ids", "recommended_next_action", "socratic_check",
    "source_brief_id", "source_brief_proof_sha256", "tags", "entities", "redacted_kinds",
})
_STMT_KEYS = frozenset({"text", "citation_ref_ids"})
_SOCRATIC_KEYS = frozenset({"question", "core_prediction", "researcher_prediction", "counterevidence_ref_ids"})
_SOCRATIC_OPT = _SOCRATIC_KEYS - frozenset({"question"})
_INPUT_KEYS = frozenset({
    "run_id", "title", "run_summary", "metrics", "key_artifacts", "anomalies_or_failures",
    "anomalies_none_ref_ids", "ruled_out", "open_questions", "open_questions_none_ref_ids",
    "recommended_next_action", "evidence_status", "build", "cost_usd_micros", "socratic_check",
    "source_brief_id", "source_brief_proof_sha256", "tags", "entities",
})
_INPUT_OPT = _INPUT_KEYS - frozenset({
    "run_id", "title", "run_summary", "metrics", "key_artifacts",
    "anomalies_or_failures", "open_questions", "recommended_next_action",
})
_DEFAULT_BLIND_TITLE = "Finished run report comparison"
_DEFAULT_BLIND_QUESTION = "Which report more clearly supports deciding the next step from the reference facts?"


def _opt_finite(value: Any, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, f"invalid_finite:{name}")
    out = float(value)
    return 0.0 if out == 0.0 else out
def _opt_nonneg_int(value: Any, name: str) -> int | None:
    if value is not None and (type(value) is not int or value < 0):
        raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, f"invalid_nonneg_int:{name}")
    return value
def _req_seq(raw: Any, name: str) -> Sequence[Any]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, f"expected_list:{name}")
    return raw
def _req_ref_list(raw: Any, name: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    seq = _req_seq(raw, name)
    if not allow_empty and not seq:
        raise ResearchRecordError(RecordErrorCode.UNCITED_ENTRY, f"empty_citations:{name}")
    if len(seq) > _b["max_refs_per_item"]:
        raise ResearchRecordError(RecordErrorCode.LIMIT_EXCEEDED, f"too_many_refs:{name}")
    return tuple(dict.fromkeys(req_slug(item, name) for item in seq))
def _fmt_num(value: float | None, unit: str = "") -> str:
    return "unavailable" if value is None else (f"{value:.4g} {unit}" if unit else f"{value:.4g}")
def _fmt_slot(slot: MetricValue, unit: str = "") -> str:
    if slot.status is MetricAvailability.MEASURED:
        return _fmt_num(slot.value, unit)
    return "unavailable" if slot.reason == _NOT_PROVIDED else f"unavailable ({slot.reason})"
def _fmt_delta(delta: MetricDelta, unit: str = "") -> str:
    if delta.status is MetricAvailability.MEASURED:
        return _fmt_num(delta.value, unit)
    return "unavailable" if delta.reason and delta.reason.endswith(f":{_NOT_PROVIDED}") else f"unavailable ({delta.reason})"
def _fmt_cost(cost_usd_micros: int | None) -> str:
    return "unavailable" if cost_usd_micros is None else f"${cost_usd_micros / _b['micros_per_usd']:.4f} ({cost_usd_micros} usd_micros)"


class MetricAvailability(StrEnum):
    MEASURED = "measured"
    UNAVAILABLE = "unavailable"


def _req_availability(raw: Any, name: str) -> MetricAvailability:
    if not isinstance(raw, str):
        raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, f"invalid_availability:{name}")
    try:
        return MetricAvailability(raw)
    except ValueError as exc:
        raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, f"invalid_availability:{name}:{raw!r}") from exc


@dataclass(frozen=True, slots=True)
class MetricValue(_DictMixin):
    """Strict tagged metric operand forbidding a numeric value alongside an absence reason."""

    status: MetricAvailability
    value: float | None = None
    reason: str | None = None
    citation_ref_id: str | None = None
    metric_name: str | None = None
    basis: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, MetricAvailability):
            raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "invalid_availability:metric.status")
        val = _opt_finite(self.value, "metric.value")
        reason = opt_str(self.reason, "metric.reason", max_len=_b["label_max"])
        if self.citation_ref_id is not None:
            req_slug(self.citation_ref_id, "metric.citation_ref_id")
        if self.metric_name is not None:
            req_slug(self.metric_name, "metric.metric_name")
        if self.basis is not None:
            req_slug(self.basis, "metric.basis")
        if self.status is MetricAvailability.MEASURED:
            if val is None:
                raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "measured_metric_requires_value")
            if reason is not None:
                raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "measured_metric_forbids_reason")
            if self.citation_ref_id is None:
                raise ResearchRecordError(RecordErrorCode.UNCITED_ENTRY, "measured_metric_requires_citation_ref")
        else:
            if val is not None:
                raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "unavailable_metric_forbids_value")
            if reason is None:
                raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "unavailable_metric_requires_reason")
        object.__setattr__(self, "value", val)

    @classmethod
    def measured(cls, value: float, *, citation_ref_id: str, metric_name: str | None = None, basis: str | None = None) -> MetricValue:
        return cls(MetricAvailability.MEASURED, value=value, citation_ref_id=citation_ref_id, metric_name=metric_name, basis=basis)

    @classmethod
    def unavailable(cls, reason: str = _NOT_PROVIDED, *, citation_ref_id: str | None = None, metric_name: str | None = None, basis: str | None = None) -> MetricValue:
        return cls(MetricAvailability.UNAVAILABLE, reason=reason, citation_ref_id=citation_ref_id, metric_name=metric_name, basis=basis)

    @classmethod
    def from_payload(cls, raw: Any, name: str = "metric_value") -> MetricValue:
        m = check_keys(raw, _METRIC_VALUE_KEYS, name, optional=_METRIC_VALUE_OPT)
        return cls(
            _req_availability(m["status"], f"{name}.status"),
            m.get("value"), m.get("reason"), m.get("citation_ref_id"), m.get("metric_name"), m.get("basis"),
        )


@dataclass(frozen=True, slots=True)
class MetricDelta(_DictMixin):
    """Derived comparison delta emitted strictly for measured operands with matching metric and basis."""

    status: MetricAvailability
    value: float | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, MetricAvailability):
            raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "invalid_availability:delta.status")
        val = _opt_finite(self.value, "delta.value")
        reason = opt_str(self.reason, "delta.reason", max_len=_b["label_max"])
        if self.status is MetricAvailability.MEASURED:
            if val is None or reason is not None:
                raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "invalid_measured_delta")
        elif val is not None or reason is None:
            raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "invalid_unavailable_delta")
        object.__setattr__(self, "value", val)

    @classmethod
    def from_payload(cls, raw: Any, name: str = "metric_delta") -> MetricDelta:
        m = check_keys(raw, _METRIC_DELTA_KEYS, name, optional=_METRIC_DELTA_OPT)
        return cls(_req_availability(m["status"], f"{name}.status"), m.get("value"), m.get("reason"))


def _compute_delta(row_name: str, observed: MetricValue, baseline: MetricValue, *, label: str) -> MetricDelta:
    if observed.status is not MetricAvailability.MEASURED:
        return MetricDelta(MetricAvailability.UNAVAILABLE, reason=f"observed_unavailable:{observed.reason}")
    if baseline.status is not MetricAvailability.MEASURED:
        return MetricDelta(MetricAvailability.UNAVAILABLE, reason=f"{label}_unavailable:{baseline.reason}")
    obs_metric, base_metric = observed.metric_name or row_name, baseline.metric_name or row_name
    if obs_metric != base_metric:
        return MetricDelta(MetricAvailability.UNAVAILABLE, reason=f"metric_name_mismatch:{obs_metric}!={base_metric}")
    if observed.basis != baseline.basis:
        return MetricDelta(MetricAvailability.UNAVAILABLE, reason=f"comparison_basis_mismatch:{observed.basis or 'unspecified'}!={baseline.basis or 'unspecified'}")
    assert observed.value is not None and baseline.value is not None
    return MetricDelta(MetricAvailability.MEASURED, value=round(observed.value - baseline.value, _b["delta_decimals"]))


def _default_unavailable() -> MetricValue:
    return MetricValue.unavailable(_NOT_PROVIDED)


@dataclass(frozen=True, slots=True)
class ArtifactViewRef(_DictMixin):
    ref_id: str; label: str; artifact_ref: str
    artifact_sha256: str | None = None; run_id: str | None = None; trial_id: str | None = None
    revision: str | None = None; excerpt_hash: str | None = None; view_id: str | None = None

    def __post_init__(self) -> None:
        req_slug(self.ref_id, "artifact.ref_id")
        req_str(self.label, "artifact.label", max_len=_b["label_max"])
        object.__setattr__(self, "artifact_ref", req_artifact_ref(self.artifact_ref, "artifact.artifact_ref"))
        opt_sha256(self.artifact_sha256, "artifact.artifact_sha256")
        for nm, val in (("artifact.run_id", self.run_id), ("artifact.trial_id", self.trial_id), ("artifact.view_id", self.view_id)):
            if val is not None:
                req_slug(val, nm)
        opt_str(self.revision, "artifact.revision", max_len=_b["rev_max"])
        opt_sha256(self.excerpt_hash, "artifact.excerpt_hash")

    @classmethod
    def from_payload(cls, raw: Any) -> ArtifactViewRef:
        m = check_keys(raw, _ARTIFACT_KEYS, "key_artifact", optional=_ARTIFACT_OPT)
        return cls(**{k: m.get(k) for k in _ARTIFACT_KEYS})


@dataclass(frozen=True, slots=True)
class MetricComparison:
    name: str
    observed: MetricValue = field(default_factory=_default_unavailable)
    floor: MetricValue = field(default_factory=_default_unavailable)
    control: MetricValue = field(default_factory=_default_unavailable)
    unit: str = ""
    basis: str | None = None
    higher_is_better: bool = True

    def __post_init__(self) -> None:
        req_slug(self.name, "metric.name")
        for attr in ("observed", "floor", "control"):
            if not isinstance(getattr(self, attr), MetricValue):
                raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, f"metric.{attr}:expected_metric_value")
        req_str(self.unit, "metric.unit", max_len=_b["unit_max"], allow_empty=True)
        if self.basis is not None:
            req_slug(self.basis, "metric.basis")
        if type(self.higher_is_better) is not bool:
            raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "metric.higher_is_better")

    @property
    def delta_vs_floor(self) -> MetricDelta:
        return _compute_delta(self.name, self.observed, self.floor, label="floor")

    @property
    def delta_vs_control(self) -> MetricDelta:
        return _compute_delta(self.name, self.observed, self.control, label="control")

    def to_dict(self) -> dict[str, Any]:
        return {**to_plain_dict(self), "delta_vs_floor": self.delta_vs_floor.to_dict(), "delta_vs_control": self.delta_vs_control.to_dict()}

    @classmethod
    def from_payload(cls, raw: Any) -> MetricComparison:
        m = check_keys(raw, _METRIC_KEYS, "metric", optional=_METRIC_OPT)
        name = req_slug(m["name"], "metric.name")
        unit = req_str(m.get("unit", ""), "metric.unit", max_len=_b["unit_max"], allow_empty=True)
        basis = None if m.get("basis") is None else req_slug(m["basis"], "metric.basis")
        if "floor" in m and "starter_floor" in m:
            raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "duplicate_metric_slot:floor")
        if "control" in m and "matched_control" in m:
            raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "duplicate_metric_slot:control")
        row_ref = None if m.get("citation_ref_id") is None else req_slug(m["citation_ref_id"], "metric.citation_ref_id")
        unavail = opt_str(m.get("unavailable_reason"), "metric.unavailable_reason", max_len=_b["label_max"])
        raw_obs = m.get("observed")
        if isinstance(raw_obs, Mapping):
            if unavail is not None:
                raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "metric_unavailable_reason_must_be_on_slot")
            observed = MetricValue.from_payload(raw_obs, "metric.observed")
        elif raw_obs is None:
            observed = MetricValue.unavailable(unavail or _NOT_PROVIDED, citation_ref_id=row_ref, metric_name=name)
        else:
            if unavail is not None:
                raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "metric_value_and_unavailable_reason_conflict")
            if row_ref is None:
                raise ResearchRecordError(RecordErrorCode.UNCITED_ENTRY, "metric.observed:requires_citation_ref_id")
            val = _opt_finite(raw_obs, "metric.observed")
            assert val is not None
            observed = MetricValue.measured(val, citation_ref_id=row_ref, metric_name=name, basis=basis)

        def _parse_baseline(primary: str, legacy: str) -> MetricValue:
            slot_raw = m[primary] if primary in m else m.get(legacy)
            if slot_raw is None:
                return MetricValue.unavailable(_NOT_PROVIDED, metric_name=name)
            if isinstance(slot_raw, Mapping):
                return MetricValue.from_payload(slot_raw, f"metric.{primary}")
            raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, f"metric.{primary}:must_be_tagged_object_with_citation_ref")

        return cls(name, observed, _parse_baseline("floor", "starter_floor"), _parse_baseline("control", "matched_control"), unit, basis, m.get("higher_is_better", True))

    @classmethod
    def from_compiled(cls, raw: Any) -> MetricComparison:
        m = check_keys(raw, _COMPILED_METRIC_KEYS, "compiled_metric")
        item = cls(
            m["name"], MetricValue.from_payload(m["observed"], "metric.observed"),
            MetricValue.from_payload(m["floor"], "metric.floor"), MetricValue.from_payload(m["control"], "metric.control"),
            m["unit"], m["basis"], m["higher_is_better"],
        )
        if MetricDelta.from_payload(m["delta_vs_floor"], "metric.delta_vs_floor") != item.delta_vs_floor:
            raise ResearchRecordError(RecordErrorCode.CORRUPT_LOG, f"walkthrough_delta_mismatch:{item.name}:floor")
        if MetricDelta.from_payload(m["delta_vs_control"], "metric.delta_vs_control") != item.delta_vs_control:
            raise ResearchRecordError(RecordErrorCode.CORRUPT_LOG, f"walkthrough_delta_mismatch:{item.name}:control")
        return item


@dataclass(frozen=True, slots=True)
class CitedStatement(_DictMixin):
    text: str; citation_ref_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        req_str(self.text, "statement.text", max_len=_b["text_max"])
        object.__setattr__(self, "citation_ref_ids", _req_ref_list(self.citation_ref_ids, "statement.citation_ref_ids"))

    @classmethod
    def from_payload(cls, raw: Any) -> CitedStatement:
        m = check_keys(raw, _STMT_KEYS, "cited_statement")
        return cls(m["text"], tuple(_req_seq(m["citation_ref_ids"], "statement.citation_ref_ids")))


@dataclass(frozen=True, slots=True)
class SocraticCheck(_DictMixin):
    question: str; core_prediction: str | None = None; researcher_prediction: str | None = None
    counterevidence_ref_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        q = req_str(self.question, "socratic.question", max_len=_b["text_max"]).strip()
        if q.count("?") > 1:
            raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "socratic_multiple_questions")
        for nm, pred in (("core_prediction", self.core_prediction), ("researcher_prediction", self.researcher_prediction)):
            if pred is not None and pred not in _PREDICTIONS:
                raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, f"invalid_{nm}:{pred!r}")
        object.__setattr__(self, "question", q)
        object.__setattr__(self, "counterevidence_ref_ids", _req_ref_list(self.counterevidence_ref_ids, "socratic.counterevidence_ref_ids", allow_empty=True))

    @classmethod
    def from_payload(cls, raw: Any) -> SocraticCheck:
        m = check_keys(raw, _SOCRATIC_KEYS, "socratic_check", optional=_SOCRATIC_OPT)
        return cls(m["question"], m.get("core_prediction"), m.get("researcher_prediction"), tuple(_req_seq(m.get("counterevidence_ref_ids", ()), "counterevidence_ref_ids")))


@dataclass(frozen=True, slots=True)
class WalkthroughInput:
    run_id: str; title: str; run_summary: CitedStatement
    metrics: tuple[MetricComparison, ...]; key_artifacts: tuple[ArtifactViewRef, ...]
    anomalies_or_failures: tuple[CitedStatement, ...]; open_questions: tuple[CitedStatement, ...]
    recommended_next_action: CitedStatement; anomalies_none_ref_ids: tuple[str, ...] = ()
    ruled_out: tuple[CitedStatement, ...] = (); open_questions_none_ref_ids: tuple[str, ...] = ()
    evidence_status: EvidenceStatus = EvidenceStatus.ONE_RUN
    build: BuildProvenance = field(default_factory=BuildProvenance)
    cost_usd_micros: int | None = None; socratic_check: SocraticCheck | None = None
    source_brief_id: str | None = None; source_brief_proof_sha256: str | None = None
    tags: tuple[str, ...] = (); entities: tuple[str, ...] = ()

    @classmethod
    def from_payload(cls, raw: Any) -> WalkthroughInput:
        m = check_keys(raw, _INPUT_KEYS, "walkthrough", optional=_INPUT_OPT)
        try:
            status = EvidenceStatus(m.get("evidence_status", EvidenceStatus.ONE_RUN.value))
        except ValueError as exc:
            raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "invalid_evidence_status") from exc
        def _stmts(k: str, default: Sequence[Any] | None = None) -> tuple[CitedStatement, ...]:
            return tuple(CitedStatement.from_payload(x) for x in _req_seq(m[k] if default is None else m.get(k, default), k))
        raw_build, raw_soc, raw_bid = m.get("build"), m.get("socratic_check"), m.get("source_brief_id")
        return cls(
            run_id=m["run_id"], title=m["title"], run_summary=CitedStatement.from_payload(m["run_summary"]),
            metrics=tuple(MetricComparison.from_payload(x) for x in _req_seq(m["metrics"], "metrics")),
            key_artifacts=tuple(ArtifactViewRef.from_payload(x) for x in _req_seq(m["key_artifacts"], "key_artifacts")),
            anomalies_or_failures=_stmts("anomalies_or_failures"), open_questions=_stmts("open_questions"),
            recommended_next_action=CitedStatement.from_payload(m["recommended_next_action"]),
            anomalies_none_ref_ids=_req_ref_list(m.get("anomalies_none_ref_ids", ()), "anomalies_none_ref_ids", allow_empty=True),
            ruled_out=_stmts("ruled_out", ()),
            open_questions_none_ref_ids=_req_ref_list(m.get("open_questions_none_ref_ids", ()), "open_questions_none_ref_ids", allow_empty=True),
            evidence_status=status, build=BuildProvenance() if raw_build is None else BuildProvenance.from_payload(raw_build),
            cost_usd_micros=_opt_nonneg_int(m.get("cost_usd_micros"), "cost_usd_micros"),
            socratic_check=None if raw_soc is None else SocraticCheck.from_payload(raw_soc),
            source_brief_id=None if raw_bid is None else req_slug(raw_bid, "source_brief_id"),
            source_brief_proof_sha256=opt_sha256(m.get("source_brief_proof_sha256"), "source_brief_proof_sha256"),
            tags=tuple(req_str(t, "tags", max_len=_b["rev_max"]) for t in _req_seq(m.get("tags", ()), "tags")),
            entities=tuple(req_str(e, "entities", max_len=_b["rev_max"]) for e in _req_seq(m.get("entities", ()), "entities")),
        )


@dataclass(frozen=True, slots=True)
class CompiledWalkthrough:
    schema: str; walkthrough_digest_sha256: str; run_id: str; title: str
    evidence_status: EvidenceStatus; build: BuildProvenance; cost_usd_micros: int | None
    run_summary: CitedStatement; metrics: tuple[MetricComparison, ...]
    key_artifacts: tuple[ArtifactViewRef, ...]; anomalies_or_failures: tuple[CitedStatement, ...]
    anomalies_none_ref_ids: tuple[str, ...]; ruled_out: tuple[CitedStatement, ...]
    open_questions: tuple[CitedStatement, ...]; open_questions_none_ref_ids: tuple[str, ...]
    recommended_next_action: CitedStatement; socratic_check: SocraticCheck | None
    source_brief_id: str | None; source_brief_proof_sha256: str | None
    tags: tuple[str, ...]; entities: tuple[str, ...]; redacted_kinds: tuple[SecretKind, ...]

    def to_dict(self) -> dict[str, Any]:
        return {**to_plain_dict(self), "metrics": [m.to_dict() for m in self.metrics]}

    @classmethod
    def from_dict(cls, raw: Any) -> CompiledWalkthrough:
        try:
            m = check_keys(raw, _COMPILED_KEYS, "compiled_walkthrough")
            if m["schema"] != WALKTHROUGH_SCHEMA:
                raise ResearchRecordError(RecordErrorCode.CORRUPT_LOG, f"invalid_walkthrough_schema:{m['schema']!r}")
            digest = req_sha256(m["walkthrough_digest_sha256"], "walkthrough_digest_sha256")
            def _stmts(k: str) -> tuple[CitedStatement, ...]:
                return tuple(CitedStatement.from_payload(x) for x in _req_seq(m[k], k))
            raw_soc, raw_bid = m["socratic_check"], m["source_brief_id"]
            doc = cls(
                WALKTHROUGH_SCHEMA, digest, req_slug(m["run_id"], "run_id"),
                req_str(m["title"], "title", max_len=_b["title_max"]), EvidenceStatus(m["evidence_status"]),
                BuildProvenance.from_payload(m["build"]), _opt_nonneg_int(m["cost_usd_micros"], "cost_usd_micros"),
                CitedStatement.from_payload(m["run_summary"]),
                tuple(MetricComparison.from_compiled(x) for x in _req_seq(m["metrics"], "metrics")),
                tuple(ArtifactViewRef.from_payload(x) for x in _req_seq(m["key_artifacts"], "key_artifacts")),
                _stmts("anomalies_or_failures"), _req_ref_list(m["anomalies_none_ref_ids"], "anomalies_none_ref_ids", allow_empty=True),
                _stmts("ruled_out"), _stmts("open_questions"),
                _req_ref_list(m["open_questions_none_ref_ids"], "open_questions_none_ref_ids", allow_empty=True),
                CitedStatement.from_payload(m["recommended_next_action"]),
                None if raw_soc is None else SocraticCheck.from_payload(raw_soc),
                None if raw_bid is None else req_slug(raw_bid, "source_brief_id"),
                opt_sha256(m["source_brief_proof_sha256"], "source_brief_proof_sha256"),
                tuple(req_str(t, "tags", max_len=_b["rev_max"]) for t in _req_seq(m["tags"], "tags")),
                tuple(req_str(e, "entities", max_len=_b["rev_max"]) for e in _req_seq(m["entities"], "entities")),
                tuple(SecretKind(k) for k in _req_seq(m["redacted_kinds"], "redacted_kinds")),
            )
        except ResearchRecordError as exc:
            raise ResearchRecordError(RecordErrorCode.CORRUPT_LOG, exc.detail) from exc
        except (ValueError, TypeError, KeyError) as exc:
            raise ResearchRecordError(RecordErrorCode.CORRUPT_LOG, str(exc)) from exc
        unsigned = {k: v for k, v in doc.to_dict().items() if k != "walkthrough_digest_sha256"}
        computed = hashlib.sha256(canonical_json_bytes(unsigned)).hexdigest()
        if not hmac.compare_digest(computed, doc.walkthrough_digest_sha256):
            raise ResearchRecordError(RecordErrorCode.CORRUPT_LOG, f"walkthrough_digest_mismatch:{doc.walkthrough_digest_sha256}")
        return doc


@dataclass(frozen=True, slots=True)
class StoredWalkthrough:
    walkthrough: CompiledWalkthrough
    document_ref: str
    document_bytes_sha256: str
    entry: ResearchEntry
    status: RecordLifecycleStatus
    superseded_by: tuple[str, ...]
    withdrawn_by: str | None
    withdrawal_reason: str | None
    record_revision: int
    log_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "walkthrough": self.walkthrough.to_dict(),
            "document_ref": self.document_ref,
            "document_bytes_sha256": self.document_bytes_sha256,
            "entry": self.entry.to_dict(),
            "status": self.status.value,
            "superseded_by": list(self.superseded_by),
            "withdrawn_by": self.withdrawn_by,
            "withdrawal_reason": self.withdrawal_reason,
            "record_revision": self.record_revision,
            "log_sha256": self.log_sha256,
        }


def _check_refs(refs: Sequence[str], known: frozenset[str], section: str) -> None:
    if unknown := [r for r in refs if r not in known]:
        raise ResearchRecordError(RecordErrorCode.INVALID_CITATION, f"{section}:{','.join(unknown)}")
def _clean_stmt(stmt: CitedStatement, known: frozenset[str], section: str, bucket: list[SecretKind]) -> CitedStatement:
    _check_refs(stmt.citation_ref_ids, known, section)
    return CitedStatement(redact_text(stmt.text, bucket), stmt.citation_ref_ids)


def compile_walkthrough(data: WalkthroughInput) -> CompiledWalkthrough:
    """Validate section citations, redact secrets, and compile an immutable walk-through."""
    run_id = req_slug(data.run_id, "run_id")
    if not data.key_artifacts or not data.metrics:
        raise ResearchRecordError(RecordErrorCode.UNCITED_ENTRY, "key_artifacts_and_metrics_required")
    caps = (("key_artifacts", data.key_artifacts, "max_artifacts"), ("metrics", data.metrics, "max_metrics"),
            ("anomalies_or_failures", data.anomalies_or_failures, "max_items"), ("ruled_out", data.ruled_out, "max_items"),
            ("open_questions", data.open_questions, "max_items"), ("tags", data.tags, "max_tags"), ("entities", data.entities, "max_entities"))
    for nm, seq, cap_key in caps:
        if len(seq) > _b[cap_key]:
            raise ResearchRecordError(RecordErrorCode.LIMIT_EXCEEDED, f"too_many:{nm}")
    cost = _opt_nonneg_int(data.cost_usd_micros, "cost_usd_micros")
    if data.source_brief_id is not None:
        req_slug(data.source_brief_id, "source_brief_id")
    opt_sha256(data.source_brief_proof_sha256, "source_brief_proof_sha256")
    bucket: list[SecretKind] = []
    title = req_str(redact_text(req_str(data.title, "title", max_len=_b["title_max"]), bucket), "title", max_len=_b["title_max"])
    artifacts, seen = [], set()
    for a in data.key_artifacts:
        if a.ref_id in seen:
            raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, f"duplicate_ref_id:{a.ref_id}")
        seen.add(a.ref_id)
        artifacts.append(replace(a, label=redact_text(a.label, bucket), artifact_ref=redact_text(a.artifact_ref, bucket), run_id=a.run_id or run_id, revision=None if a.revision is None else redact_text(a.revision, bucket)))
    known = frozenset(seen)
    def _clean_slot(slot: MetricValue, row_name: str, row_basis: str | None, slot_name: str) -> MetricValue:
        if slot.citation_ref_id is not None:
            _check_refs((slot.citation_ref_id,), known, f"metric.{row_name}.{slot_name}")
        basis = row_basis if (slot.basis is None and slot.status is MetricAvailability.MEASURED) else slot.basis
        reason = None if slot.reason is None else redact_text(slot.reason, bucket)
        return replace(slot, metric_name=slot.metric_name or row_name, basis=basis, reason=reason)
    metrics = [
        replace(
            met,
            observed=_clean_slot(met.observed, met.name, met.basis, "observed"),
            floor=_clean_slot(met.floor, met.name, met.basis, "floor"),
            control=_clean_slot(met.control, met.name, met.basis, "control"),
        )
        for met in data.metrics
    ]
    summary = _clean_stmt(data.run_summary, known, "run_summary", bucket)
    anomalies = tuple(_clean_stmt(s, known, "anomalies_or_failures", bucket) for s in data.anomalies_or_failures)
    anom_none = _req_ref_list(data.anomalies_none_ref_ids, "anomalies_none_ref_ids", allow_empty=True)
    _check_refs(anom_none, known, "anomalies_none_ref_ids")
    questions = tuple(_clean_stmt(s, known, "open_questions", bucket) for s in data.open_questions)
    q_none = _req_ref_list(data.open_questions_none_ref_ids, "open_questions_none_ref_ids", allow_empty=True)
    _check_refs(q_none, known, "open_questions_none_ref_ids")
    if (not anomalies and not anom_none) or (not questions and not q_none):
        raise ResearchRecordError(RecordErrorCode.UNCITED_ENTRY, "section_requires_citation")
    ruled = tuple(_clean_stmt(s, known, "ruled_out", bucket) for s in data.ruled_out)
    action = _clean_stmt(data.recommended_next_action, known, "recommended_next_action", bucket)
    socratic = None
    if data.socratic_check is not None:
        _check_refs(data.socratic_check.counterevidence_ref_ids, known, "socratic_check")
        socratic = replace(data.socratic_check, question=redact_text(data.socratic_check.question, bucket))
    clean_tags = tuple(redact_text(t, bucket) for t in data.tags)
    clean_entities = tuple(redact_text(e, bucket) for e in data.entities)
    draft = CompiledWalkthrough(
        WALKTHROUGH_SCHEMA, "", run_id, title, data.evidence_status, data.build, cost, summary,
        tuple(metrics), tuple(artifacts), anomalies, anom_none, ruled, questions, q_none, action,
        socratic, data.source_brief_id, data.source_brief_proof_sha256, clean_tags, clean_entities,
        tuple(dict.fromkeys(bucket)),
    )
    unsigned = {k: v for k, v in draft.to_dict().items() if k != "walkthrough_digest_sha256"}
    return replace(draft, walkthrough_digest_sha256=hashlib.sha256(canonical_json_bytes(unsigned)).hexdigest())


def _fmt_refs(ref_ids: Sequence[str]) -> str:
    return " ".join(f"[{rid}]" for rid in ref_ids)


def _metric_refs(metric: MetricComparison) -> str:
    parts = [
        f"{label}:[{slot.citation_ref_id}]"
        for label, slot in (("obs", metric.observed), ("floor", metric.floor), ("ctrl", metric.control))
        if slot.citation_ref_id is not None
    ]
    return ", ".join(parts) or "none"


def _metrics_table(metrics: Sequence[MetricComparison]) -> list[str]:
    rows = [
        "| Metric | Observed | Starter Floor | Delta vs Floor | Matched Control | Delta vs Control | Ref |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    rows.extend(
        f"| {m.name} | {_fmt_slot(m.observed, m.unit)} | {_fmt_slot(m.floor, m.unit)} | "
        f"{_fmt_delta(m.delta_vs_floor, m.unit)} | {_fmt_slot(m.control, m.unit)} | "
        f"{_fmt_delta(m.delta_vs_control, m.unit)} | {_metric_refs(m)} |"
        for m in metrics
    )
    return rows


def render_walkthrough_markdown(walkthrough: CompiledWalkthrough) -> str:
    """Render a deterministic, researcher-readable Markdown report with grounded citations."""
    short = _b["short_digest_chars"]
    commit = "unavailable" if walkthrough.build.commit_sha is None else walkthrough.build.commit_sha[:short]
    wheel = "unavailable" if walkthrough.build.wheel_sha256 is None else walkthrough.build.wheel_sha256[:short]
    lines = [
        f"# {walkthrough.title}", "", f"- Run: `{walkthrough.run_id}`",
        f"- Evidence status: `{walkthrough.evidence_status.value}`",
        f"- Digest: `{walkthrough.walkthrough_digest_sha256[:short]}`",
        f"- Build commit: `{commit}` | wheel: `{wheel}`", f"- Cost: {_fmt_cost(walkthrough.cost_usd_micros)}",
    ]
    if walkthrough.source_brief_id is not None:
        lines.append(f"- Source brief: `{walkthrough.source_brief_id}`")
    lines.extend(["", "## Summary", "", f"{walkthrough.run_summary.text} {_fmt_refs(walkthrough.run_summary.citation_ref_ids)}", "", "## Metrics", "", *_metrics_table(walkthrough.metrics), "", "## Key Artifacts", ""])
    for art in walkthrough.key_artifacts:
        sha = "unavailable" if art.artifact_sha256 is None else art.artifact_sha256[:short]
        view = f", view=`{art.view_id}`" if art.view_id else ""
        lines.append(f"- [{art.ref_id}] {art.label}: `{art.artifact_ref}` (sha256=`{sha}`{view})")
    lines.extend(["", "## Anomalies and Failures", ""])
    lines.extend([f"- {s.text} {_fmt_refs(s.citation_ref_ids)}" for s in walkthrough.anomalies_or_failures] or [f"- None observed {_fmt_refs(walkthrough.anomalies_none_ref_ids)}"])
    if walkthrough.ruled_out:
        lines.extend(["", "## Ruled Out", *(("",) + tuple(f"- {s.text} {_fmt_refs(s.citation_ref_ids)}" for s in walkthrough.ruled_out))])
    lines.extend(["", "## Open Questions", ""])
    lines.extend([f"- {s.text} {_fmt_refs(s.citation_ref_ids)}" for s in walkthrough.open_questions] or [f"- None open {_fmt_refs(walkthrough.open_questions_none_ref_ids)}"])
    lines.extend(["", "## Recommended Next Action", "", f"{walkthrough.recommended_next_action.text} {_fmt_refs(walkthrough.recommended_next_action.citation_ref_ids)}"])
    if (sc := walkthrough.socratic_check) is not None:
        lines.extend(["", "## Check", ""])
        if sc.core_prediction is not None or sc.researcher_prediction is not None:
            lines.append(f"- Predictions: core=`{sc.core_prediction or 'unavailable'}`, researcher=`{sc.researcher_prediction or 'unavailable'}`")
        if sc.counterevidence_ref_ids:
            lines.append(f"- Counterevidence: {_fmt_refs(sc.counterevidence_ref_ids)}")
        lines.extend(["", sc.question])
    return "\n".join(lines) + "\n"


def render_plain_summary_baseline(walkthrough: CompiledWalkthrough) -> str:
    """Render a plain single-paragraph baseline control preserving ``unavailable`` values."""
    metrics = "; ".join(f"{m.name}={_fmt_slot(m.observed, m.unit)} (floor={_fmt_slot(m.floor, m.unit)}, control={_fmt_slot(m.control, m.unit)})" for m in walkthrough.metrics)
    anomalies = "; ".join(s.text for s in walkthrough.anomalies_or_failures) or "none reported"
    text = f"{walkthrough.title} (run {walkthrough.run_id}, status {walkthrough.evidence_status.value}, cost {_fmt_cost(walkthrough.cost_usd_micros)}): {walkthrough.run_summary.text} Metrics: {metrics}. Anomalies: {anomalies}. Next step: {walkthrough.recommended_next_action.text}"
    return " ".join(text.split()) + "\n"


def render_daily_summary_markdown(entries: Sequence[ResearchEntry], *, date_utc: str) -> str:
    """Render a deterministic UTC-day summary built strictly from filed record entries."""
    if not _DATE_RE.fullmatch(date_utc):
        raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, f"invalid_date_utc:{date_utc!r}")
    short = _b["short_digest_chars"]
    day = [e for e in entries if e.created_at_utc.startswith(date_utc) and e.kind is not EntryKind.WITHDRAWAL]
    body = [f"- [{e.entry_id} sha256:{e.entry_digest_sha256[:short]}] ({e.kind.value}, status={'unspecified' if e.evidence_status is None else e.evidence_status.value}) {e.title}: {' '.join(e.claim.split())}" for e in day]
    return "\n".join([f"# Daily Research Summary ({date_utc})", "", *(body or ["_No entries filed on this date._"])]) + "\n"


def _default_walkthrough_idem(project_id: str, run_id: str, supersedes_entry_id: str | None) -> str:
    raw = f"walkthrough:{project_id}:{run_id}" if supersedes_entry_id is None else f"walkthrough:{project_id}:{run_id}:supersedes:{supersedes_entry_id}"
    if len(raw) <= _b["idem_max"]:
        return raw
    return f"walkthrough:sha256:{hashlib.sha256(raw.encode()).hexdigest()[:_b['idem_digest_chars']]}"


def file_walkthrough(
    store: ResearchRecordStore, walkthrough: CompiledWalkthrough, session_id: str,
    project_id: str, author_role: str = "advisor", *, supersedes_entry_id: str | None = None,
    idempotency_key: str | None = None, now: datetime | None = None,
) -> AppendReceipt:
    """Persist the compiled walk-through JSON under its SHA-256 and file it idempotently."""
    sup_id = None if supersedes_entry_id is None else req_slug(supersedes_entry_id, "supersedes_entry_id")
    citations = tuple(RecordCitation(a.run_id or walkthrough.run_id, a.artifact_ref, a.trial_id, a.revision, a.artifact_sha256, a.excerpt_hash) for a in walkthrough.key_artifacts)
    claim = f"{walkthrough.run_summary.text}\nNext action: {walkthrough.recommended_next_action.text}"
    idem = _default_walkthrough_idem(project_id, walkthrough.run_id, sup_id) if idempotency_key is None else idempotency_key
    tags = (*walkthrough.tags, "walkthrough", f"status-{walkthrough.evidence_status.value}")
    doc_ref = walkthrough_doc_ref(walkthrough.walkthrough_digest_sha256)
    blob = canonical_json_bytes(walkthrough.to_dict())
    return store.append_entry(
        project_id=project_id, session_id=session_id, kind=EntryKind.WALKTHROUGH, author_role=author_role,
        title=walkthrough.title, claim=claim, citations=citations, tags=tags, entities=walkthrough.entities,
        build=walkthrough.build, evidence_status=walkthrough.evidence_status, supersedes_entry_id=sup_id,
        idempotency_key=idem, walkthrough_digest_sha256=walkthrough.walkthrough_digest_sha256,
        walkthrough_document_ref=doc_ref, walkthrough_blob=blob, walkthrough_run_id=walkthrough.run_id, now=now,
    )


def read_walkthrough(
    store: ResearchRecordStore, *, entry_id: str | None = None,
    walkthrough_digest_sha256: str | None = None, document_ref: str | None = None,
    project_id: str | None = None,
) -> StoredWalkthrough:
    """Reopen a persisted compiled walk-through JSON blob, verifying exact canonical digest."""
    entry, status, sup_by, w_by, w_reason, raw, rev, log_sha = store.read_walkthrough_blob(
        entry_id=entry_id, walkthrough_digest_sha256=walkthrough_digest_sha256,
        document_ref=document_ref, project_id=project_id,
    )
    try:
        parsed = loads_strict_json(raw.decode(), error_code=RecordErrorCode.CORRUPT_LOG)
    except UnicodeDecodeError as exc:
        raise ResearchRecordError(RecordErrorCode.CORRUPT_LOG, "invalid_walkthrough_utf8") from exc
    doc = CompiledWalkthrough.from_dict(parsed)
    assert entry.walkthrough_digest_sha256 is not None and entry.walkthrough_document_ref is not None
    if not hmac.compare_digest(doc.walkthrough_digest_sha256, entry.walkthrough_digest_sha256) or not hmac.compare_digest(raw, canonical_json_bytes(doc.to_dict())):
        raise ResearchRecordError(RecordErrorCode.CORRUPT_LOG, f"walkthrough_digest_mismatch:{entry.walkthrough_digest_sha256}")
    return StoredWalkthrough(doc, entry.walkthrough_document_ref, hashlib.sha256(raw).hexdigest(), entry, status, sup_by, w_by, w_reason, rev, log_sha)


@dataclass(frozen=True, slots=True)
class BlindPairPacket:
    study: dict[str, Any]; key: dict[str, Any]; assets: Mapping[str, str]


def _assert_blind_copy(text: str, field_name: str) -> str:
    checked = req_str(text, field_name, max_len=_b["label_max"])
    lowered = checked.lower()
    for term in _FORBIDDEN_BLIND_TERMS:
        if term in lowered:
            raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, f"blind_label_leak:{field_name}:{term}")
    return checked


def build_blind_pair_packet(
    walkthroughs: Sequence[CompiledWalkthrough], *, study_id: str, seed: str,
    title: str = _DEFAULT_BLIND_TITLE, question: str = _DEFAULT_BLIND_QUESTION,
    forced: bool = False, reference_layout: str = "beside",
) -> BlindPairPacket:
    """Build a blind A/B comparison packet capped at ``<= 10`` pairs matching ``rater``."""
    if not isinstance(study_id, str) or not _STUDY_ID_RE.fullmatch(study_id):
        raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "invalid_study_id")
    checked_seed = req_str(seed, "seed", max_len=_b["seed_max"])
    if reference_layout not in ("hold", "beside") or type(forced) is not bool or not walkthroughs:
        raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, "invalid_study_options_or_empty")
    if len(walkthroughs) > MAX_BLIND_PAIRS:
        raise ResearchRecordError(RecordErrorCode.BUDGET_EXCEEDED, f"pairs>{MAX_BLIND_PAIRS}")
    blind_title, blind_question = _assert_blind_copy(title, "title"), _assert_blind_copy(question, "question")
    items, key_items, assets = [], {}, {}
    for idx, wt in enumerate(walkthroughs, start=1):
        item_id = f"pair-{idx:02d}"
        ref_rel, left_rel, right_rel = f"assets/{item_id}-ref.md", f"assets/{item_id}-left.md", f"assets/{item_id}-right.md"
        structured, plain = render_walkthrough_markdown(wt), render_plain_summary_baseline(wt)
        flipped = bool(hmac.new(checked_seed.encode(), f"{study_id}:{idx}:{wt.walkthrough_digest_sha256}".encode(), hashlib.sha256).digest()[0] & 1)
        left_arm, right_arm = ("plain_summary", "walkthrough") if flipped else ("walkthrough", "plain_summary")
        assets[ref_rel] = "\n".join([f"# Reference Facts: {wt.run_id}", "", f"- Cost: {_fmt_cost(wt.cost_usd_micros)}", f"- Evidence status: `{wt.evidence_status.value}`", "", *_metrics_table(wt.metrics)]) + "\n"
        assets[left_rel], assets[right_rel] = (plain, structured) if flipped else (structured, plain)
        items.append({"id": item_id, "label": f"Item {idx}", "reference": ref_rel, "left": left_rel, "right": right_rel})
        key_items[item_id] = {"run_id": wt.run_id, "walkthrough_digest_sha256": wt.walkthrough_digest_sha256, "left_arm": left_arm, "right_arm": right_arm}
    study = {
        "schema": BLIND_STUDY_SCHEMA, "id": study_id, "title": blind_title, "kind": "pair",
        "question": blind_question, "reference_label": "Run facts",
        "reference_layout": reference_layout, "forced": forced, "items": items,
    }
    digest = hashlib.sha256(canonical_json_bytes(study))
    for rel_path in sorted(assets):
        digest.update(rel_path.encode())
        digest.update(assets[rel_path].encode())
    key = {"schema": BLIND_KEY_SCHEMA, "study_id": study_id, "seed_sha256": hashlib.sha256(checked_seed.encode()).hexdigest(), "study_sha256": digest.hexdigest(), "items": key_items}
    return BlindPairPacket(study, key, MappingProxyType(assets))


def export_blind_pair_study(
    output_dir: Path, walkthroughs: Sequence[CompiledWalkthrough], *, study_id: str, seed: str,
    title: str = _DEFAULT_BLIND_TITLE, question: str = _DEFAULT_BLIND_QUESTION,
    forced: bool = False, reference_layout: str = "beside",
) -> BlindPairPacket:
    """Write ``study.json``, separate ``key.json``, and ``assets/*.md`` via ``O_NOFOLLOW``."""
    packet = build_blind_pair_packet(walkthroughs, study_id=study_id, seed=seed, title=title, question=question, forced=forced, reference_layout=reference_layout)
    out = Path(output_dir)
    with open_private_dir_nofollow(out, create=True) as root_fd:
        if not (out / "assets").exists() and not (out / "assets").is_symlink():
            os.mkdir("assets", mode=_b["dir_mode"], dir_fd=root_fd)
        with open_private_dir_nofollow(out / "assets", create=False) as assets_fd:
            for rel_path, content in sorted(packet.assets.items()):
                atomic_write_dir_fd(assets_fd, Path(rel_path).name, content.encode())
        atomic_write_dir_fd(root_fd, "study.json", canonical_json_bytes(packet.study))
        atomic_write_dir_fd(root_fd, "key.json", canonical_json_bytes(packet.key))
    return packet


@dataclass(frozen=True, slots=True)
class SocraticPredictionPrompt(_DictMixin):
    """Pre-reveal prediction request bound to an unanswered ``SocraticCheck``."""

    check: SocraticCheck
    metric_name: str
    basis: str
    choices: tuple[str, ...]
    prompt_text: str
    baseline_summary: str | None = None


def build_socratic_prediction_prompt(
    question: str,
    metric_name: str,
    basis: str,
    *,
    baseline_summary: str | None = None,
) -> SocraticPredictionPrompt:
    """Return a concise pre-reveal prediction prompt bound to ``SocraticCheck``."""
    check = SocraticCheck(question=question)
    checked_metric = req_str(metric_name, "socratic.metric_name", max_len=_b["label_max"]).strip()
    checked_basis = req_str(basis, "socratic.basis", max_len=_b["label_max"]).strip()
    checked_baseline = opt_str(baseline_summary, "socratic.baseline_summary", max_len=_b["text_max"])
    if checked_baseline is not None:
        checked_baseline = checked_baseline.strip()
    choices = ("up", "flat", "down")
    parts = [f"Before viewing {checked_metric} ({checked_basis}): {check.question}"]
    if checked_baseline is not None:
        parts.append(f"Baseline: {checked_baseline}")
    parts.append(f"Predict one of: {', '.join(choices)}.")
    return SocraticPredictionPrompt(
        check=check,
        metric_name=checked_metric,
        basis=checked_basis,
        choices=choices,
        prompt_text=" ".join(parts),
        baseline_summary=checked_baseline,
    )
