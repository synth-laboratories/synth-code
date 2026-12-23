"""Bounded cohort selections, deterministic contributor paging, and frozen findings (SYN-6521)."""

from __future__ import annotations

import base64
import json
import math
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from pathlib import Path
from typing import Any

from .limits import LIMITS
from .views.paired import (
    ComparabilityState,
    CrossSourceComparisonResult,
    CrossSourceRow,
    JoinKeyRecord,
    JoinKeySpec,
    Measurement,
    MeasurementState,
    PairedRefused,
    PairOutcomeKind,
    SourceRow,
    SourceSeries,
    canonical_bytes,
    canonical_digest,
)
from .views.paired import compare_sources_paired as _compare_paired
from .views.paired import compare_sources_tradeoff as _compare_tradeoff

__all__ = [
    "FINDING_FORMAT", "AggregateCohort", "AggregationDefinition", "CaseCorrectionDelta",
    "CohortRefusalCode", "CohortRefused", "CohortSelection", "ComparabilityState",
    "ContributorPage", "ContributorRecord", "ContributorRole", "ContributorStatus",
    "CorrectionReplayReport", "CrossSourceComparisonResult", "CrossSourceRow", "Denominators",
    "DiffSelection", "FrozenFinding", "IntervalSelection", "JoinKeyRecord", "JoinKeySpec",
    "Measurement", "MeasurementState", "PairOutcomeKind", "SelectionKind", "SelectionTarget",
    "SourceRow", "SourceSeries", "TimeAnchor", "TimeAnchorMode", "TraceSpanSelection",
    "ViewerLocalState", "build_aggregate_cohort", "canonical_bytes", "canonical_digest",
    "compare_sources_paired", "compare_sources_tradeoff", "load_frozen_finding", "parse_selection",
    "reopen_with_viewer_state", "replay_source_correction", "require_keys", "require_nonempty_str",
    "require_sha256", "save_frozen_finding",
]

FINDING_FORMAT = "synth.cohort-finding.v1"
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


class CohortRefusalCode(StrEnum):
    """Typed fail-closed refusal codes for SYN-6521 cohort and join operations."""

    INVALID_SCHEMA = "cohort_invalid_schema"
    UNKNOWN_FIELDS = "cohort_unknown_fields"
    INVALID_DIGEST = "cohort_invalid_digest"
    INVALID_BOUNDS = "cohort_invalid_bounds"
    INVALID_CURSOR = "cohort_invalid_cursor"
    INVALID_PAGE_SIZE = "cohort_invalid_page_size"
    INVALID_JOIN_KEY = "cohort_invalid_join_key"
    DUPLICATE_JOIN_KEY = "cohort_duplicate_join_key"
    JOIN_KEY_MISMATCH = "cohort_join_key_mismatch"
    UNIT_INCOMPARABLE = "cohort_unit_incomparable"
    EVALUATOR_INCOMPARABLE = "cohort_evaluator_incomparable"
    REVISION_MISMATCH = "cohort_revision_mismatch"
    SNAPSHOT_CONFLICT = "cohort_snapshot_conflict"
    COHORT_LIMIT_EXCEEDED = "cohort_limit_exceeded"
    TIME_ANCHOR_INVALID = "cohort_time_anchor_invalid"


class CohortRefused(PairedRefused):
    """Typed boundary refusal raised when cohort/selection invariants fail."""

    code: CohortRefusalCode

    def __init__(self, code: CohortRefusalCode, detail: str) -> None:
        super().__init__(code.value, detail)
        self.code = code


def _wrap_paired(exc: PairedRefused) -> CohortRefused:
    try:
        return CohortRefused(CohortRefusalCode(exc.code), exc.detail)
    except ValueError:
        return CohortRefused(CohortRefusalCode.INVALID_SCHEMA, exc.detail)


def require_nonempty_str(value: object, field: str, *, max_chars: int = LIMITS.plugin_host_identity_chars_max) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value or len(value) > max_chars:
        raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, f"Field {field!r} must be non-empty within {max_chars} chars.")
    return value


def require_sha256(value: object, field: str) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise CohortRefused(CohortRefusalCode.INVALID_DIGEST, f"Field {field!r} must be a 64-char lowercase SHA-256 hex digest.")
    return value


def require_keys(payload: object, *, required: frozenset[str], optional: frozenset[str] = frozenset(), label: str) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, f"{label} must be a JSON object.")
    keys = set(payload.keys())
    if unknown := sorted(keys - required - optional):
        raise CohortRefused(CohortRefusalCode.UNKNOWN_FIELDS, f"{label} has unknown fields: {unknown}.")
    if missing := sorted(required - keys):
        raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, f"{label} missing required fields: {missing}.")
    return payload


def _nonneg_int(value: object, field: str) -> int:
    if type(value) is not int or value < 0:
        raise CohortRefused(CohortRefusalCode.INVALID_BOUNDS, f"Field {field!r} must be a non-negative integer.")
    return value


def _finite_num(value: object, field: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or abs(value) > 1e308:
        raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, f"Field {field!r} must be a finite number.")
    return value


def _sorted_pairs(items: Mapping[str, Any] | Sequence[tuple[str, Any]]) -> tuple[tuple[str, Any], ...]:
    pairs = list(items.items()) if isinstance(items, Mapping) else list(items)
    out: list[tuple[str, Any]] = []
    seen: set[str] = set()
    for pair in pairs:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, "Key-value pairs must have length 2.")
        key = require_nonempty_str(pair[0], "pair.key")
        if key in seen:
            raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, f"Duplicate key {key!r}.")
        seen.add(key)
        try:
            canonical_bytes(pair[1])
        except PairedRefused as exc:
            raise _wrap_paired(exc) from exc
        out.append((key, pair[1]))
    out.sort(key=lambda item: item[0])
    return tuple(out)


class SelectionKind(StrEnum):
    COHORT = "cohort"
    INTERVAL = "interval"
    TRACE_SPAN = "trace_span"
    DIFF = "diff"


class ContributorStatus(StrEnum):
    INCLUDED = "included"
    EXCLUDED = "excluded"
    UNAVAILABLE = "unavailable"


class ContributorRole(StrEnum):
    GAIN = "gain"
    LOSS = "loss"
    TIE = "tie"
    COUNTEREXAMPLE = "counterexample"
    INCOMPLETE = "incomplete"
    UNMATCHED = "unmatched"


class TimeAnchorMode(StrEnum):
    PINNED = "pinned"
    FOLLOWING = "following"


@dataclass(frozen=True, slots=True)
class TimeAnchor:
    """Explicit follow-vs-pin time anchor decoupled from cohort identity."""

    mode: TimeAnchorMode
    cursor_seq: int | None
    step: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.mode, TimeAnchorMode):
            raise CohortRefused(CohortRefusalCode.TIME_ANCHOR_INVALID, "Invalid time anchor mode.")
        if self.mode is TimeAnchorMode.PINNED and self.cursor_seq is None:
            raise CohortRefused(CohortRefusalCode.TIME_ANCHOR_INVALID, "Pinned time anchor requires cursor_seq.")
        if self.cursor_seq is not None:
            _nonneg_int(self.cursor_seq, "time_anchor.cursor_seq")
        if self.step is not None:
            _nonneg_int(self.step, "time_anchor.step")

    @classmethod
    def pinned(cls, cursor_seq: int, *, step: int | None = None) -> TimeAnchor:
        return cls(TimeAnchorMode.PINNED, cursor_seq, step)

    @classmethod
    def following(cls, cursor_seq: int | None = None, *, step: int | None = None) -> TimeAnchor:
        return cls(TimeAnchorMode.FOLLOWING, cursor_seq, step)

    def advance(self, new_seq: int, *, step: int | None = None) -> TimeAnchor:
        _nonneg_int(new_seq, "new_seq")
        if step is not None:
            _nonneg_int(step, "step")
        if self.mode is TimeAnchorMode.PINNED:
            return self
        if self.cursor_seq is not None and new_seq < self.cursor_seq:
            raise CohortRefused(CohortRefusalCode.TIME_ANCHOR_INVALID, "Cannot move following anchor backwards.")
        return TimeAnchor(TimeAnchorMode.FOLLOWING, new_seq, self.step if step is None else step)

    def to_payload(self) -> dict[str, Any]:
        return {"mode": self.mode.value, "cursor_seq": self.cursor_seq, "step": self.step}

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> TimeAnchor:
        d = require_keys(payload, required=frozenset({"mode", "cursor_seq"}), optional=frozenset({"step"}), label="TimeAnchor")
        try:
            return cls(TimeAnchorMode(d["mode"]), d["cursor_seq"], d.get("step"))
        except ValueError as exc:
            raise CohortRefused(CohortRefusalCode.TIME_ANCHOR_INVALID, f"Unknown mode {d['mode']!r}.") from exc


@dataclass(frozen=True, slots=True)
class ViewerLocalState:
    """Viewer-local workspace state excluded from canonical shared finding digests."""

    viewer_id: str
    sort_field: str = "join_key"
    sort_direction: str = "ascending"
    focus_key: str | None = None
    draft_text: str = ""
    panel_placement: str = "side"

    def __post_init__(self) -> None:
        require_nonempty_str(self.viewer_id, "viewer_id")
        if self.sort_field not in {"join_key", "baseline", "candidate", "delta", "role"}:
            raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, f"Unsupported sort_field {self.sort_field!r}.")
        if self.sort_direction not in {"ascending", "descending"}:
            raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, f"Invalid sort_direction {self.sort_direction!r}.")
        if self.focus_key is not None:
            require_nonempty_str(self.focus_key, "focus_key")
        if not isinstance(self.draft_text, str) or len(self.draft_text.encode("utf-8")) > LIMITS.user_message_bytes_max:
            raise CohortRefused(CohortRefusalCode.INVALID_BOUNDS, "draft_text exceeds user_message_bytes_max.")
        require_nonempty_str(self.panel_placement, "panel_placement")


@dataclass(frozen=True, slots=True)
class IntervalSelection:
    source_id: str
    run_id: str
    metric: str
    start_step: int
    end_step: int
    source_revision_sha256: str
    time_anchor: TimeAnchor
    label: str = ""

    def __post_init__(self) -> None:
        for k, v in (("source_id", self.source_id), ("run_id", self.run_id), ("metric", self.metric)):
            require_nonempty_str(v, k)
        if _nonneg_int(self.end_step, "end_step") < _nonneg_int(self.start_step, "start_step"):
            raise CohortRefused(CohortRefusalCode.INVALID_BOUNDS, "Interval end_step must be >= start_step.")
        require_sha256(self.source_revision_sha256, "source_revision_sha256")
        if not isinstance(self.label, str) or len(self.label) > LIMITS.notice_title_chars:
            raise CohortRefused(CohortRefusalCode.INVALID_BOUNDS, "label exceeds notice_title_chars.")

    def to_payload(self) -> dict[str, Any]:
        return {"kind": SelectionKind.INTERVAL.value, "source_id": self.source_id, "run_id": self.run_id, "metric": self.metric, "start_step": self.start_step, "end_step": self.end_step, "source_revision_sha256": self.source_revision_sha256, "time_anchor": self.time_anchor.to_payload(), "label": self.label}


@dataclass(frozen=True, slots=True)
class TraceSpanSelection:
    source_id: str
    run_id: str
    episode_id: str
    trace_id: str
    span_id: str
    start_event: int
    end_event: int
    source_revision_sha256: str
    time_anchor: TimeAnchor

    def __post_init__(self) -> None:
        for k, v in (("source_id", self.source_id), ("run_id", self.run_id), ("episode_id", self.episode_id), ("trace_id", self.trace_id), ("span_id", self.span_id)):
            require_nonempty_str(v, k)
        if _nonneg_int(self.end_event, "end_event") < _nonneg_int(self.start_event, "start_event"):
            raise CohortRefused(CohortRefusalCode.INVALID_BOUNDS, "TraceSpan end_event must be >= start_event.")
        require_sha256(self.source_revision_sha256, "source_revision_sha256")

    def to_payload(self) -> dict[str, Any]:
        return {"kind": SelectionKind.TRACE_SPAN.value, "source_id": self.source_id, "run_id": self.run_id, "episode_id": self.episode_id, "trace_id": self.trace_id, "span_id": self.span_id, "start_event": self.start_event, "end_event": self.end_event, "source_revision_sha256": self.source_revision_sha256, "time_anchor": self.time_anchor.to_payload()}


@dataclass(frozen=True, slots=True)
class DiffSelection:
    source_id: str
    run_id: str
    path: str
    base_revision_sha256: str
    head_revision_sha256: str
    hunk_sha256: str
    start_line: int
    end_line: int
    time_anchor: TimeAnchor

    def __post_init__(self) -> None:
        require_nonempty_str(self.source_id, "source_id")
        require_nonempty_str(self.run_id, "run_id")
        require_nonempty_str(self.path, "path", max_chars=LIMITS.wire_identifier_max)
        for k, v in (("base_revision_sha256", self.base_revision_sha256), ("head_revision_sha256", self.head_revision_sha256), ("hunk_sha256", self.hunk_sha256)):
            require_sha256(v, k)
        if type(self.start_line) is not int or type(self.end_line) is not int or self.start_line < 1 or self.end_line < self.start_line:
            raise CohortRefused(CohortRefusalCode.INVALID_BOUNDS, "Diff lines must satisfy 1 <= start_line <= end_line.")

    def to_payload(self) -> dict[str, Any]:
        return {"kind": SelectionKind.DIFF.value, "source_id": self.source_id, "run_id": self.run_id, "path": self.path, "base_revision_sha256": self.base_revision_sha256, "head_revision_sha256": self.head_revision_sha256, "hunk_sha256": self.hunk_sha256, "start_line": self.start_line, "end_line": self.end_line, "time_anchor": self.time_anchor.to_payload()}


@dataclass(frozen=True, slots=True)
class CohortSelection:
    source_id: str
    run_id: str
    cohort_id: str
    join_key_spec: JoinKeySpec
    members: tuple[JoinKeyRecord, ...]
    source_revision_sha256: str
    time_anchor: TimeAnchor

    def __post_init__(self) -> None:
        for k, v in (("source_id", self.source_id), ("run_id", self.run_id), ("cohort_id", self.cohort_id)):
            require_nonempty_str(v, k)
        if not self.members or len(self.members) > LIMITS.freeze_case_ids_max:
            raise CohortRefused(CohortRefusalCode.COHORT_LIMIT_EXCEEDED, "Cohort members out of bounds.")
        if len({m.as_tuple() for m in self.members}) != len(self.members):
            raise CohortRefused(CohortRefusalCode.DUPLICATE_JOIN_KEY, "Duplicate join key in cohort selection.")
        require_sha256(self.source_revision_sha256, "source_revision_sha256")

    def to_payload(self) -> dict[str, Any]:
        return {"kind": SelectionKind.COHORT.value, "source_id": self.source_id, "run_id": self.run_id, "cohort_id": self.cohort_id, "join_key_spec": self.join_key_spec.to_payload(), "members": [m.to_payload() for m in self.members], "source_revision_sha256": self.source_revision_sha256, "time_anchor": self.time_anchor.to_payload()}


SelectionTarget = IntervalSelection | TraceSpanSelection | DiffSelection | CohortSelection


def parse_selection(payload: Mapping[str, Any]) -> SelectionTarget:
    """Strictly parse a serialized selection object, rejecting unknown fields or kinds."""
    if not isinstance(payload, Mapping) or "kind" not in payload:
        raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, "Selection payload requires 'kind'.")
    try:
        kind = SelectionKind(payload["kind"])
    except ValueError as exc:
        raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, f"Unknown selection kind {payload['kind']!r}.") from exc
    if kind is SelectionKind.INTERVAL:
        d = require_keys(payload, required=frozenset({"kind", "source_id", "run_id", "metric", "start_step", "end_step", "source_revision_sha256", "time_anchor"}), optional=frozenset({"label"}), label="IntervalSelection")
        return IntervalSelection(d["source_id"], d["run_id"], d["metric"], d["start_step"], d["end_step"], d["source_revision_sha256"], TimeAnchor.from_payload(d["time_anchor"]), d.get("label", ""))
    if kind is SelectionKind.TRACE_SPAN:
        d = require_keys(payload, required=frozenset({"kind", "source_id", "run_id", "episode_id", "trace_id", "span_id", "start_event", "end_event", "source_revision_sha256", "time_anchor"}), label="TraceSpanSelection")
        return TraceSpanSelection(d["source_id"], d["run_id"], d["episode_id"], d["trace_id"], d["span_id"], d["start_event"], d["end_event"], d["source_revision_sha256"], TimeAnchor.from_payload(d["time_anchor"]))
    if kind is SelectionKind.DIFF:
        d = require_keys(payload, required=frozenset({"kind", "source_id", "run_id", "path", "base_revision_sha256", "head_revision_sha256", "hunk_sha256", "start_line", "end_line", "time_anchor"}), label="DiffSelection")
        return DiffSelection(d["source_id"], d["run_id"], d["path"], d["base_revision_sha256"], d["head_revision_sha256"], d["hunk_sha256"], d["start_line"], d["end_line"], TimeAnchor.from_payload(d["time_anchor"]))
    d = require_keys(payload, required=frozenset({"kind", "source_id", "run_id", "cohort_id", "join_key_spec", "members", "source_revision_sha256", "time_anchor"}), label="CohortSelection")
    if not isinstance(d["members"], list):
        raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, "CohortSelection.members must be a list.")
    try:
        spec = JoinKeySpec.from_payload(d["join_key_spec"])
        members = tuple(JoinKeyRecord.from_payload(item) for item in d["members"])
    except PairedRefused as exc:
        raise _wrap_paired(exc) from exc
    return CohortSelection(d["source_id"], d["run_id"], d["cohort_id"], spec, members, d["source_revision_sha256"], TimeAnchor.from_payload(d["time_anchor"]))


@dataclass(frozen=True, slots=True)
class AggregationDefinition:
    """Identifies the aggregation formula, parameters, evaluator, split, and input revisions."""

    name: str
    metric: str
    unit: str
    evaluator_id: str
    evaluator_sha256: str
    split: str
    input_revisions: tuple[tuple[str, str], ...]
    parameters: tuple[tuple[str, Any], ...] = ()

    def __post_init__(self) -> None:
        for k, v in (("name", self.name), ("metric", self.metric), ("unit", self.unit), ("evaluator_id", self.evaluator_id), ("split", self.split)):
            require_nonempty_str(v, f"definition.{k}")
        require_sha256(self.evaluator_sha256, "definition.evaluator_sha256")
        revs = _sorted_pairs(self.input_revisions)
        if not revs:
            raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, "input_revisions cannot be empty.")
        for source, sha in revs:
            require_sha256(sha, f"input_revisions[{source}]")
        object.__setattr__(self, "input_revisions", revs)
        object.__setattr__(self, "parameters", _sorted_pairs(self.parameters))

    def to_payload(self) -> dict[str, Any]:
        return {"name": self.name, "metric": self.metric, "unit": self.unit, "evaluator_id": self.evaluator_id, "evaluator_sha256": self.evaluator_sha256, "split": self.split, "input_revisions": dict(self.input_revisions), "parameters": dict(self.parameters)}

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> AggregationDefinition:
        d = require_keys(payload, required=frozenset({"name", "metric", "unit", "evaluator_id", "evaluator_sha256", "split", "input_revisions", "parameters"}), label="AggregationDefinition")
        if not isinstance(d["input_revisions"], Mapping) or not isinstance(d["parameters"], Mapping):
            raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, "input_revisions and parameters must be objects.")
        return cls(d["name"], d["metric"], d["unit"], d["evaluator_id"], d["evaluator_sha256"], d["split"], tuple(sorted(d["input_revisions"].items())), tuple(sorted(d["parameters"].items())))


@dataclass(frozen=True, slots=True)
class Denominators:
    """Explicit population, included, excluded, unavailable, and coverage counts."""

    total: int
    included: int
    excluded: int
    unavailable: int
    paired: int
    missing: int
    coverage_ratio: float | None

    def __post_init__(self) -> None:
        for name in ("total", "included", "excluded", "unavailable", "paired", "missing"):
            _nonneg_int(getattr(self, name), f"denominators.{name}")
        if self.included + self.excluded + self.unavailable != self.total:
            raise CohortRefused(CohortRefusalCode.INVALID_BOUNDS, "included + excluded + unavailable must equal total.")
        if self.paired > self.included:
            raise CohortRefused(CohortRefusalCode.INVALID_BOUNDS, "paired cannot exceed included.")
        if self.total == 0 and self.coverage_ratio is not None:
            raise CohortRefused(CohortRefusalCode.INVALID_BOUNDS, "coverage_ratio must be None when total == 0.")

    @classmethod
    def from_counts(cls, *, total: int, included: int, excluded: int, unavailable: int, paired: int, missing: int) -> Denominators:
        return cls(total, included, excluded, unavailable, paired, missing, (included / total) if total > 0 else None)

    def to_payload(self) -> dict[str, Any]:
        return {"total": self.total, "included": self.included, "excluded": self.excluded, "unavailable": self.unavailable, "paired": self.paired, "missing": self.missing, "coverage_ratio": self.coverage_ratio}

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> Denominators:
        d = require_keys(payload, required=frozenset({"total", "included", "excluded", "unavailable", "paired", "missing", "coverage_ratio"}), label="Denominators")
        return cls(**d)


@dataclass(frozen=True, slots=True)
class ContributorRecord:
    """One case backing an aggregate statistic, bound to its producer record revision."""

    join_key: JoinKeyRecord
    status: ContributorStatus
    role: ContributorRole
    baseline: Measurement
    candidate: Measurement
    delta: float | None
    producer_record_id: str
    producer_revision_sha256: str
    exclusion_reason: str | None = None
    notes: str = ""

    def __post_init__(self) -> None:
        require_nonempty_str(self.producer_record_id, "producer_record_id")
        require_sha256(self.producer_revision_sha256, "producer_revision_sha256")
        if self.status is ContributorStatus.INCLUDED:
            if not (self.baseline.is_measured and self.candidate.is_measured) or self.delta is None:
                raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, "Included contributor requires measured values and delta.")
            _finite_num(self.delta, "contributor.delta")
        else:
            if self.delta is not None:
                raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, "Non-included contributor must have delta=None.")
            if self.status is ContributorStatus.EXCLUDED:
                require_nonempty_str(self.exclusion_reason, "contributor.exclusion_reason")

    def to_payload(self) -> dict[str, Any]:
        return {"join_key": self.join_key.to_payload(), "status": self.status.value, "role": self.role.value, "baseline": self.baseline.to_payload(), "candidate": self.candidate.to_payload(), "delta": self.delta, "producer_record_id": self.producer_record_id, "producer_revision_sha256": self.producer_revision_sha256, "exclusion_reason": self.exclusion_reason, "notes": self.notes}

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> ContributorRecord:
        d = require_keys(payload, required=frozenset({"join_key", "status", "role", "baseline", "candidate", "delta", "producer_record_id", "producer_revision_sha256", "exclusion_reason", "notes"}), label="ContributorRecord")
        try:
            jk = JoinKeyRecord.from_payload(d["join_key"])
            base, cand = Measurement.from_payload(d["baseline"]), Measurement.from_payload(d["candidate"])
        except PairedRefused as exc:
            raise _wrap_paired(exc) from exc
        return cls(jk, ContributorStatus(d["status"]), ContributorRole(d["role"]), base, cand, d["delta"], d["producer_record_id"], d["producer_revision_sha256"], d["exclusion_reason"], d["notes"])


def _encode_cursor(revision: str, offset: int, role: str | None, status: str | None) -> str:
    raw = canonical_bytes({"rev": revision, "offset": offset, "role": role, "status": status})
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(token: str, rev: str, role: str | None, status: str | None, total: int) -> int:
    if not isinstance(token, str) or not token:
        raise CohortRefused(CohortRefusalCode.INVALID_CURSOR, "Cursor must be a non-empty string.")
    pad = "=" * ((4 - len(token) % 4) % 4)
    try:
        decoded = json.loads(base64.urlsafe_b64decode(token + pad).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise CohortRefused(CohortRefusalCode.INVALID_CURSOR, "Malformed pagination cursor.") from exc
    data = require_keys(decoded, required=frozenset({"rev", "offset", "role", "status"}), label="Cursor")
    if data["rev"] != rev or data["role"] != role or data["status"] != status:
        raise CohortRefused(CohortRefusalCode.INVALID_CURSOR, "Cursor does not match aggregate revision or filter.")
    offset = data["offset"]
    if type(offset) is not int or offset < 0 or (total == 0 and offset > 0) or (total > 0 and offset >= total):
        raise CohortRefused(CohortRefusalCode.INVALID_CURSOR, "Cursor offset is out of bounds.")
    return offset


@dataclass(frozen=True, slots=True)
class ContributorPage:
    items: tuple[ContributorRecord, ...]
    page_size: int
    cursor: str | None
    next_cursor: str | None
    total_matching: int
    denominators: Denominators
    filter_role: ContributorRole | None
    filter_status: ContributorStatus | None
    aggregate_revision_sha256: str


@dataclass(frozen=True, slots=True)
class AggregateCohort:
    """Aggregate result paired with deterministic, paged contributor access."""

    definition: AggregationDefinition
    join_key_spec: JoinKeySpec
    contributors: tuple[ContributorRecord, ...]
    denominators: Denominators
    missing_members: tuple[JoinKeyRecord, ...]
    gains: int
    losses: int
    ties: int
    measured_zeros_baseline: int
    measured_zeros_candidate: int
    mean_baseline: float | None
    mean_candidate: float | None
    mean_delta: float | None
    revision_sha256: str

    def _slice_page(self, matched: list[ContributorRecord], cursor: str | None, page_size: int, role_key: str | None, status_key: str | None, filter_role: ContributorRole | None, filter_status: ContributorStatus | None) -> ContributorPage:
        if type(page_size) is not int or page_size < 1 or page_size > LIMITS.receipt_usage_page_rows:
            raise CohortRefused(CohortRefusalCode.INVALID_PAGE_SIZE, f"page_size must be in 1..{LIMITS.receipt_usage_page_rows}.")
        offset = 0 if cursor is None else _decode_cursor(cursor, self.revision_sha256, role_key, status_key, len(matched))
        end = offset + page_size
        nxt = _encode_cursor(self.revision_sha256, end, role_key, status_key) if end < len(matched) else None
        return ContributorPage(tuple(matched[offset:end]), page_size, cursor, nxt, len(matched), self.denominators, filter_role, filter_status, self.revision_sha256)

    def page(self, *, cursor: str | None = None, page_size: int = LIMITS.client_event_page_rows, role: ContributorRole | None = None, status: ContributorStatus | None = None) -> ContributorPage:
        matched = [r for r in self.contributors if (role is None or r.role is role) and (status is None or r.status is status)]
        return self._slice_page(matched, cursor, page_size, role.value if role else None, status.value if status else None, role, status)

    def expand_role(self, role: ContributorRole) -> tuple[ContributorRecord, ...]:
        return tuple(r for r in self.contributors if r.role is role)

    def counterexamples(self, *, cursor: str | None = None, page_size: int = LIMITS.client_event_page_rows) -> ContributorPage:
        matched = [r for r in self.contributors if r.role in (ContributorRole.LOSS, ContributorRole.COUNTEREXAMPLE)]
        return self._slice_page(matched, cursor, page_size, "counterexamples", None, ContributorRole.COUNTEREXAMPLE, None)

    def freeze(self, finding_id: str, selection: SelectionTarget, *, title: str, created_by: str, parent_revision_sha256: str | None = None, subset_role: ContributorRole | None = None) -> FrozenFinding:
        rows = self.expand_role(subset_role) if subset_role is not None else self.contributors
        return FrozenFinding.create(
            finding_id=finding_id, title=title, created_by=created_by, selection=selection,
            definition=self.definition, join_key_spec=self.join_key_spec, denominators=self.denominators,
            contributors=rows, missing_members=self.missing_members, parent_revision_sha256=parent_revision_sha256,
        )


def build_aggregate_cohort(
    definition: AggregationDefinition,
    join_key_spec: JoinKeySpec,
    contributors: Sequence[ContributorRecord],
    *,
    expected_population: Sequence[JoinKeyRecord] | None = None,
) -> AggregateCohort:
    """Validate uniqueness, compute exact denominators/means, and seal canonical revision."""
    if len(contributors) > LIMITS.freeze_case_ids_max:
        raise CohortRefused(CohortRefusalCode.COHORT_LIMIT_EXCEEDED, "Contributor count exceeds freeze_case_ids_max.")
    by_key: dict[tuple[str, int], ContributorRecord] = {}
    for rec in contributors:
        if (k := rec.join_key.as_tuple()) in by_key:
            raise CohortRefused(CohortRefusalCode.DUPLICATE_JOIN_KEY, f"Duplicate contributor key {rec.join_key.label()}.")
        by_key[k] = rec
    ordered = tuple(by_key[k] for k in sorted(by_key))
    missing: list[JoinKeyRecord] = []
    if expected_population is not None:
        seen_exp: set[tuple[str, int]] = set()
        for m in expected_population:
            if (mk := m.as_tuple()) in seen_exp:
                raise CohortRefused(CohortRefusalCode.DUPLICATE_JOIN_KEY, f"Duplicate population key {m.label()}.")
            seen_exp.add(mk)
            if mk not in by_key:
                missing.append(m)
        missing.sort(key=lambda item: item.as_tuple())
    inc_rows = [r for r in ordered if r.status is ContributorStatus.INCLUDED]
    excl = sum(1 for r in ordered if r.status is ContributorStatus.EXCLUDED)
    unav = sum(1 for r in ordered if r.status is ContributorStatus.UNAVAILABLE) + len(missing)
    denoms = Denominators.from_counts(
        total=len(ordered) + len(missing), included=len(inc_rows), excluded=excl, unavailable=unav,
        paired=len(inc_rows), missing=len(missing) + sum(1 for r in ordered if r.role is ContributorRole.UNMATCHED),
    )
    lf = [f for r in inc_rows if (f := r.baseline.as_fraction()) is not None]
    rf = [f for r in inc_rows if (f := r.candidate.as_fraction()) is not None]
    n = len(inc_rows)
    rev = canonical_digest({"definition": definition.to_payload(), "join_key_spec": join_key_spec.to_payload(), "contributors": [r.to_payload() for r in ordered], "missing_members": [m.to_payload() for m in missing], "denominators": denoms.to_payload()})
    return AggregateCohort(
        definition, join_key_spec, ordered, denoms, tuple(missing),
        sum(1 for a, b in zip(lf, rf) if b > a), sum(1 for a, b in zip(lf, rf) if b < a), sum(1 for a, b in zip(lf, rf) if b == a),
        sum(1 for r in inc_rows if r.baseline.is_measured_zero), sum(1 for r in inc_rows if r.candidate.is_measured_zero),
        float(sum(lf, Fraction(0)) / n) if n else None,
        float(sum(rf, Fraction(0)) / n) if n else None,
        float((sum(rf, Fraction(0)) - sum(lf, Fraction(0))) / n) if n else None,
        rev,
    )


def compare_sources_paired(baseline: SourceSeries, candidate: SourceSeries, *, expected_unit: str = "", gain_threshold: float = 0.0, raise_on_incomparable: bool = False) -> CrossSourceComparisonResult:
    try:
        return _compare_paired(baseline, candidate, expected_unit=expected_unit, gain_threshold=gain_threshold, raise_on_incomparable=raise_on_incomparable)
    except PairedRefused as exc:
        raise _wrap_paired(exc) from exc


def compare_sources_tradeoff(primary: SourceSeries, secondary: SourceSeries, *, primary_baseline: SourceSeries | None = None, secondary_baseline: SourceSeries | None = None, raise_on_incomparable: bool = False) -> CrossSourceComparisonResult:
    try:
        return _compare_tradeoff(primary, secondary, primary_baseline=primary_baseline, secondary_baseline=secondary_baseline, raise_on_incomparable=raise_on_incomparable)
    except PairedRefused as exc:
        raise _wrap_paired(exc) from exc


@dataclass(frozen=True, slots=True)
class FrozenFinding:
    """Immutable shared finding snapshot reopening at exact producer inputs."""

    format: str
    finding_id: str
    title: str
    created_by: str
    parent_revision_sha256: str | None
    selection: SelectionTarget
    definition: AggregationDefinition
    join_key_spec: JoinKeySpec
    denominators: Denominators
    contributors: tuple[ContributorRecord, ...]
    missing_members: tuple[JoinKeyRecord, ...]
    revision_sha256: str

    @classmethod
    def create(cls, *, finding_id: str, title: str, created_by: str, selection: SelectionTarget, definition: AggregationDefinition, join_key_spec: JoinKeySpec, denominators: Denominators, contributors: Sequence[ContributorRecord], missing_members: Sequence[JoinKeyRecord] = (), parent_revision_sha256: str | None = None) -> FrozenFinding:
        require_nonempty_str(finding_id, "finding_id")
        require_nonempty_str(title, "title", max_chars=LIMITS.notice_title_chars)
        require_nonempty_str(created_by, "created_by")
        if parent_revision_sha256 is not None:
            require_sha256(parent_revision_sha256, "parent_revision_sha256")
        ordered = tuple(sorted(contributors, key=lambda r: r.join_key.as_tuple()))
        missing = tuple(sorted(missing_members, key=lambda m: m.as_tuple()))
        body = {"format": FINDING_FORMAT, "finding_id": finding_id, "title": title, "created_by": created_by, "parent_revision_sha256": parent_revision_sha256, "selection": selection.to_payload(), "definition": definition.to_payload(), "join_key_spec": join_key_spec.to_payload(), "denominators": denominators.to_payload(), "contributors": [r.to_payload() for r in ordered], "missing_members": [m.to_payload() for m in missing]}
        return cls(FINDING_FORMAT, finding_id, title, created_by, parent_revision_sha256, selection, definition, join_key_spec, denominators, ordered, missing, canonical_digest(body))

    def to_payload(self) -> dict[str, Any]:
        return {"format": self.format, "finding_id": self.finding_id, "title": self.title, "created_by": self.created_by, "parent_revision_sha256": self.parent_revision_sha256, "selection": self.selection.to_payload(), "definition": self.definition.to_payload(), "join_key_spec": self.join_key_spec.to_payload(), "denominators": self.denominators.to_payload(), "contributors": [r.to_payload() for r in self.contributors], "missing_members": [m.to_payload() for m in self.missing_members], "revision_sha256": self.revision_sha256}

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> FrozenFinding:
        d = require_keys(payload, required=frozenset({"format", "finding_id", "title", "created_by", "parent_revision_sha256", "selection", "definition", "join_key_spec", "denominators", "contributors", "missing_members", "revision_sha256"}), label="FrozenFinding")
        if d["format"] != FINDING_FORMAT:
            raise CohortRefused(CohortRefusalCode.REVISION_MISMATCH, f"Unsupported finding format {d['format']!r}.")
        claimed = require_sha256(d["revision_sha256"], "revision_sha256")
        if canonical_digest({k: v for k, v in d.items() if k != "revision_sha256"}) != claimed:
            raise CohortRefused(CohortRefusalCode.REVISION_MISMATCH, "Frozen finding digest mismatch.")
        if not isinstance(d["contributors"], list) or not isinstance(d["missing_members"], list):
            raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, "contributors and missing_members must be lists.")
        try:
            spec = JoinKeySpec.from_payload(d["join_key_spec"])
            missing = tuple(JoinKeyRecord.from_payload(item) for item in d["missing_members"])
        except PairedRefused as exc:
            raise _wrap_paired(exc) from exc
        parent = require_sha256(d["parent_revision_sha256"], "parent_revision_sha256") if d["parent_revision_sha256"] is not None else None
        return cls(FINDING_FORMAT, require_nonempty_str(d["finding_id"], "finding_id"), require_nonempty_str(d["title"], "title", max_chars=LIMITS.notice_title_chars), require_nonempty_str(d["created_by"], "created_by"), parent, parse_selection(d["selection"]), AggregationDefinition.from_payload(d["definition"]), spec, Denominators.from_payload(d["denominators"]), tuple(ContributorRecord.from_payload(item) for item in d["contributors"]), missing, claimed)


def save_frozen_finding(path: Path, finding: FrozenFinding) -> str:
    """Persist an immutable frozen finding atomically; conflicting bytes fail closed."""
    target = Path(path)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = canonical_bytes(finding.to_payload()) + b"\n"
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        tmp.write(raw)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp_name = tmp.name
    try:
        try:
            os.link(tmp_name, target)
        except FileExistsError:
            if target.read_bytes() != raw:
                raise CohortRefused(CohortRefusalCode.SNAPSHOT_CONFLICT, f"Frozen finding {target} already holds another revision.") from None
    finally:
        os.unlink(tmp_name)
    return finding.revision_sha256


def load_frozen_finding(path: Path) -> FrozenFinding:
    """Reload and verify a frozen finding after reconnect."""
    try:
        return FrozenFinding.from_payload(json.loads(Path(path).read_bytes()))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        if isinstance(exc, CohortRefused):
            raise
        raise CohortRefused(CohortRefusalCode.INVALID_SCHEMA, f"Could not read frozen finding: {exc}") from exc


def reopen_with_viewer_state(finding: FrozenFinding, viewer: ViewerLocalState) -> dict[str, Any]:
    """Apply viewer-local sort/focus/draft/placement without altering the shared frozen revision."""
    reverse = viewer.sort_direction == "descending"
    rows = list(finding.contributors)
    if viewer.sort_field == "join_key":
        rows.sort(key=lambda r: r.join_key.as_tuple(), reverse=reverse)
    elif viewer.sort_field == "role":
        rows.sort(key=lambda r: (r.role.value, r.join_key.as_tuple()), reverse=reverse)
    else:
        def _val(r: ContributorRecord) -> float | None:
            return r.baseline.value if viewer.sort_field == "baseline" else r.candidate.value if viewer.sort_field == "candidate" else r.delta
        rows.sort(key=lambda r: ((v := _val(r)) is None, 0 if v is None else (-v if reverse else v), r.join_key.as_tuple()))
    return {"finding_revision_sha256": finding.revision_sha256, "viewer_id": viewer.viewer_id, "focus_key": viewer.focus_key, "draft_text": viewer.draft_text, "panel_placement": viewer.panel_placement, "ordered_contributors": tuple(rows)}


@dataclass(frozen=True, slots=True)
class CaseCorrectionDelta:
    join_key: JoinKeyRecord
    prior_role: ContributorRole
    corrected_role: ContributorRole
    prior_delta: float | None
    corrected_delta: float | None
    prior_producer_revision: str
    corrected_producer_revision: str


@dataclass(frozen=True, slots=True)
class CorrectionReplayReport:
    """Result of replaying a source correction against a frozen finding without mutating the original."""

    original_revision_sha256: str
    revised_finding: FrozenFinding
    correction_reason: str
    unchanged_keys: tuple[JoinKeyRecord, ...]
    removed_keys: tuple[JoinKeyRecord, ...]
    added_keys: tuple[JoinKeyRecord, ...]
    value_changed: tuple[CaseCorrectionDelta, ...]
    role_flipped: tuple[CaseCorrectionDelta, ...]


def replay_source_correction(frozen: FrozenFinding, corrected_cohort: AggregateCohort, *, correction_reason: str, scope_to_frozen_keys: bool = True) -> CorrectionReplayReport:
    """Replay a corrected source revision against a frozen finding, keeping original immutable."""
    require_nonempty_str(correction_reason, "correction_reason", max_chars=LIMITS.notice_title_chars)
    if frozen.join_key_spec != corrected_cohort.join_key_spec:
        raise CohortRefused(CohortRefusalCode.JOIN_KEY_MISMATCH, "Corrected cohort join_key_spec differs from frozen finding.")
    prior_map = {r.join_key.as_tuple(): r for r in frozen.contributors}
    corr_full = {r.join_key.as_tuple(): r for r in corrected_cohort.contributors}
    corr_map = {k: v for k, v in corr_full.items() if k in prior_map} if scope_to_frozen_keys else corr_full
    unchanged, removed, added, changed, flipped = [], [], [], [], []
    for k in sorted(set(prior_map) | set(corr_map)):
        before, after = prior_map.get(k), corr_map.get(k)
        if before is None and after is not None:
            added.append(after.join_key)
        elif after is None and before is not None:
            removed.append(before.join_key)
        elif before is not None and after is not None:
            if before.to_payload() == after.to_payload():
                unchanged.append(before.join_key)
            else:
                item = CaseCorrectionDelta(before.join_key, before.role, after.role, before.delta, after.delta, before.producer_revision_sha256, after.producer_revision_sha256)
                changed.append(item)
                if before.role is not after.role:
                    flipped.append(item)
    revised = FrozenFinding.create(finding_id=frozen.finding_id, title=frozen.title, created_by=frozen.created_by, selection=frozen.selection, definition=corrected_cohort.definition, join_key_spec=corrected_cohort.join_key_spec, denominators=corrected_cohort.denominators, contributors=tuple(corr_map[k] for k in sorted(corr_map)), missing_members=corrected_cohort.missing_members, parent_revision_sha256=frozen.revision_sha256)
    return CorrectionReplayReport(frozen.revision_sha256, revised, correction_reason, tuple(unchanged), tuple(removed), tuple(added), tuple(changed), tuple(flipped))
