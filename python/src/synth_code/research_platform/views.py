"""Declarative shared evidence views across Desktop, TUI, Rex, Glyph, and Pill.

Implements SUB-597 and SUB-638:
- Separates data acquisition (`DataSourceBinding`, `SourceCursorUpdate`) from
  presentation (`EvidenceViewSpec`, five deterministic surface projectors).
- Binds every update to `(session_id, trial_id, source_cursor, measured_at)` with
  explicit freshness/lifecycle states (`waiting`, `live`, `stalled`, `stale`,
  `partial`, `final`, `failed`).
- Preserves missing measurements (`Unavailable(reason)`) without ever coercing
  them to `0`.
- Prevents stale or disconnected feeds from ever being labeled current or
  triggering positive alerts, preserves selections across session switches and
  reconnects, avoids duplicate panels, and cleans up subscriptions on close or
  disable.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final

from synth_code.cells import sanitize_text

from ._view_projectors import (
    DESKTOP_VIEW_SCHEMA,
    GLYPH_VIEW_SCHEMA,
    PILL_VIEW_SCHEMA,
    REX_RESPONSIVE_WIDTHS,
    PillAction,
    ProjectedSurfaces,
    SurfaceParityError,
    TuiRenderedView,
    TuiRow,
    project_all_surfaces,
    project_desktop_payload,
    project_glyph_spec,
    project_pill_summary,
    project_plain_text,
    project_tui_rex,
    verify_surface_parity,
)

__all__ = (
    "DESKTOP_VIEW_SCHEMA",
    "GLYPH_VIEW_SCHEMA",
    "PILL_VIEW_SCHEMA",
    "REX_RESPONSIVE_WIDTHS",
    "ChartKind",
    "DataSourceBinding",
    "EvidenceRow",
    "EvidenceViewError",
    "EvidenceViewKind",
    "EvidenceViewRegistry",
    "EvidenceViewSnapshot",
    "EvidenceViewSpec",
    "MeasurementValue",
    "MetricKind",
    "PillAction",
    "ProjectedSurfaces",
    "SourceCursorUpdate",
    "SurfaceParityError",
    "TuiRenderedView",
    "TuiRow",
    "ViewFreshness",
    "ViewMetricColumn",
    "declare_achievements_view",
    "declare_survival_view",
    "project_all_surfaces",
    "project_desktop_payload",
    "project_glyph_spec",
    "project_pill_summary",
    "project_plain_text",
    "project_tui_rex",
    "verify_surface_parity",
)

_EPHEMERAL_ID_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:\d+|row[:#_-]?\d+|\(\s*\d+\s*,\s*\d+\s*\))$",
    re.IGNORECASE,
)
_CONTROL_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class ViewFreshness(StrEnum):
    """Explicit lifecycle and freshness state for an evidence view."""

    WAITING = "waiting"
    LIVE = "live"
    STALLED = "stalled"
    STALE = "stale"
    PARTIAL = "partial"
    FINAL = "final"
    FAILED = "failed"


class EvidenceViewKind(StrEnum):
    """Declarative domain category for an evidence view."""

    SURVIVAL = "survival"
    ACHIEVEMENTS = "achievements"
    COMPARISON = "comparison"
    CUSTOM = "custom"


class ChartKind(StrEnum):
    """Primary visual representation requested for Glyph and Desktop charts."""

    BAR = "bar"
    LINE = "line"
    PAIRED_DELTA = "paired_delta"
    TABLE = "table"


class MetricKind(StrEnum):
    """Semantic metric formatting kind."""

    SCALAR = "scalar"
    BAR = "bar"
    DELTA = "delta"
    COUNT = "count"


class EvidenceViewError(ValueError):
    """Typed boundary error raised on invalid specs, cursors, or subscriptions."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def _clean_text(value: object, field_name: str, *, allow_empty: bool = False) -> str:
    if type(value) is not str:
        raise EvidenceViewError(
            f"invalid_{field_name}",
            f"{field_name} must be a string (got {type(value).__name__}).",
        )
    cleaned = _CONTROL_CHAR_RE.sub("", sanitize_text(value)).strip()
    if not allow_empty and not cleaned:
        raise EvidenceViewError(f"empty_{field_name}", f"{field_name} must be non-empty.")
    return cleaned


def _require_semantic_id(value: object, field_name: str, *, reject_ephemeral: bool = True) -> str:
    cleaned = _clean_text(value, field_name)
    if any(ch.isspace() for ch in cleaned):
        raise EvidenceViewError(f"invalid_{field_name}", f"{field_name} must not contain whitespace.")
    if reject_ephemeral and _EPHEMERAL_ID_RE.fullmatch(cleaned):
        raise EvidenceViewError(
            f"ephemeral_{field_name}",
            f"{field_name} must be a stable semantic ID, not an ephemeral row index ({cleaned!r}).",
        )
    return cleaned


def _require_finite(value: object, field_name: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise EvidenceViewError(
            f"invalid_{field_name}", f"{field_name} must be a finite number (got {value!r})."
        )
    return float(value)


@dataclass(frozen=True, slots=True)
class MeasurementValue:
    """Measured scalar or explicit unavailable state — missing is never coerced to 0."""

    value: float | None
    unit: str
    unavailable_reason: str | None = None
    precision: int = 2

    def __post_init__(self) -> None:
        unit = _clean_text(self.unit, "unit")
        if type(self.precision) is not int or not (0 <= self.precision <= 6):
            raise EvidenceViewError("invalid_precision", "precision must be an int in [0, 6].")
        if self.value is None:
            object.__setattr__(self, "unavailable_reason", _clean_text(self.unavailable_reason, "unavailable_reason"))
        else:
            numeric = _require_finite(self.value, "measurement.value")
            if self.unavailable_reason is not None:
                raise EvidenceViewError(
                    "contradictory_measurement", "measured value cannot also carry unavailable_reason."
                )
            object.__setattr__(self, "value", numeric)
        object.__setattr__(self, "unit", unit)

    @classmethod
    def measured(cls, value: float, *, unit: str, precision: int = 2) -> MeasurementValue:
        return cls(value=value, unit=unit, precision=precision)

    @classmethod
    def unavailable(cls, reason: str, *, unit: str, precision: int = 2) -> MeasurementValue:
        return cls(value=None, unit=unit, unavailable_reason=reason, precision=precision)

    @property
    def is_available(self) -> bool:
        return self.value is not None

    def format_value(self, *, signed: bool = False) -> str:
        if self.value is None:
            return f"N/A({self.unavailable_reason})"
        sign = "+" if signed and self.value > 0 else ""
        if self.precision == 0:
            return f"{sign}{int(round(self.value))}"
        return f"{sign}{self.value:.{self.precision}f}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "unit": self.unit,
            "available": self.is_available,
            "unavailable_reason": self.unavailable_reason,
            "precision": self.precision,
        }


@dataclass(frozen=True, slots=True)
class DataSourceBinding:
    """Data acquisition contract kept strictly separate from presentation specs."""

    source_id: str
    schema_version: str
    dialect: str
    session_id: str
    trial_id: str
    comparison_id: str
    stale_after_seconds: float = 30.0
    required_fields: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for attr in ("source_id", "session_id", "trial_id", "comparison_id"):
            object.__setattr__(self, attr, _require_semantic_id(getattr(self, attr), attr, reject_ephemeral=False))
        object.__setattr__(self, "schema_version", _clean_text(self.schema_version, "schema_version"))
        object.__setattr__(self, "dialect", _clean_text(self.dialect, "dialect"))
        stale_after = _require_finite(self.stale_after_seconds, "stale_after_seconds")
        if stale_after <= 0.0:
            raise EvidenceViewError("invalid_stale_after_seconds", "stale_after_seconds must be > 0.")
        object.__setattr__(self, "stale_after_seconds", stale_after)
        object.__setattr__(self, "required_fields", tuple(_clean_text(f, "required_field") for f in self.required_fields))

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "schema_version": self.schema_version,
            "dialect": self.dialect,
            "session_id": self.session_id,
            "trial_id": self.trial_id,
            "comparison_id": self.comparison_id,
            "stale_after_seconds": self.stale_after_seconds,
            "required_fields": list(self.required_fields),
        }


@dataclass(frozen=True, slots=True)
class ViewMetricColumn:
    """Typed column/series specification for a declarative evidence view."""

    key: str
    label: str
    unit: str
    kind: MetricKind = MetricKind.SCALAR
    precision: int = 2
    higher_is_better: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", _require_semantic_id(self.key, "column.key", reject_ephemeral=False))
        object.__setattr__(self, "label", _clean_text(self.label, "column.label"))
        object.__setattr__(self, "unit", _clean_text(self.unit, "column.unit"))
        object.__setattr__(self, "kind", self.kind if isinstance(self.kind, MetricKind) else MetricKind(str(self.kind)))
        if type(self.precision) is not int or not (0 <= self.precision <= 6):
            raise EvidenceViewError("invalid_precision", "column precision must be in [0, 6].")
        if type(self.higher_is_better) is not bool:
            raise EvidenceViewError("invalid_higher_is_better", "higher_is_better must be bool.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "unit": self.unit,
            "kind": self.kind.value,
            "precision": self.precision,
            "higher_is_better": self.higher_is_better,
        }


@dataclass(frozen=True, slots=True)
class EvidenceViewSpec:
    """Single declarative evidence view rendered consistently across all 5 surfaces."""

    view_id: str
    title: str
    view_kind: EvidenceViewKind
    binding: DataSourceBinding
    columns: tuple[ViewMetricColumn, ...]
    primary_metric_key: str
    chart_kind: ChartKind = ChartKind.PAIRED_DELTA
    default_selection_id: str | None = None
    accessibility_summary: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "view_id", _require_semantic_id(self.view_id, "view_id"))
        object.__setattr__(self, "title", _clean_text(self.title, "title"))
        object.__setattr__(
            self,
            "view_kind",
            self.view_kind if isinstance(self.view_kind, EvidenceViewKind) else EvidenceViewKind(str(self.view_kind)),
        )
        object.__setattr__(
            self,
            "chart_kind",
            self.chart_kind if isinstance(self.chart_kind, ChartKind) else ChartKind(str(self.chart_kind)),
        )
        cols = tuple(self.columns)
        if not cols:
            raise EvidenceViewError("empty_columns", "EvidenceViewSpec requires at least one column.")
        keys = [col.key for col in cols]
        if len(set(keys)) != len(keys):
            raise EvidenceViewError("duplicate_column_key", "Column keys must be unique.")
        if self.primary_metric_key not in keys:
            raise EvidenceViewError(
                "unknown_primary_metric",
                f"primary_metric_key {self.primary_metric_key!r} is not in declared columns {keys}.",
            )
        object.__setattr__(self, "columns", cols)
        if self.default_selection_id is not None:
            object.__setattr__(
                self, "default_selection_id", _require_semantic_id(self.default_selection_id, "default_selection_id")
            )
        summary = _clean_text(self.accessibility_summary, "accessibility_summary", allow_empty=True)
        object.__setattr__(
            self,
            "accessibility_summary",
            summary or f"{self.title} ({self.view_kind.value}) for trial {self.binding.trial_id}",
        )

    def column_map(self) -> dict[str, ViewMetricColumn]:
        return {col.key: col for col in self.columns}

    def units_map(self) -> dict[str, str]:
        return {col.key: col.unit for col in self.columns}


@dataclass(frozen=True, slots=True)
class EvidenceRow:
    """One selectable evidence item with stable semantic ID and accessibility label."""

    selection_id: str
    label: str
    comparison_id: str
    values: Mapping[str, MeasurementValue]
    accessibility_label: str
    status: str = "matched"

    def __post_init__(self) -> None:
        object.__setattr__(self, "selection_id", _require_semantic_id(self.selection_id, "selection_id"))
        object.__setattr__(self, "label", _clean_text(self.label, "row.label"))
        object.__setattr__(
            self, "comparison_id", _require_semantic_id(self.comparison_id, "row.comparison_id", reject_ephemeral=False)
        )
        object.__setattr__(
            self, "accessibility_label", _clean_text(self.accessibility_label, "row.accessibility_label")
        )
        object.__setattr__(self, "status", _clean_text(self.status, "row.status"))
        frozen_values: dict[str, MeasurementValue] = {}
        for key, item in self.values.items():
            clean_key = _require_semantic_id(key, "row.value_key", reject_ephemeral=False)
            if not isinstance(item, MeasurementValue):
                raise EvidenceViewError(
                    "invalid_measurement", f"row {self.selection_id!r} metric {clean_key!r} must be MeasurementValue."
                )
            frozen_values[clean_key] = item
        object.__setattr__(self, "values", MappingProxyType(frozen_values))

    def to_dict(self) -> dict[str, Any]:
        return {
            "selection_id": self.selection_id,
            "label": self.label,
            "comparison_id": self.comparison_id,
            "status": self.status,
            "accessibility_label": self.accessibility_label,
            "values": {k: v.to_dict() for k, v in self.values.items()},
        }


@dataclass(frozen=True, slots=True)
class SourceCursorUpdate:
    """Versioned evidence update bound to session, trial, cursor, and measurement time."""

    session_id: str
    trial_id: str
    comparison_id: str
    source_cursor: str
    seq: int
    measured_at: float
    freshness: ViewFreshness
    rows: tuple[EvidenceRow, ...] = ()
    summary_metrics: Mapping[str, MeasurementValue] = field(default_factory=dict)
    dropped_count: int = 0
    dropped_reason: str | None = None
    failure_reason: str | None = None

    def __post_init__(self) -> None:
        for attr in ("session_id", "trial_id", "comparison_id", "source_cursor"):
            object.__setattr__(self, attr, _require_semantic_id(getattr(self, attr), attr, reject_ephemeral=False))
        if type(self.seq) is not int or self.seq < 0:
            raise EvidenceViewError("invalid_seq", "seq must be a non-negative integer.")
        object.__setattr__(self, "measured_at", _require_finite(self.measured_at, "measured_at"))
        fresh = self.freshness if isinstance(self.freshness, ViewFreshness) else ViewFreshness(str(self.freshness))
        object.__setattr__(self, "freshness", fresh)
        rows_tuple = tuple(self.rows)
        seen_ids: set[str] = set()
        for row in rows_tuple:
            if row.selection_id in seen_ids:
                raise EvidenceViewError("duplicate_selection_id", f"Duplicate selection_id {row.selection_id!r}.")
            seen_ids.add(row.selection_id)
        object.__setattr__(self, "rows", rows_tuple)
        frozen_summary: dict[str, MeasurementValue] = {}
        for k, v in self.summary_metrics.items():
            if not isinstance(v, MeasurementValue):
                raise EvidenceViewError("invalid_summary_metric", f"summary[{k!r}] must be MeasurementValue.")
            frozen_summary[_require_semantic_id(k, "summary_key", reject_ephemeral=False)] = v
        object.__setattr__(self, "summary_metrics", MappingProxyType(frozen_summary))
        if type(self.dropped_count) is not int or self.dropped_count < 0:
            raise EvidenceViewError("invalid_dropped_count", "dropped_count must be a non-negative int.")
        if self.dropped_reason is not None:
            object.__setattr__(self, "dropped_reason", _clean_text(self.dropped_reason, "dropped_reason"))
        if self.failure_reason is not None:
            object.__setattr__(self, "failure_reason", _clean_text(self.failure_reason, "failure_reason"))
        if fresh is ViewFreshness.FAILED and self.failure_reason is None:
            raise EvidenceViewError("missing_failure_reason", "failed freshness requires failure_reason.")


@dataclass(frozen=True, slots=True)
class EvidenceViewSnapshot:
    """Canonical immutable snapshot consumed identically by all 5 surface projectors."""

    spec: EvidenceViewSpec
    session_id: str
    trial_id: str
    comparison_id: str
    source_cursor: str | None
    seq: int | None
    measured_at: float | None
    freshness: ViewFreshness
    selected_id: str | None
    rows: tuple[EvidenceRow, ...]
    summary_metrics: Mapping[str, MeasurementValue]
    dropped_count: int = 0
    dropped_reason: str | None = None
    failure_reason: str | None = None
    stale_reason: str | None = None
    gap_detected: bool = False
    revision: int = 0

    @property
    def is_stale(self) -> bool:
        return self.freshness in {ViewFreshness.STALE, ViewFreshness.STALLED} or self.stale_reason is not None

    @property
    def is_current(self) -> bool:
        return (
            not self.is_stale
            and self.freshness in {ViewFreshness.LIVE, ViewFreshness.FINAL}
            and self.source_cursor is not None
            and self.measured_at is not None
        )

    @property
    def allow_positive_alert(self) -> bool:
        return self.is_current and not self.gap_detected and self.dropped_count == 0

    def accessibility_label(self) -> str:
        state_word = self.freshness.value
        if self.is_stale and state_word not in {"stale", "stalled"}:
            state_word = f"{state_word}/stale"
        parts = [self.spec.accessibility_summary, f"state={state_word}", f"comparison={self.comparison_id}"]
        if self.selected_id is not None:
            parts.append(f"selected={self.selected_id}")
        if self.dropped_count > 0:
            parts.append(f"dropped={self.dropped_count}")
        return "; ".join(parts)

    def primary_measurement(self) -> MeasurementValue:
        key = self.spec.primary_metric_key
        if key in self.summary_metrics:
            return self.summary_metrics[key]
        return MeasurementValue.unavailable("awaiting_measurement", unit=self.spec.column_map()[key].unit)


def declare_survival_view(
    *,
    view_id: str = "craftax.survival",
    source_id: str = "craftax.eval.stream",
    session_id: str,
    trial_id: str,
    comparison_id: str,
    default_selection_id: str | None = None,
    stale_after_seconds: float = 30.0,
) -> EvidenceViewSpec:
    """Declare the Craftax paired survival-steps view once for all 5 surfaces."""
    return EvidenceViewSpec(
        view_id=view_id,
        title="Craftax Survival",
        view_kind=EvidenceViewKind.SURVIVAL,
        binding=DataSourceBinding(
            source_id=source_id,
            schema_version="craftax.evidence.v1",
            dialect="craftax.paired",
            session_id=session_id,
            trial_id=trial_id,
            comparison_id=comparison_id,
            stale_after_seconds=stale_after_seconds,
            required_fields=("baseline_steps", "candidate_steps", "delta_steps"),
        ),
        columns=(
            ViewMetricColumn("baseline_steps", "Base", "steps", MetricKind.SCALAR, precision=1),
            ViewMetricColumn("candidate_steps", "Cand", "steps", MetricKind.BAR, precision=1),
            ViewMetricColumn("delta_steps", "Delta", "steps", MetricKind.DELTA, precision=1),
        ),
        primary_metric_key="delta_steps",
        chart_kind=ChartKind.PAIRED_DELTA,
        default_selection_id=default_selection_id,
        accessibility_summary=f"Craftax paired survival steps for {comparison_id}",
    )


def declare_achievements_view(
    *,
    view_id: str = "craftax.achievements",
    source_id: str = "craftax.eval.stream",
    session_id: str,
    trial_id: str,
    comparison_id: str,
    default_selection_id: str | None = None,
    stale_after_seconds: float = 30.0,
) -> EvidenceViewSpec:
    """Declare the Craftax paired achievements view once for all 5 surfaces."""
    return EvidenceViewSpec(
        view_id=view_id,
        title="Craftax Achievements",
        view_kind=EvidenceViewKind.ACHIEVEMENTS,
        binding=DataSourceBinding(
            source_id=source_id,
            schema_version="craftax.evidence.v1",
            dialect="craftax.paired",
            session_id=session_id,
            trial_id=trial_id,
            comparison_id=comparison_id,
            stale_after_seconds=stale_after_seconds,
            required_fields=("baseline_achievements", "candidate_achievements", "delta_achievements"),
        ),
        columns=(
            ViewMetricColumn("baseline_achievements", "Base", "achievements", MetricKind.SCALAR, precision=2),
            ViewMetricColumn("candidate_achievements", "Cand", "achievements", MetricKind.BAR, precision=2),
            ViewMetricColumn("delta_achievements", "Delta", "achievements", MetricKind.DELTA, precision=2),
        ),
        primary_metric_key="delta_achievements",
        chart_kind=ChartKind.BAR,
        default_selection_id=default_selection_id,
        accessibility_summary=f"Craftax paired achievements for {comparison_id}",
    )


@dataclass(slots=True)
class _ViewRegistration:
    spec: EvidenceViewSpec
    snapshot: EvidenceViewSnapshot
    listeners: dict[str, Callable[[EvidenceViewSnapshot], None]] = field(default_factory=dict)
    active: bool = True


class EvidenceViewRegistry:
    """Coordinates view subscriptions, cursor monotonicity, staleness, and cleanup."""

    def __init__(self) -> None:
        self._views: dict[tuple[str, str], _ViewRegistration] = {}
        self._disabled_sources: set[str] = set()

    def register_view(self, spec: EvidenceViewSpec, *, allow_reuse: bool = True) -> EvidenceViewSnapshot:
        """Register one panel per (session_id, view_id) without creating duplicates."""
        key = (spec.binding.session_id, spec.view_id)
        if spec.binding.source_id in self._disabled_sources:
            raise EvidenceViewError("source_disabled", f"Source {spec.binding.source_id!r} is disabled.")
        existing = self._views.get(key)
        if existing is not None:
            if not allow_reuse:
                raise EvidenceViewError(
                    "duplicate_view_panel",
                    f"View panel {spec.view_id!r} already registered for session {spec.binding.session_id!r}.",
                )
            if existing.spec.binding.trial_id != spec.binding.trial_id:
                raise EvidenceViewError(
                    "trial_binding_conflict",
                    f"Panel {spec.view_id!r} bound to {existing.spec.binding.trial_id!r}, not {spec.binding.trial_id!r}.",
                )
            return existing.snapshot

        initial = EvidenceViewSnapshot(
            spec=spec,
            session_id=spec.binding.session_id,
            trial_id=spec.binding.trial_id,
            comparison_id=spec.binding.comparison_id,
            source_cursor=None,
            seq=None,
            measured_at=None,
            freshness=ViewFreshness.WAITING,
            selected_id=spec.default_selection_id,
            rows=(),
            summary_metrics=MappingProxyType({}),
            revision=0,
        )
        self._views[key] = _ViewRegistration(spec=spec, snapshot=initial)
        return initial

    def panel_keys(self, session_id: str | None = None) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(k for k in self._views if session_id is None or k[0] == session_id))

    def subscribe(
        self, session_id: str, view_id: str, subscriber_id: str, callback: Callable[[EvidenceViewSnapshot], None]
    ) -> None:
        reg = self._require_view(session_id, view_id)
        reg.listeners[_require_semantic_id(subscriber_id, "subscriber_id", reject_ephemeral=False)] = callback

    def unsubscribe(self, session_id: str, view_id: str, subscriber_id: str) -> bool:
        reg = self._views.get((session_id, view_id))
        return reg.listeners.pop(subscriber_id, None) is not None if reg is not None else False

    def listener_count(self, session_id: str, view_id: str) -> int:
        reg = self._views.get((session_id, view_id))
        return len(reg.listeners) if reg is not None else 0

    def snapshot(self, session_id: str, view_id: str) -> EvidenceViewSnapshot:
        return self._require_view(session_id, view_id).snapshot

    def select(self, session_id: str, view_id: str, selection_id: str) -> EvidenceViewSnapshot:
        reg = self._require_view(session_id, view_id)
        clean_sel = _require_semantic_id(selection_id, "selection_id")
        if reg.snapshot.rows and not any(r.selection_id == clean_sel for r in reg.snapshot.rows):
            raise EvidenceViewError("unknown_selection_id", f"selection_id {clean_sel!r} not in {view_id!r}.")
        reg.snapshot = replace(reg.snapshot, selected_id=clean_sel, revision=reg.snapshot.revision + 1)
        self._notify(reg)
        return reg.snapshot

    def apply_update(self, view_id: str, update: SourceCursorUpdate) -> EvidenceViewSnapshot:
        """Apply a cursor-bound update; refuse stale regressions or mismatched bindings."""
        reg = self._require_view(update.session_id, view_id)
        binding = reg.spec.binding
        if binding.source_id in self._disabled_sources:
            raise EvidenceViewError("source_disabled", f"Source {binding.source_id!r} is disabled.")
        if update.trial_id != binding.trial_id:
            raise EvidenceViewError("trial_mismatch", f"Update trial {update.trial_id!r} != {binding.trial_id!r}.")
        if update.comparison_id != binding.comparison_id:
            raise EvidenceViewError(
                "comparison_mismatch", f"Update comparison {update.comparison_id!r} != {binding.comparison_id!r}."
            )

        prev = reg.snapshot
        if prev.seq is not None and update.seq <= prev.seq:
            reg.snapshot = replace(
                prev,
                freshness=ViewFreshness.STALE,
                stale_reason=f"stale_sequence:{update.seq}<={prev.seq}",
                dropped_count=prev.dropped_count + 1,
                dropped_reason="stale_or_duplicate_sequence",
                revision=prev.revision + 1,
            )
            self._notify(reg)
            return reg.snapshot

        if prev.measured_at is not None and update.measured_at < prev.measured_at:
            reg.snapshot = replace(
                prev,
                freshness=ViewFreshness.STALE,
                stale_reason=f"stale_timestamp:{update.measured_at}<{prev.measured_at}",
                dropped_count=prev.dropped_count + 1,
                dropped_reason="regressed_measurement_time",
                revision=prev.revision + 1,
            )
            self._notify(reg)
            return reg.snapshot

        gap_count = update.seq - prev.seq - 1 if prev.seq is not None and update.seq > prev.seq + 1 else 0
        total_dropped = update.dropped_count + gap_count
        dropped_reason = update.dropped_reason or (f"sequence_gap:{prev.seq}->{update.seq}" if gap_count > 0 else None)

        selected_id = prev.selected_id
        if selected_id is None and update.rows:
            row_ids = {r.selection_id for r in update.rows}
            selected_id = (
                reg.spec.default_selection_id
                if reg.spec.default_selection_id in row_ids
                else update.rows[0].selection_id
            )

        stale_reason = (
            f"source_reported_{update.freshness.value}"
            if update.freshness in {ViewFreshness.STALE, ViewFreshness.STALLED}
            else None
        )
        reg.snapshot = EvidenceViewSnapshot(
            spec=reg.spec,
            session_id=update.session_id,
            trial_id=update.trial_id,
            comparison_id=update.comparison_id,
            source_cursor=update.source_cursor,
            seq=update.seq,
            measured_at=update.measured_at,
            freshness=update.freshness,
            selected_id=selected_id,
            rows=update.rows,
            summary_metrics=update.summary_metrics,
            dropped_count=total_dropped,
            dropped_reason=dropped_reason,
            failure_reason=update.failure_reason,
            stale_reason=stale_reason,
            gap_detected=(gap_count > 0 or update.dropped_count > 0),
            revision=prev.revision + 1,
        )
        self._notify(reg)
        return reg.snapshot

    def mark_disconnected(
        self, session_id: str, view_id: str, *, reason: str = "source_disconnected"
    ) -> EvidenceViewSnapshot:
        """Mark the last measurement stale while preserving the user's selection."""
        reg = self._require_view(session_id, view_id)
        reg.snapshot = replace(
            reg.snapshot,
            freshness=ViewFreshness.STALE,
            stale_reason=_clean_text(reason, "reason"),
            revision=reg.snapshot.revision + 1,
        )
        self._notify(reg)
        return reg.snapshot

    def check_staleness(self, *, now: float) -> tuple[EvidenceViewSnapshot, ...]:
        """Mark live views past `stale_after_seconds` as STALLED."""
        now_ts = _require_finite(now, "now")
        transitioned: list[EvidenceViewSnapshot] = []
        for reg in self._views.values():
            snap = reg.snapshot
            if snap.freshness is ViewFreshness.LIVE and snap.measured_at is not None:
                age = now_ts - snap.measured_at
                if age > reg.spec.binding.stale_after_seconds:
                    reg.snapshot = replace(
                        snap,
                        freshness=ViewFreshness.STALLED,
                        stale_reason=f"feed_stalled:{age:.1f}s>{reg.spec.binding.stale_after_seconds:.1f}s",
                        revision=snap.revision + 1,
                    )
                    self._notify(reg)
                    transitioned.append(reg.snapshot)
        return tuple(transitioned)

    def close_view(self, session_id: str, view_id: str) -> int:
        """Close a view panel and clean up all subscriptions."""
        reg = self._views.pop((session_id, view_id), None)
        if reg is None:
            return 0
        removed = len(reg.listeners)
        reg.listeners.clear()
        reg.active = False
        return removed

    def disable_source(self, source_id: str) -> int:
        """Disable a source and remove all dependent view panels & subscriptions."""
        clean_src = _require_semantic_id(source_id, "source_id", reject_ephemeral=False)
        self._disabled_sources.add(clean_src)
        to_remove = [k for k, reg in self._views.items() if reg.spec.binding.source_id == clean_src]
        return sum(self.close_view(k[0], k[1]) for k in to_remove)

    def enable_source(self, source_id: str) -> None:
        self._disabled_sources.discard(_require_semantic_id(source_id, "source_id", reject_ephemeral=False))

    def _require_view(self, session_id: str, view_id: str) -> _ViewRegistration:
        reg = self._views.get((session_id, view_id))
        if reg is None or not reg.active:
            raise EvidenceViewError("view_not_found", f"View {view_id!r} not registered for {session_id!r}.")
        return reg

    @staticmethod
    def _notify(reg: _ViewRegistration) -> None:
        for callback in list(reg.listeners.values()):
            callback(reg.snapshot)
