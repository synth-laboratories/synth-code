"""Matched-row arithmetic and cross-source join evaluation (SYN-6521)."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext
from enum import StrEnum
from fractions import Fraction
from typing import Any

from synth_code.limits import LIMITS

__all__ = [
    "ComparabilityState", "CrossSourceComparisonResult", "CrossSourceRow", "JoinKey",
    "JoinKeyRecord", "JoinKeySpec", "Measurement", "MeasurementState", "PairOutcomeKind",
    "PairedBreakdown", "PairedComparison", "PairedRefused", "SourceRow", "SourceSeries",
    "canonical_bytes", "canonical_digest", "compare_sources_paired", "compare_sources_tradeoff",
    "compute_paired_breakdown", "exact_measurement", "format_exact", "unit_compatibility",
    "validate_join_key",
]

JoinKey = tuple[str, int]
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


class MeasurementState(StrEnum):
    """Distinguish a measured value (including zero) from an unavailable slot."""

    MEASURED = "measured"
    UNAVAILABLE = "unavailable"


class ComparabilityState(StrEnum):
    """Explicit comparability state; incompatible scales never silently drop rows."""

    COMPARABLE = "comparable"
    INCOMPARABLE = "incomparable"


class PairOutcomeKind(StrEnum):
    """Per-pair outcome taxonomy preserving unavailable and unmatched rows."""

    GAIN = "gain"
    LOSS = "loss"
    TIE = "tie"
    COUNTEREXAMPLE = "counterexample"
    INCOMPLETE = "incomplete"
    UNAVAILABLE = "unavailable"
    UNMATCHED = "unmatched"
    INCOMPARABLE = "incomparable"


class PairedRefused(ValueError):
    """Typed boundary refusal for paired and cross-source invariants."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail

    def to_payload(self) -> dict[str, str]:
        return {"code": str(self.code), "detail": self.detail}


def canonical_bytes(value: Any) -> bytes:
    """Serialize deterministically while rejecting NaN/Infinity."""
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise PairedRefused("cohort_invalid_schema", f"Non-canonical JSON payload: {exc}") from exc


def canonical_digest(value: Any) -> str:
    """SHA-256 hex digest of canonical JSON."""
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _req_str(value: object, field: str, max_chars: int = LIMITS.plugin_host_identity_chars_max) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value or len(value) > max_chars:
        raise PairedRefused("cohort_invalid_schema", f"Field {field!r} must be non-empty within {max_chars} chars.")
    return value


def _req_sha(value: object, field: str) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise PairedRefused("cohort_invalid_digest", f"Field {field!r} must be a 64-char lowercase SHA-256 hex digest.")
    return value


def _req_finite(value: object, field: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or abs(value) > 1e308:
        raise PairedRefused("cohort_invalid_schema", f"Field {field!r} must be a finite number.")
    return value


def _sorted_pairs(items: Mapping[str, Any] | Sequence[tuple[str, Any]]) -> tuple[tuple[str, Any], ...]:
    pairs = list(items.items()) if isinstance(items, Mapping) else list(items)
    out: list[tuple[str, Any]] = []
    seen: set[str] = set()
    for pair in pairs:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise PairedRefused("cohort_invalid_schema", "Key-value pairs must have length 2.")
        key = _req_str(pair[0], "pair.key")
        if key in seen:
            raise PairedRefused("cohort_invalid_schema", f"Duplicate key {key!r}.")
        seen.add(key)
        canonical_bytes(pair[1])
        out.append((key, pair[1]))
    out.sort(key=lambda item: item[0])
    return tuple(out)


def _measurement(value):
    if type(value) not in (int, float) or not abs(value) <= 1e308:
        return None
    # Treat the producer's JSON decimals as exact when testing the threshold.
    return Fraction(str(value))


def _display(value, *, signed=False, mean=False):
    # Inputs span JSON's finite numeric range. Keep exact row/threshold precision;
    # a value just past the limit must look different from one at the limit.
    with localcontext() as ctx:
        ctx.prec = 660
        magnitude = abs(Decimal(value.numerator) / Decimal(value.denominator))
        if magnitude and (magnitude < Decimal("0.01") or magnitude >= Decimal("1e9")):
            magnitude = format(magnitude.normalize(), ".5g" if mean else "g")
        else:
            magnitude = format(magnitude, ".2f" if mean else "f")
            if "." in magnitude:
                magnitude = magnitude.rstrip("0").rstrip(".")
    sign = "−" if value < 0 else "+" if signed and value > 0 else ""
    return sign + magnitude


def _unit_key(label):
    """Identify equal numeric scales without case-folding case-sensitive symbols."""
    if not isinstance(label, str) or not label.strip():
        return None
    unit = label.strip()
    words = unit.casefold()
    if unit == "%" or words in {"percent", "percentage", "pp", "percentage point", "percentage points"}:
        return "pp"
    if unit == "ms" or words in {"millisecond", "milliseconds"}:
        return "ms"
    return unit


def _unit_error(units, left, right, expected):
    if units is None and not expected:
        return None  # Unitless comparison with no declared producer units.
    declared = units if isinstance(units, Mapping) else {}
    baseline = _unit_key(declared.get(left))
    candidate = _unit_key(declared.get(right))
    if baseline is None or candidate is None:
        return "units unknown"
    if baseline != candidate:
        return "units differ"
    if expected and baseline != _unit_key(expected):
        return "rule unit differs"
    return None


def validate_join_key(entity_id: object, replicate_index: object) -> JoinKey:
    """Validate canonical cross-source join key `(world_id/case_id, replicate_index)`."""
    if not isinstance(entity_id, str) or not entity_id.strip() or "\0" in entity_id:
        raise ValueError("Join key entity_id must be a non-empty string without NUL bytes")
    if type(replicate_index) is not int or replicate_index < 0:
        raise ValueError("Join key replicate_index must be a non-negative integer")
    return (entity_id, replicate_index)


def exact_measurement(value: object) -> Fraction | None:
    """Parse a finite JSON int/float into an exact Fraction; reject bools, NaN, inf."""
    return _measurement(value)


def format_exact(value: Fraction, *, signed: bool = False, mean: bool = False) -> str:
    """Format an exact Fraction preserving distinct magnitudes near thresholds."""
    return _display(value, signed=signed, mean=mean)


def unit_compatibility(left_unit: object, right_unit: object, expected_unit: str = "") -> str | None:
    """Return None when units are compatible, otherwise an explicit incompatibility label."""
    return _unit_error({"left": left_unit, "right": right_unit}, "left", "right", expected_unit)


@dataclass(frozen=True, slots=True)
class Measurement:
    """Explicit measurement keeping measured zero distinct from unavailable."""

    state: MeasurementState
    value: float | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.state is MeasurementState.MEASURED:
            _req_finite(self.value, "measurement.value")
            if self.reason is not None:
                raise PairedRefused("cohort_invalid_schema", "Measured values cannot carry a reason.")
        elif self.state is MeasurementState.UNAVAILABLE:
            if self.value is not None:
                raise PairedRefused("cohort_invalid_schema", "Unavailable measurement must have value=None.")
            _req_str(self.reason, "measurement.reason")
        else:
            raise PairedRefused("cohort_invalid_schema", f"Unknown measurement state {self.state!r}.")

    @classmethod
    def measured(cls, value: float) -> Measurement:
        return cls(state=MeasurementState.MEASURED, value=value, reason=None)

    @classmethod
    def unavailable(cls, reason: str) -> Measurement:
        return cls(state=MeasurementState.UNAVAILABLE, value=None, reason=reason)

    @property
    def is_measured(self) -> bool:
        return self.state is MeasurementState.MEASURED

    @property
    def is_measured_zero(self) -> bool:
        return self.state is MeasurementState.MEASURED and self.value == 0

    def as_fraction(self) -> Fraction | None:
        return _measurement(self.value) if self.state is MeasurementState.MEASURED else None

    def to_payload(self) -> dict[str, Any]:
        return {"state": self.state.value, "value": self.value, "reason": self.reason}

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> Measurement:
        if not isinstance(payload, Mapping) or set(payload) != {"state", "value", "reason"}:
            raise PairedRefused("cohort_unknown_fields", "Measurement requires exact keys state, value, reason.")
        try:
            state = MeasurementState(payload["state"])
        except ValueError as exc:
            raise PairedRefused("cohort_invalid_schema", f"Invalid measurement state {payload['state']!r}.") from exc
        return cls(state=state, value=payload["value"], reason=payload["reason"])


@dataclass(frozen=True, slots=True)
class JoinKeySpec:
    """Declares the two-column cross-source join key `(world_id/case_id, replicate_index)`."""

    entity_field: str
    replicate_field: str = "replicate_index"

    def __post_init__(self) -> None:
        _req_str(self.entity_field, "join_key_spec.entity_field")
        _req_str(self.replicate_field, "join_key_spec.replicate_field")
        if self.entity_field == self.replicate_field:
            raise PairedRefused("cohort_invalid_join_key", "Join key fields must be distinct.")

    def to_payload(self) -> dict[str, str]:
        return {"entity_field": self.entity_field, "replicate_field": self.replicate_field}

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> JoinKeySpec:
        if not isinstance(payload, Mapping) or set(payload) != {"entity_field", "replicate_field"}:
            raise PairedRefused("cohort_unknown_fields", "JoinKeySpec requires entity_field and replicate_field.")
        return cls(entity_field=payload["entity_field"], replicate_field=payload["replicate_field"])


@dataclass(frozen=True, slots=True)
class JoinKeyRecord:
    """Canonical member identity `(entity_id, replicate_index)`."""

    entity_id: str
    replicate_index: int = 0

    def __post_init__(self) -> None:
        try:
            validate_join_key(self.entity_id, self.replicate_index)
        except ValueError as exc:
            raise PairedRefused("cohort_invalid_join_key", str(exc)) from exc
        if len(self.entity_id) > LIMITS.plugin_host_identity_chars_max:
            raise PairedRefused("cohort_invalid_join_key", "entity_id exceeds max length.")

    def as_tuple(self) -> JoinKey:
        return (self.entity_id, self.replicate_index)

    def label(self) -> str:
        return f"{self.entity_id}#r{self.replicate_index}"

    def to_payload(self) -> dict[str, Any]:
        return {"entity_id": self.entity_id, "replicate_index": self.replicate_index}

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> JoinKeyRecord:
        if not isinstance(payload, Mapping) or set(payload) != {"entity_id", "replicate_index"}:
            raise PairedRefused("cohort_unknown_fields", "JoinKeyRecord requires entity_id and replicate_index.")
        return cls(entity_id=payload["entity_id"], replicate_index=payload["replicate_index"])


@dataclass(frozen=True, slots=True)
class PairedBreakdown:
    """Exact denominator and gain/loss breakdown for a paired comparison."""

    comparability: ComparabilityState
    incomparable_reason: str | None
    total: int
    included: int
    excluded: int
    unavailable: int
    unmatched: int
    measured_zeros_baseline: int
    measured_zeros_candidate: int
    gains: int
    losses: int
    ties: int
    breaches: int
    mean_baseline: Fraction | None
    mean_candidate: Fraction | None
    mean_delta: Fraction | None
    unit: str | None
    max_drop: Fraction | None = None

    def __post_init__(self) -> None:
        if min(self.total, self.included, self.excluded, self.unavailable, self.unmatched) < 0:
            raise ValueError("PairedBreakdown counts must be non-negative")
        if self.included + self.excluded + self.unavailable != self.total:
            raise ValueError("included + excluded + unavailable must equal total")
        if self.comparability is ComparabilityState.INCOMPARABLE and not self.incomparable_reason:
            raise ValueError("Incomparable breakdown requires a reason")
        if self.included == 0 and any(m is not None for m in (self.mean_baseline, self.mean_candidate, self.mean_delta)):
            raise ValueError("Empty measured set cannot synthesize mean values")

    def render_lines(self) -> tuple[tuple[str, bool], ...]:
        """Render concise, label-only summary lines for terminal views."""
        if self.comparability is ComparabilityState.INCOMPARABLE:
            return ((f"Incomparable · {self.incomparable_reason}", True),)
        suffix = f" {self.unit}" if self.unit else ""
        cov = f"Paired · {self.included}/{self.total} included · {self.excluded} excluded · {self.unavailable} unavailable"
        if self.included == 0:
            return ((cov, self.included != self.total), ("Mean delta · unavailable", True))
        assert self.mean_baseline is not None and self.mean_candidate is not None and self.mean_delta is not None
        means = (
            f"{_display(self.mean_baseline, mean=True)} → {_display(self.mean_candidate, mean=True)}"
            f" · Δ {_display(self.mean_delta, signed=True, mean=True)}{suffix}"
        )
        counts = f"+{self.gains} gain · −{self.losses} loss · {self.ties} tie"
        if self.breaches:
            counts += f" · {self.breaches} breach"
        return ((cov, self.included != self.total), (means, False), (counts, bool(self.breaches)))


def _make_breakdown(
    pairs: Sequence[tuple[Fraction, Fraction]],
    *,
    total: int,
    excluded: int,
    unmatched: int,
    limit: Fraction,
    unit: str | None,
    unit_err: str | None,
) -> PairedBreakdown:
    if unit_err is not None:
        avail = total - excluded
        return PairedBreakdown(
            ComparabilityState.INCOMPARABLE, unit_err, total, 0, excluded, avail,
            min(unmatched, max(0, avail)), 0, 0, 0, 0, 0, 0, None, None, None, None, limit,
        )
    inc = len(pairs)
    unav = total - excluded - inc
    ml = sum((left for left, _ in pairs), Fraction(0)) / inc if inc else None
    mr = sum((right for _, right in pairs), Fraction(0)) / inc if inc else None
    return PairedBreakdown(
        ComparabilityState.COMPARABLE, None, total, inc, excluded, unav, unmatched,
        sum(1 for left, _ in pairs if left == 0),
        sum(1 for _, right in pairs if right == 0),
        sum(1 for left, right in pairs if right > left),
        sum(1 for left, right in pairs if right < left),
        sum(1 for left, right in pairs if right == left),
        sum(1 for left, right in pairs if right - left < -limit),
        ml, mr, (mr - ml) if (ml is not None and mr is not None) else None, unit or None, limit,
    )


def compute_paired_breakdown(
    rows: Iterable[tuple[object, Mapping[str, Any]]],
    *,
    baseline_field: str,
    candidate_field: str,
    total: int,
    units: Mapping[str, Any] | None,
    max_drop: float | Fraction = 0,
    expected_unit: str = "",
    excluded_count: int = 0,
    unmatched_count: int = 0,
) -> PairedBreakdown:
    """Compute exact denominators and gain/loss/tie counts without coercing missing to zero."""
    if any(type(n) is not int or n < 0 for n in (total, excluded_count, unmatched_count)):
        raise ValueError("Counts must be non-negative integers")
    limit = max_drop if isinstance(max_drop, Fraction) else Fraction(str(max_drop))
    if limit < 0:
        raise ValueError("max_drop must be non-negative")
    unit = "pp" if expected_unit.strip().casefold() in {"percentage point", "percentage points"} else expected_unit.strip()
    err = _unit_error(units, baseline_field, candidate_field, unit)
    if err is not None:
        return _make_breakdown((), total=total, excluded=excluded_count, unmatched=unmatched_count, limit=limit, unit=None, unit_err=err)
    if not unit and isinstance(units, Mapping):
        unit = _unit_key(units.get(baseline_field)) or ""
    pairs: list[tuple[Fraction, Fraction]] = []
    seen = 0
    for _, row in rows:
        seen += 1
        left, right = _measurement(row.get(baseline_field)), _measurement(row.get(candidate_field))
        if left is not None and right is not None:
            pairs.append((left, right))
    excl = max(excluded_count, total - seen - unmatched_count)
    if total - excl - len(pairs) < unmatched_count:
        excl = max(0, total - len(pairs) - unmatched_count)
    return _make_breakdown(pairs, total=total, excluded=excl, unmatched=unmatched_count, limit=limit, unit=unit, unit_err=None)


class PairedComparison:
    def __init__(self, spec, rows, total, units):
        self.limit = Fraction(str(spec["max_drop"]))
        unit = spec.get("unit", "")
        if unit.casefold() in {"percentage point", "percentage points"}:
            unit = "pp"
        self.unit = unit
        self.suffix = f" {unit}" if unit else ""
        left, right = spec["baseline"], spec["candidate"]
        self.unit_error = _unit_error(units, left, right, unit)
        self.total = total
        self._row_count = 0
        self.pairs = {}
        for key, row in rows:
            self._row_count += 1
            if self.unit_error is None:
                baseline = _measurement(row.get(left))
                candidate = _measurement(row.get(right))
                if baseline is not None and candidate is not None:
                    self.pairs[key] = (baseline, candidate)

    def breakdown(self) -> PairedBreakdown:
        return _make_breakdown(
            list(self.pairs.values()),
            total=self.total, excluded=max(0, self.total - self._row_count), unmatched=0,
            limit=self.limit, unit=self.unit, unit_err=self.unit_error,
        )

    def change(self, key):
        if key not in self.pairs:
            return "Δ unavailable", False
        baseline, candidate = self.pairs[key]
        delta = candidate - baseline
        breach = delta < -self.limit
        return f"Δ {_display(delta, signed=True)}{self.suffix}" + (" · BREACH" if breach else ""), breach

    def summary(self):
        if self.unit_error:
            yield f"Paired comparison unavailable · {self.unit_error}", True
            return
        count = len(self.pairs)
        yield f"Paired mean · {count}/{self.total} measured", count != self.total
        if count:
            before = sum(left for left, _ in self.pairs.values()) / count
            after = sum(right for _, right in self.pairs.values()) / count
            yield f"{_display(before, mean=True)} → {_display(after, mean=True)} · Δ {_display(after - before, signed=True, mean=True)}{self.suffix}", False
            breaches = sum(right - left < -self.limit for left, right in self.pairs.values())
            label = "breach" if breaches == 1 else "breaches"
            verdict = "Hold · " if breaches else ""
            yield f"{verdict}{breaches} {label} · loss > {_display(self.limit)}{self.suffix}", bool(breaches)


@dataclass(frozen=True, slots=True)
class SourceRow:
    """One producer observation indexed by canonical `(entity_id, replicate_index)`."""

    join_key: JoinKeyRecord
    measurement: Measurement
    producer_record_id: str
    producer_revision_sha256: str
    complete: bool = True
    incomplete_reason: str | None = None

    def __post_init__(self) -> None:
        _req_str(self.producer_record_id, "source_row.producer_record_id")
        _req_sha(self.producer_revision_sha256, "source_row.producer_revision_sha256")
        if type(self.complete) is not bool:
            raise PairedRefused("cohort_invalid_schema", "source_row.complete must be boolean.")
        if not self.complete:
            _req_str(self.incomplete_reason, "source_row.incomplete_reason")


@dataclass(frozen=True, slots=True)
class SourceSeries:
    """One source's revision-pinned series with explicit unit and evaluator conditions."""

    source_id: str
    source_revision_sha256: str
    metric: str
    unit: str
    join_key_spec: JoinKeySpec
    evaluator_id: str
    evaluator_sha256: str
    rows: tuple[SourceRow, ...]
    evaluator_conditions: tuple[tuple[str, Any], ...] = ()

    def __post_init__(self) -> None:
        for name, val in (("source_id", self.source_id), ("metric", self.metric), ("unit", self.unit), ("evaluator_id", self.evaluator_id)):
            _req_str(val, name)
        _req_sha(self.source_revision_sha256, "source_revision_sha256")
        _req_sha(self.evaluator_sha256, "evaluator_sha256")
        if len(self.rows) > LIMITS.freeze_case_ids_max:
            raise PairedRefused("cohort_limit_exceeded", "Source series exceeds freeze_case_ids_max.")
        keys = [row.join_key.as_tuple() for row in self.rows]
        if len(set(keys)) != len(keys):
            raise PairedRefused("cohort_duplicate_join_key", f"Source {self.source_id!r} has duplicate join keys.")
        object.__setattr__(self, "evaluator_conditions", _sorted_pairs(self.evaluator_conditions))

    def index(self) -> dict[JoinKey, SourceRow]:
        return {row.join_key.as_tuple(): row for row in self.rows}


@dataclass(frozen=True, slots=True)
class CrossSourceRow:
    join_key: JoinKeyRecord
    status: str  # "included" | "excluded" | "unavailable"
    role: PairOutcomeKind
    left: Measurement
    right: Measurement
    delta: float | None = None
    left_delta: float | None = None
    right_delta: float | None = None
    left_record_id: str | None = None
    right_record_id: str | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class CrossSourceComparisonResult:
    comparability: ComparabilityState
    incomparable_code: str | None
    incomparable_reason: str | None
    mode: str
    join_key_spec: JoinKeySpec
    left_source_id: str
    left_revision_sha256: str
    left_metric: str
    left_unit: str
    right_source_id: str
    right_revision_sha256: str
    right_metric: str
    right_unit: str
    evaluator_id: str
    evaluator_sha256: str
    total: int
    included: int
    excluded: int
    unavailable: int
    unmatched: int
    rows: tuple[CrossSourceRow, ...]
    breakdown_counts: dict[str, int]
    revision_sha256: str

    def to_view_payload(self) -> dict[str, Any]:
        return {
            "comparability": self.comparability.value,
            "incomparable_reason": self.incomparable_reason,
            "mode": self.mode,
            "join_key": self.join_key_spec.to_payload(),
            "left": {"source_id": self.left_source_id, "revision_sha256": self.left_revision_sha256, "metric": self.left_metric, "unit": self.left_unit},
            "right": {"source_id": self.right_source_id, "revision_sha256": self.right_revision_sha256, "metric": self.right_metric, "unit": self.right_unit},
            "denominators": {"total": self.total, "included": self.included, "excluded": self.excluded, "unavailable": self.unavailable, "paired": self.included, "missing": self.unmatched},
            "breakdown_counts": dict(self.breakdown_counts),
            "rows": [
                {"key": r.join_key.label(), "status": r.status, "role": r.role.value, "left": r.left.to_payload(), "right": r.right.to_payload(), "delta": r.delta, "reason": r.reason}
                for r in self.rows
            ],
        }


def _incomparable(left: SourceSeries, right: SourceSeries, mode: str, code: str, reason: str, fail: bool) -> CrossSourceComparisonResult:
    if fail:
        raise PairedRefused(code, reason)
    n = len(set(left.index()) | set(right.index()))
    rev = canonical_digest({"mode": mode, "code": code, "reason": reason, "l": left.source_revision_sha256, "r": right.source_revision_sha256})
    return CrossSourceComparisonResult(
        ComparabilityState.INCOMPARABLE, code, reason, mode, left.join_key_spec,
        left.source_id, left.source_revision_sha256, left.metric, left.unit,
        right.source_id, right.source_revision_sha256, right.metric, right.unit,
        left.evaluator_id, left.evaluator_sha256, n, 0, 0, n, 0, (), {"incomparable": n}, rev,
    )


def _check_alignment(a: SourceSeries, b: SourceSeries) -> tuple[str, str] | None:
    if a.join_key_spec != b.join_key_spec:
        return ("cohort_join_key_mismatch", f"Join key mismatch: {a.join_key_spec.to_payload()} != {b.join_key_spec.to_payload()}.")
    if a.evaluator_id != b.evaluator_id or a.evaluator_sha256 != b.evaluator_sha256 or a.evaluator_conditions != b.evaluator_conditions:
        return ("cohort_evaluator_incomparable", "Evaluator identity, digest, or conditions differ between sources.")
    return None


def compare_sources_paired(
    baseline: SourceSeries,
    candidate: SourceSeries,
    *,
    expected_unit: str = "",
    gain_threshold: float = 0.0,
    raise_on_incomparable: bool = False,
) -> CrossSourceComparisonResult:
    """Join baseline and candidate series on `(world_id/case_id, replicate_index)` failing closed on mismatches."""
    if (err := _check_alignment(baseline, candidate)) is not None:
        return _incomparable(baseline, candidate, "paired_delta", err[0], err[1], raise_on_incomparable)
    if (uerr := unit_compatibility(baseline.unit, candidate.unit, expected_unit)) is not None:
        return _incomparable(baseline, candidate, "paired_delta", "cohort_unit_incomparable", f"{uerr} ({baseline.unit!r} vs {candidate.unit!r})", raise_on_incomparable)
    thresh = Fraction(str(_req_finite(gain_threshold, "gain_threshold")))
    if thresh < 0:
        raise PairedRefused("cohort_invalid_bounds", "gain_threshold must be non-negative.")
    lmap, rmap = baseline.index(), candidate.index()
    rows: list[CrossSourceRow] = []
    counts = {"gains": 0, "losses": 0, "ties": 0, "incomplete": 0, "unmatched": 0, "unavailable": 0, "baseline_measured_zeros": 0, "candidate_measured_zeros": 0}
    inc = excl = unav = unm = 0
    for key in sorted(set(lmap) | set(rmap)):
        jk, lr, rr = JoinKeyRecord(key[0], key[1]), lmap.get(key), rmap.get(key)
        if lr is None or rr is None:
            unav += 1
            unm += 1
            counts["unmatched"] += 1
            counts["unavailable"] += 1
            rows.append(CrossSourceRow(
                jk, "unavailable", PairOutcomeKind.UNMATCHED,
                lr.measurement if lr else Measurement.unavailable("unmatched_seed"),
                rr.measurement if rr else Measurement.unavailable("unmatched_seed"),
                left_record_id=lr.producer_record_id if lr else None,
                right_record_id=rr.producer_record_id if rr else None,
                reason="missing_baseline" if lr is None else "missing_candidate",
            ))
        elif not lr.complete or not rr.complete:
            excl += 1
            counts["incomplete"] += 1
            rows.append(CrossSourceRow(
                jk, "excluded", PairOutcomeKind.INCOMPLETE, lr.measurement, rr.measurement,
                left_record_id=lr.producer_record_id, right_record_id=rr.producer_record_id,
                reason=lr.incomplete_reason if not lr.complete else rr.incomplete_reason,
            ))
        elif (lf := lr.measurement.as_fraction()) is None or (rf := rr.measurement.as_fraction()) is None:
            unav += 1
            counts["unavailable"] += 1
            rows.append(CrossSourceRow(
                jk, "unavailable", PairOutcomeKind.UNAVAILABLE, lr.measurement, rr.measurement,
                left_record_id=lr.producer_record_id, right_record_id=rr.producer_record_id,
                reason=lr.measurement.reason or rr.measurement.reason,
            ))
        else:
            inc += 1
            counts["baseline_measured_zeros"] += int(lf == 0)
            counts["candidate_measured_zeros"] += int(rf == 0)
            diff = rf - lf
            role = PairOutcomeKind.GAIN if diff > thresh else PairOutcomeKind.LOSS if diff < -thresh else PairOutcomeKind.TIE
            counts["gains" if role is PairOutcomeKind.GAIN else "losses" if role is PairOutcomeKind.LOSS else "ties"] += 1
            rows.append(CrossSourceRow(jk, "included", role, lr.measurement, rr.measurement, delta=float(diff), left_record_id=lr.producer_record_id, right_record_id=rr.producer_record_id))
    rev = canonical_digest({"m": "paired_delta", "l": baseline.source_revision_sha256, "r": candidate.source_revision_sha256, "c": counts, "k": [(x.join_key.as_tuple(), x.status, x.delta) for x in rows]})
    return CrossSourceComparisonResult(
        ComparabilityState.COMPARABLE, None, None, "paired_delta", baseline.join_key_spec,
        baseline.source_id, baseline.source_revision_sha256, baseline.metric, baseline.unit,
        candidate.source_id, candidate.source_revision_sha256, candidate.metric, candidate.unit,
        baseline.evaluator_id, baseline.evaluator_sha256, len(rows), inc, excl, unav, unm, tuple(rows), counts, rev,
    )


def compare_sources_tradeoff(
    primary: SourceSeries,
    secondary: SourceSeries,
    *,
    primary_baseline: SourceSeries | None = None,
    secondary_baseline: SourceSeries | None = None,
    raise_on_incomparable: bool = False,
) -> CrossSourceComparisonResult:
    """Compare two distinct metrics (e.g. Craftax reward vs iron) on the same join key without mixing units."""
    if (primary_baseline is None) != (secondary_baseline is None):
        return _incomparable(primary, secondary, "tradeoff", "cohort_invalid_schema", "Supply both baselines or neither.", raise_on_incomparable)
    pairs_to_check = [(primary, secondary)]
    if primary_baseline is not None and secondary_baseline is not None:
        pairs_to_check.extend([(primary_baseline, primary), (secondary_baseline, secondary)])
    for a, b in pairs_to_check:
        if (err := _check_alignment(a, b)) is not None:
            return _incomparable(primary, secondary, "tradeoff", err[0], err[1], raise_on_incomparable)
    if primary_baseline is not None and secondary_baseline is not None:
        for base, cand, tag in ((primary_baseline, primary, "primary"), (secondary_baseline, secondary, "secondary")):
            if (uerr := unit_compatibility(base.unit, cand.unit)) is not None:
                return _incomparable(primary, secondary, "tradeoff", "cohort_unit_incomparable", f"{tag} {uerr}", raise_on_incomparable)
    pmap, smap = primary.index(), secondary.index()
    pbmap = primary_baseline.index() if primary_baseline else {}
    sbmap = secondary_baseline.index() if secondary_baseline else {}
    counts = {"both_measured": 0, "incomplete": 0, "unmatched": 0, "unavailable": 0, "primary_measured_zeros": 0, "secondary_measured_zeros": 0, "both_gain": 0, "both_loss": 0, "primary_up_secondary_down": 0, "primary_up_secondary_flat": 0, "primary_down_secondary_up": 0}
    rows: list[CrossSourceRow] = []
    inc = excl = unav = unm = 0
    for key in sorted(set(pmap) | set(smap) | set(pbmap) | set(sbmap)):
        jk, pr, sr = JoinKeyRecord(key[0], key[1]), pmap.get(key), smap.get(key)
        pbr, sbr = (pbmap.get(key), sbmap.get(key)) if primary_baseline else (None, None)
        group = (pr, sr) if primary_baseline is None else (pr, sr, pbr, sbr)
        if any(item is None for item in group):
            unav += 1
            unm += 1
            counts["unmatched"] += 1
            counts["unavailable"] += 1
            rows.append(CrossSourceRow(
                jk, "unavailable", PairOutcomeKind.UNMATCHED,
                pr.measurement if pr else Measurement.unavailable("unmatched_seed"),
                sr.measurement if sr else Measurement.unavailable("unmatched_seed"),
                left_record_id=pr.producer_record_id if pr else None, right_record_id=sr.producer_record_id if sr else None, reason="unmatched_seed",
            ))
            continue
        assert pr is not None and sr is not None
        bad = next((item for item in group if item is not None and not item.complete), None)
        if bad is not None:
            excl += 1
            counts["incomplete"] += 1
            rows.append(CrossSourceRow(jk, "excluded", PairOutcomeKind.INCOMPLETE, pr.measurement, sr.measurement, left_record_id=pr.producer_record_id, right_record_id=sr.producer_record_id, reason=bad.incomplete_reason))
            continue
        pf, sf = pr.measurement.as_fraction(), sr.measurement.as_fraction()
        pbf = pbr.measurement.as_fraction() if pbr else None
        sbf = sbr.measurement.as_fraction() if sbr else None
        if pf is None or sf is None or (primary_baseline is not None and (pbf is None or sbf is None)):
            unav += 1
            counts["unavailable"] += 1
            rows.append(CrossSourceRow(jk, "unavailable", PairOutcomeKind.UNAVAILABLE, pr.measurement, sr.measurement, left_record_id=pr.producer_record_id, right_record_id=sr.producer_record_id, reason=pr.measurement.reason or sr.measurement.reason or "baseline_unavailable"))
            continue
        inc += 1
        counts["both_measured"] += 1
        counts["primary_measured_zeros"] += int(pf == 0)
        counts["secondary_measured_zeros"] += int(sf == 0)
        ld = float(pf - pbf) if pbf is not None else None
        rd = float(sf - sbf) if sbf is not None else None
        role = PairOutcomeKind.TIE
        if ld is not None and rd is not None:
            if ld > 0 and rd > 0:
                counts["both_gain"] += 1
                role = PairOutcomeKind.GAIN
            elif ld < 0 and rd < 0:
                counts["both_loss"] += 1
                role = PairOutcomeKind.LOSS
            elif ld > 0 and rd < 0:
                counts["primary_up_secondary_down"] += 1
                role = PairOutcomeKind.COUNTEREXAMPLE
            elif ld > 0 and rd == 0:
                counts["primary_up_secondary_flat"] += 1
                role = PairOutcomeKind.COUNTEREXAMPLE
            elif ld < 0 and rd > 0:
                counts["primary_down_secondary_up"] += 1
                role = PairOutcomeKind.COUNTEREXAMPLE
        elif pf > 0 and sf == 0:
            counts["primary_up_secondary_flat"] += 1
            role = PairOutcomeKind.COUNTEREXAMPLE
        rows.append(CrossSourceRow(jk, "included", role, pr.measurement, sr.measurement, left_delta=ld, right_delta=rd, left_record_id=pr.producer_record_id, right_record_id=sr.producer_record_id))
    rev = canonical_digest({"m": "tradeoff", "l": primary.source_revision_sha256, "r": secondary.source_revision_sha256, "c": counts, "k": [(x.join_key.as_tuple(), x.status, x.left_delta, x.right_delta) for x in rows]})
    return CrossSourceComparisonResult(
        ComparabilityState.COMPARABLE, None, None, "tradeoff", primary.join_key_spec,
        primary.source_id, primary.source_revision_sha256, primary.metric, primary.unit,
        secondary.source_id, secondary.source_revision_sha256, secondary.metric, secondary.unit,
        primary.evaluator_id, primary.evaluator_sha256, len(rows), inc, excl, unav, unm, tuple(rows), counts, rev,
    )
