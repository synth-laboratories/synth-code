"""Five-surface projectors for declarative shared evidence views (Desktop, TUI/Rex, Glyph, Pill, Text)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from .views import EvidenceViewSnapshot, MeasurementValue, MetricKind, ViewFreshness

__all__ = (
    "DESKTOP_VIEW_SCHEMA",
    "GLYPH_VIEW_SCHEMA",
    "PILL_VIEW_SCHEMA",
    "REX_RESPONSIVE_WIDTHS",
    "PillAction",
    "ProjectedSurfaces",
    "SurfaceParityError",
    "TuiRenderedView",
    "TuiRow",
    "project_all_surfaces",
    "project_desktop_payload",
    "project_glyph_spec",
    "project_pill_summary",
    "project_plain_text",
    "project_tui_rex",
    "verify_surface_parity",
)

DESKTOP_VIEW_SCHEMA: Final[str] = "synth.evidence-view.desktop.v1"
GLYPH_VIEW_SCHEMA: Final[str] = "synth.evidence-view.glyph.v1"
PILL_VIEW_SCHEMA: Final[str] = "synth.evidence-view.pill.v1"
REX_RESPONSIVE_WIDTHS: Final[tuple[int, int, int]] = (42, 56, 84)


class SurfaceParityError(ValueError):
    """Raised when projected surfaces disagree on selection, units, or identity."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True, slots=True)
class TuiRow:
    selection_id: str
    comparison_id: str
    accessibility_label: str
    selected: bool
    rendered_line: str
    units: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class TuiRenderedView:
    view_id: str
    session_id: str
    trial_id: str
    comparison_id: str
    source_cursor: str | None
    measured_at: float | None
    freshness: ViewFreshness
    is_current: bool
    is_stale: bool
    selected_id: str | None
    columns_width: int
    accessibility_label: str
    units: Mapping[str, str]
    lines: tuple[str, ...]
    rows: tuple[TuiRow, ...]


@dataclass(frozen=True, slots=True)
class PillAction:
    action_id: str
    label: str
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {"action_id": self.action_id, "label": self.label, "enabled": self.enabled}


@dataclass(frozen=True, slots=True)
class ProjectedSurfaces:
    desktop: dict[str, Any]
    tui_rex: TuiRenderedView
    glyph: dict[str, Any]
    pill: dict[str, Any]
    plain_text: str


def _truncate(text: str, max_width: int) -> str:
    if max_width <= 0:
        return ""
    if len(text) <= max_width:
        return text
    return "…" if max_width == 1 else text[: max_width - 1] + "…"


def _freshness_badge(snapshot: EvidenceViewSnapshot) -> str:
    label = snapshot.freshness.value.upper()
    if snapshot.is_stale and label not in {"STALE", "STALLED"}:
        label = f"{label}·STALE"
    if snapshot.dropped_count > 0:
        label = f"{label}·DROP:{snapshot.dropped_count}"
    return label


def _mini_bar(value: float | None, max_abs: float, bar_width: int) -> str:
    if bar_width <= 0:
        return ""
    if value is None or max_abs <= 0.0:
        return "·" * bar_width
    filled = int(round(min(abs(value) / max_abs, 1.0) * bar_width))
    char = "█" if value >= 0 else "▓"
    return (char * filled).ljust(bar_width, "░")


def project_desktop_payload(snapshot: EvidenceViewSnapshot) -> dict[str, Any]:
    """Project canonical evidence snapshot into Swift/Desktop native JSON payload."""
    spec = snapshot.spec
    units = spec.units_map()
    return {
        "schema_version": DESKTOP_VIEW_SCHEMA,
        "view_id": spec.view_id,
        "title": spec.title,
        "view_kind": spec.view_kind.value,
        "chart_kind": spec.chart_kind.value,
        "session_id": snapshot.session_id,
        "trial_id": snapshot.trial_id,
        "comparison_id": snapshot.comparison_id,
        "source_id": spec.binding.source_id,
        "source_cursor": snapshot.source_cursor,
        "seq": snapshot.seq,
        "measured_at": snapshot.measured_at,
        "freshness": snapshot.freshness.value,
        "freshness_badge": _freshness_badge(snapshot),
        "is_current": snapshot.is_current,
        "is_stale": snapshot.is_stale,
        "allow_positive_alert": snapshot.allow_positive_alert,
        "stale_reason": snapshot.stale_reason,
        "dropped_count": snapshot.dropped_count,
        "dropped_reason": snapshot.dropped_reason,
        "failure_reason": snapshot.failure_reason,
        "selected_id": snapshot.selected_id,
        "accessibility_label": snapshot.accessibility_label(),
        "units": dict(units),
        "columns": [col.to_dict() for col in spec.columns],
        "summary_metrics": {k: v.to_dict() for k, v in snapshot.summary_metrics.items()},
        "rows": [
            {
                **row.to_dict(),
                "selected": row.selection_id == snapshot.selected_id,
                "units": {k: v.unit for k, v in row.values.items()},
            }
            for row in snapshot.rows
        ],
    }


def project_tui_rex(snapshot: EvidenceViewSnapshot, *, columns: int = 84) -> TuiRenderedView:
    """Project canonical evidence snapshot into responsive TUI/Rex lines (42/56/84+ cols)."""
    from .views import EvidenceViewError, MeasurementValue, MetricKind

    if type(columns) is not int or columns < 32:
        raise EvidenceViewError("invalid_columns", "columns width must be an integer >= 32.")
    spec = snapshot.spec
    units = spec.units_map()
    primary_col = spec.column_map()[spec.primary_metric_key]
    badge = _freshness_badge(snapshot)
    header = _truncate(f"{spec.title} [{badge}] ({primary_col.unit})", columns)
    meta = _truncate(
        f"cmp:{snapshot.comparison_id} cur:{snapshot.source_cursor or 'none'} "
        f"sel:{snapshot.selected_id or 'none'}",
        columns,
    )
    lines: list[str] = [header, meta]
    if snapshot.dropped_count > 0:
        lines.append(
            _truncate(
                f"! dropped={snapshot.dropped_count} ({snapshot.dropped_reason or 'data_dropped'})",
                columns,
            )
        )
    if snapshot.failure_reason:
        lines.append(_truncate(f"! failed: {snapshot.failure_reason}", columns))

    primary_vals = [
        abs(row.values[spec.primary_metric_key].value)
        for row in snapshot.rows
        if spec.primary_metric_key in row.values
        and row.values[spec.primary_metric_key].value is not None
    ]
    max_abs = max(primary_vals, default=1.0) or 1.0

    tui_rows: list[TuiRow] = []
    for row in snapshot.rows:
        selected = row.selection_id == snapshot.selected_id
        marker = ">" if selected else " "
        primary_val = row.values.get(
            spec.primary_metric_key,
            MeasurementValue.unavailable("missing", unit=primary_col.unit),
        )
        primary_str = primary_val.format_value(signed=primary_col.kind is MetricKind.DELTA)

        if columns <= 46:
            label_w = max(8, columns - len(primary_str) - 4)
            raw_line = f"{marker} {_truncate(row.label, label_w).ljust(label_w)} {primary_str}"
        elif columns <= 64:
            bar = _mini_bar(primary_val.value, max_abs, 8)
            label_w = max(10, columns - len(primary_str) - len(bar) - 5)
            raw_line = f"{marker} {_truncate(row.label, label_w).ljust(label_w)} {primary_str:>8} {bar}"
        else:
            col_cells = [
                row.values.get(col.key, MeasurementValue.unavailable("missing", unit=col.unit))
                .format_value(signed=col.kind is MetricKind.DELTA)
                .rjust(8)
                for col in spec.columns
            ]
            bar = _mini_bar(primary_val.value, max_abs, 10)
            metrics_blob = " ".join(col_cells)
            label_w = max(12, columns - len(metrics_blob) - len(bar) - 5)
            raw_line = f"{marker} {_truncate(row.label, label_w).ljust(label_w)} {metrics_blob} {bar}"

        bounded_line = _truncate(raw_line, columns)
        lines.append(bounded_line)
        tui_rows.append(
            TuiRow(
                selection_id=row.selection_id,
                comparison_id=row.comparison_id,
                accessibility_label=row.accessibility_label,
                selected=selected,
                rendered_line=bounded_line,
                units=MappingProxyType({k: v.unit for k, v in row.values.items()}),
            )
        )

    if not snapshot.rows:
        lines.append(_truncate(f"({snapshot.freshness.value}: no measurements yet)", columns))

    return TuiRenderedView(
        view_id=spec.view_id,
        session_id=snapshot.session_id,
        trial_id=snapshot.trial_id,
        comparison_id=snapshot.comparison_id,
        source_cursor=snapshot.source_cursor,
        measured_at=snapshot.measured_at,
        freshness=snapshot.freshness,
        is_current=snapshot.is_current,
        is_stale=snapshot.is_stale,
        selected_id=snapshot.selected_id,
        columns_width=columns,
        accessibility_label=snapshot.accessibility_label(),
        units=MappingProxyType(dict(units)),
        lines=tuple(lines),
        rows=tuple(tui_rows),
    )


def project_glyph_spec(snapshot: EvidenceViewSnapshot) -> dict[str, Any]:
    """Project canonical evidence snapshot into a Glyph chart specification."""
    from .views import MeasurementValue

    spec = snapshot.spec
    units = spec.units_map()
    primary_col = spec.column_map()[spec.primary_metric_key]
    series = []
    for col in spec.columns:
        points = []
        for row in snapshot.rows:
            mv = row.values.get(col.key, MeasurementValue.unavailable("missing", unit=col.unit))
            points.append(
                {
                    "selection_id": row.selection_id,
                    "label": row.label,
                    "comparison_id": row.comparison_id,
                    "selected": row.selection_id == snapshot.selected_id,
                    "value": mv.value,
                    "unit": mv.unit,
                    "available": mv.is_available,
                    "unavailable_reason": mv.unavailable_reason,
                    "accessibility_label": row.accessibility_label,
                }
            )
        series.append(
            {
                "key": col.key,
                "label": col.label,
                "unit": col.unit,
                "kind": col.kind.value,
                "points": points,
            }
        )
    return {
        "schema_version": GLYPH_VIEW_SCHEMA,
        "view_id": spec.view_id,
        "title": spec.title,
        "chart_kind": spec.chart_kind.value,
        "session_id": snapshot.session_id,
        "trial_id": snapshot.trial_id,
        "comparison_id": snapshot.comparison_id,
        "source_cursor": snapshot.source_cursor,
        "measured_at": snapshot.measured_at,
        "freshness": snapshot.freshness.value,
        "is_current": snapshot.is_current,
        "is_stale": snapshot.is_stale,
        "dropped_count": snapshot.dropped_count,
        "selected_id": snapshot.selected_id,
        "accessibility_label": snapshot.accessibility_label(),
        "units": dict(units),
        "y_axis": {"label": primary_col.label, "unit": primary_col.unit},
        "series": series,
        "summary_metrics": {k: v.to_dict() for k, v in snapshot.summary_metrics.items()},
    }


def project_pill_summary(snapshot: EvidenceViewSnapshot) -> dict[str, Any]:
    """Project canonical evidence snapshot into an actionable compact Pill summary."""
    from .views import MetricKind, ViewFreshness

    spec = snapshot.spec
    primary_col = spec.column_map()[spec.primary_metric_key]
    primary_val = snapshot.primary_measurement()
    formatted = primary_val.format_value(signed=primary_col.kind is MetricKind.DELTA)
    badge = _freshness_badge(snapshot)
    headline = f"{spec.title}: {formatted} {primary_col.unit} [{badge}]"

    actions: list[PillAction] = [PillAction("open_evidence", "Inspect", enabled=True)]
    if snapshot.selected_id is not None:
        actions.append(PillAction("focus_selection", f"Focus {snapshot.selected_id}", enabled=True))
    if snapshot.is_stale or snapshot.freshness is ViewFreshness.FAILED:
        actions.append(PillAction("reconnect_source", "Reconnect", enabled=True))

    return {
        "schema_version": PILL_VIEW_SCHEMA,
        "view_id": spec.view_id,
        "session_id": snapshot.session_id,
        "trial_id": snapshot.trial_id,
        "comparison_id": snapshot.comparison_id,
        "source_cursor": snapshot.source_cursor,
        "measured_at": snapshot.measured_at,
        "freshness": snapshot.freshness.value,
        "freshness_badge": badge,
        "is_current": snapshot.is_current,
        "is_stale": snapshot.is_stale,
        "allow_positive_alert": snapshot.allow_positive_alert,
        "dropped_count": snapshot.dropped_count,
        "selected_id": snapshot.selected_id,
        "headline": headline,
        "primary_metric": primary_val.to_dict(),
        "units": dict(spec.units_map()),
        "accessibility_label": snapshot.accessibility_label(),
        "row_selection_ids": [row.selection_id for row in snapshot.rows],
        "row_accessibility_labels": {
            row.selection_id: row.accessibility_label for row in snapshot.rows
        },
        "actions": [a.to_dict() for a in actions],
    }


def project_plain_text(snapshot: EvidenceViewSnapshot) -> str:
    """Project canonical evidence snapshot into a deterministic plain-text fallback."""
    from .views import MeasurementValue, MetricKind

    spec = snapshot.spec
    units_desc = ", ".join(f"{col.key}={col.unit}" for col in spec.columns)
    measured_str = snapshot.measured_at if snapshot.measured_at is not None else "none"
    lines = [
        f"{spec.title} ({spec.view_id}) [{_freshness_badge(snapshot)}]",
        f"session={snapshot.session_id} trial={snapshot.trial_id} comparison={snapshot.comparison_id}",
        f"cursor={snapshot.source_cursor or 'none'} measured_at={measured_str}",
        f"selected={snapshot.selected_id or 'none'} units=[{units_desc}]",
        f"a11y: {snapshot.accessibility_label()}",
    ]
    if snapshot.dropped_count > 0:
        lines.append(f"dropped={snapshot.dropped_count} reason={snapshot.dropped_reason or 'unspecified'}")
    if snapshot.failure_reason:
        lines.append(f"failure={snapshot.failure_reason}")
    for row in snapshot.rows:
        mark = "*" if row.selection_id == snapshot.selected_id else "-"
        vals = ", ".join(
            f"{col.key}={row.values.get(col.key, MeasurementValue.unavailable('missing', unit=col.unit)).format_value(signed=col.kind is MetricKind.DELTA)} {col.unit}"
            for col in spec.columns
        )
        lines.append(
            f"{mark} {row.selection_id} ({row.label}) [cmp={row.comparison_id}]: {vals} | a11y={row.accessibility_label}"
        )
    if not snapshot.rows:
        lines.append(f"(no rows; state={snapshot.freshness.value})")
    return "\n".join(lines)


def project_all_surfaces(snapshot: EvidenceViewSnapshot, *, columns: int = 84) -> ProjectedSurfaces:
    """Project one EvidenceViewSnapshot into all 5 surfaces simultaneously."""
    return ProjectedSurfaces(
        desktop=project_desktop_payload(snapshot),
        tui_rex=project_tui_rex(snapshot, columns=columns),
        glyph=project_glyph_spec(snapshot),
        pill=project_pill_summary(snapshot),
        plain_text=project_plain_text(snapshot),
    )


def verify_surface_parity(projected: ProjectedSurfaces) -> None:
    """Assert strict parity of selection IDs, units, comparison IDs, freshness, and a11y labels."""
    desktop, tui, glyph, pill, text = (
        projected.desktop,
        projected.tui_rex,
        projected.glyph,
        projected.pill,
        projected.plain_text,
    )
    checks: tuple[tuple[str, tuple[Any, ...]], ...] = (
        ("view_id", (desktop["view_id"], tui.view_id, glyph["view_id"], pill["view_id"])),
        ("session_id", (desktop["session_id"], tui.session_id, glyph["session_id"], pill["session_id"])),
        ("trial_id", (desktop["trial_id"], tui.trial_id, glyph["trial_id"], pill["trial_id"])),
        ("comparison_id", (desktop["comparison_id"], tui.comparison_id, glyph["comparison_id"], pill["comparison_id"])),
        ("source_cursor", (desktop["source_cursor"], tui.source_cursor, glyph["source_cursor"], pill["source_cursor"])),
        ("freshness", (desktop["freshness"], tui.freshness.value, glyph["freshness"], pill["freshness"])),
        ("is_current", (desktop["is_current"], tui.is_current, glyph["is_current"], pill["is_current"])),
        ("selected_id", (desktop["selected_id"], tui.selected_id, glyph["selected_id"], pill["selected_id"])),
        (
            "accessibility_label",
            (desktop["accessibility_label"], tui.accessibility_label, glyph["accessibility_label"], pill["accessibility_label"]),
        ),
        ("units", (desktop["units"], dict(tui.units), glyph["units"], pill["units"])),
    )
    for field_name, values in checks:
        if any(v != values[0] for v in values[1:]):
            raise SurfaceParityError(f"parity_mismatch_{field_name}", f"Surfaces disagreed on {field_name}: {values!r}")

    desktop_sel = [r["selection_id"] for r in desktop["rows"]]
    tui_sel = [r.selection_id for r in tui.rows]
    glyph_sel = [p["selection_id"] for p in glyph["series"][0]["points"]] if glyph["series"] else []
    pill_sel = list(pill["row_selection_ids"])
    if not (desktop_sel == tui_sel == glyph_sel == pill_sel):
        raise SurfaceParityError("parity_mismatch_row_selection_ids", "Row selection IDs disagreed across surfaces.")

    desktop_a11y = {r["selection_id"]: r["accessibility_label"] for r in desktop["rows"]}
    tui_a11y = {r.selection_id: r.accessibility_label for r in tui.rows}
    glyph_a11y = (
        {p["selection_id"]: p["accessibility_label"] for p in glyph["series"][0]["points"]}
        if glyph["series"]
        else {}
    )
    pill_a11y = dict(pill["row_accessibility_labels"])
    if not (desktop_a11y == tui_a11y == glyph_a11y == pill_a11y):
        raise SurfaceParityError("parity_mismatch_row_a11y", "Row accessibility labels disagreed across surfaces.")

    if desktop["comparison_id"] not in text or desktop["accessibility_label"] not in text:
        raise SurfaceParityError("parity_mismatch_plain_text", "Plain-text fallback missing comparison or a11y.")
    for sel_id, a11y_label in desktop_a11y.items():
        if sel_id not in text or a11y_label not in text:
            raise SurfaceParityError("parity_mismatch_plain_text_row", f"Plain-text missing {sel_id!r}.")
