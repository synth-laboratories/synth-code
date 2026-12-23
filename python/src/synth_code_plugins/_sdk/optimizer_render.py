"""Optimizer panel renderers shared by bundled packs: gepa-ai run/evidence sections and the
row, diff, held-out and meter helpers the Glyph pack's AR-single views also use (SYN-6630).

Packs never import each other; the gepa-ai pack and the Glyph pack both read these from here."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import Any

from synth_code.approval_marks import local_clock
from synth_code.cells import wrap_cells
from synth_code.limits import LIMITS
from synth_code.view import fit_cells
from synth_code.views import Diff, DiffKind, DiffLine, Style, StyledLine
from synth_code.views.primitives import render_content, tier_width

__all__ = [
    "GEPA_AI_EXTRA_FIELDS",
    "interval_consistent",
    "render_gepa_ai_evidence_sections",
    "render_gepa_ai_field",
    "render_gepa_ai_frontier",
]

GEPA_AI_EXTRA_FIELDS = frozenset({"evaluations", "active candidates", "splits"})

_WIDE_COLUMNS = 96
_STANDARD_COLUMNS = 80
_ROWS_NARROW = LIMITS.glyph_optimizer_rows_narrow
_ROWS_STANDARD = LIMITS.glyph_optimizer_rows_standard
_ROWS_WIDE = LIMITS.glyph_optimizer_rows_wide

_POSITIVE_DISPOSITIONS = frozenset({"kept", "accept", "accepted", "approved", "promote", "promoted", "completed"})
_NEGATIVE_DISPOSITIONS = frozenset({"rejected", "failed", "invalid", "blocked", "error", "denied"})
_PENDING_DISPOSITIONS = frozenset({"queued_for_rerun", "needs_rerun", "pending", "awaiting_reply", "escalated", "quota_paused", "stale"})


def _row_budget(context) -> int:
    width = tier_width(context)
    if width >= _WIDE_COLUMNS:
        return _ROWS_WIDE
    if width >= _STANDARD_COLUMNS:
        return _ROWS_STANDARD
    return _ROWS_NARROW


def _measurement(value: object) -> str:
    return "?" if value is None else format(value, ".4g").replace("-", "−")


def _signed_delta(delta: float | None) -> tuple[str, Style]:
    if delta is None:
        return "?", Style.MUTED
    formatted = _measurement(delta)
    if delta > 0:
        return "+" + formatted, Style.ADDED
    if delta < 0:
        return formatted, Style.ERROR
    return formatted, Style.NORMAL


def _short_id(value: str | None) -> str:
    if not value:
        return "?"
    digest = value.removeprefix("sha256:")
    if digest != value and len(digest) > 8:
        return f"{digest[:8]}…"
    if len(value) > 16:
        return f"{value[:12]}…"
    return value


def _disposition_style(disposition: str | None) -> Style:
    if not disposition:
        return Style.MUTED
    low = disposition.lower()
    if low in _POSITIVE_DISPOSITIONS or "accept" in low or "promot" in low or "approv" in low:
        return Style.ADDED
    if low in _NEGATIVE_DISPOSITIONS or "reject" in low or "fail" in low or "block" in low or "invalid" in low:
        return Style.ERROR
    if low in _PENDING_DISPOSITIONS or "rerun" in low or "escalat" in low or "quota" in low or "await" in low:
        return Style.WARNING
    return Style.NORMAL


def _format_label(raw: str | None, fallback: str = "unavailable") -> str:
    if not raw:
        return fallback
    return raw.replace("_", " ").capitalize()


def _run_state(state: dict[str, Any]) -> str:
    """The run's state, and for a run nobody hears from any more, since when."""
    label = _format_label(state.get("lifecycle"), "Waiting")
    heard = local_clock(state.get("heard_at"))
    return f"{label} since {heard}" if heard else label


def _wrap_line(line: StyledLine, columns: int) -> Iterator[StyledLine]:
    if columns <= 0 or fit_cells(line.text, columns) == line.text:
        yield line
        return
    emitted = False
    if " · " in line.text:
        row = ""
        for field in line.text.split(" · "):
            for part in wrap_cells(field, columns):
                packed = f"{row} · {part}" if row else part
                if fit_cells(packed, columns) == packed:
                    row = packed
                    continue
                if row:
                    yield StyledLine(row, line.style, line.key if not emitted else None)
                    emitted = True
                row = part
        if row:
            yield StyledLine(row, line.style, line.key if not emitted else None)
        return
    for index, part in enumerate(wrap_cells(line.text, columns)):
        yield StyledLine(part, line.style, line.key if index == 0 else None)


def _format_micros(micros: int) -> str:
    dollars, remainder = divmod(micros, 1_000_000)
    return f"${dollars}.{remainder:06d}".rstrip("0").rstrip(".")


def _format_duration(seconds: float) -> str:
    if seconds >= 3600:
        return f"{seconds / 3600:.2g}h"
    if seconds >= 60:
        return f"{seconds / 60:.2g}m"
    return f"{_measurement(seconds)}s"


def _parse_diff(title: str, raw_lines: list[str]) -> Diff:
    parsed = []
    for line in raw_lines:
        if line.startswith("+"):
            parsed.append(DiffLine(DiffKind.ADD, line[1:]))
        elif line.startswith("-"):
            parsed.append(DiffLine(DiffKind.REMOVE, line[1:]))
        elif line.startswith(" "):
            parsed.append(DiffLine(DiffKind.CONTEXT, line[1:]))
        else:
            parsed.append(DiffLine(DiffKind.CONTEXT, line))
    return Diff(title, tuple(parsed))


def _render_diff_section(title: str, raw_diff: list[str] | None, unavailable: str, context) -> Iterator[StyledLine]:
    if raw_diff:
        diff_ctx = replace(context, rows=max(context.rows, len(raw_diff) + 2))
        for line in render_content(_parse_diff(title, raw_diff), diff_ctx):
            yield from _wrap_line(line, context.columns)
    else:
        yield from _wrap_line(StyledLine(title, Style.HEADING), context.columns)
        yield from _wrap_line(StyledLine(unavailable, Style.MUTED), context.columns)


def interval_consistent(held):
    low, high = held.get("ci_low"), held.get("ci_high")
    if low is None or high is None or low > high:
        return False
    if held.get("ci_method") == "paired_t_95_gepa_live_v1":
        mean = held.get("mean_delta")
        return (held.get("pairs") or 0) >= 2 and mean is not None and low <= mean <= high
    return True


def _format_held_out(held_out: dict[str, Any] | None, lifecycle: str | None) -> StyledLine:
    if held_out is None:
        waiting = lifecycle in {"running", "paused", "queued"}
        return StyledLine(
            "Held-out evaluation pending" if waiting else "Held-out result unavailable",
            Style.MUTED,
        )
    mean_val = _measurement(held_out.get("mean_delta"))
    low = _measurement(held_out.get("ci_low"))
    high = _measurement(held_out.get("ci_high"))
    if not interval_consistent(held_out):
        interval = "CI unavailable"
    elif held_out.get("ci_method"):
        interval = f"95% CI [{low}, {high}] ({held_out['ci_method']})"
    else:
        interval = f"CI [{low}, {high}] (method unavailable)"
    pairs = held_out.get("pairs")
    coverage = f"{pairs} {'pair' if pairs == 1 else 'pairs'}" if pairs is not None else "Pair count unavailable"
    return StyledLine(f"Held-out Δ {mean_val} · {interval} · {coverage}")


def _held_out_recommendation(held_out: dict[str, Any] | None) -> str | None:
    if held_out is None:
        return None
    low = held_out.get("ci_low")
    if not interval_consistent(held_out):
        return "Policy promotion · CI unavailable"
    return "Recommend promote candidate" if low > 0 else "Recommend keep seed"


def _render_meter(meter: dict[str, Any]) -> StyledLine:
    """Format one resource meter with its own explicit unit and provenance; never mix units."""
    unit = meter["unit"]
    source = meter["source"]
    label = meter.get("label") or meter.get("id") or {
        "USD": "USD",
        "quota_pct": "Quota",
        "wall_seconds": "Wall-clock",
        "gpu_hours": "GPU-hours",
    }[unit]
    value = meter.get("value")
    budget = meter.get("budget")
    reset_at = meter.get("reset_at")
    unpriced = meter.get("unpriced_ops")
    if source == "in_doubt":
        return StyledLine(f"{label} in doubt ({unit})", Style.WARNING)
    if source == "unknown":
        extra = f" ({unpriced} unpriced ops)" if isinstance(unpriced, int) and unpriced > 0 else ""
        return StyledLine(f"{label} unknown{extra} ({unit})", Style.WARNING)
    if source == "unavailable" or value is None:
        return StyledLine(f"{label} unavailable ({unit})", Style.MUTED)
    if unit == "USD":
        val_text = f"${_measurement(value)}"
        cap_text = f" / ${_measurement(budget)}" if budget is not None else ""
    elif unit == "quota_pct":
        val_text = f"{_measurement(value)}%"
        cap_text = f" / {_measurement(budget)}%" if budget is not None else ""
    elif unit == "wall_seconds":
        val_text = _format_duration(float(value))
        cap_text = f" / {_format_duration(float(budget))}" if budget is not None else ""
    else:
        val_text = f"{_measurement(value)} GPUh"
        cap_text = f" / {_measurement(budget)} GPUh" if budget is not None else ""
    parts = [f"{label} {val_text}{cap_text}", source]
    if reset_at:
        parts.append(f"reset {reset_at}")
    style = Style.WARNING if source == "estimate" else Style.NORMAL
    return StyledLine(" · ".join(parts), style)


def _render_meters(meters: list[dict[str, Any]] | None, columns: int) -> Iterator[StyledLine]:
    if meters is None:
        yield from _wrap_line(StyledLine("Resource meters unavailable", Style.MUTED), columns)
        return
    if not meters:
        yield from _wrap_line(StyledLine("Resource meters none recorded", Style.MUTED), columns)
        return
    for meter in meters:
        yield from _wrap_line(_render_meter(meter), columns)


# ---------------------------------------------------------------- standalone gepa-ai


def render_gepa_ai_field(field: str, progress: dict[str, Any], columns: int) -> Iterator[StyledLine]:
    if field == "evaluations":
        budget = progress.get("eval_budget")
        used = budget.get("used") if isinstance(budget, dict) else progress.get("rollouts_completed")
        total = budget.get("total") if isinstance(budget, dict) else None
        iteration = progress.get("iteration")
        if used is None:
            text = "Evaluations unavailable"
            style = Style.MUTED
        elif total is not None:
            text = f"Evaluations {used}/{total}"
            style = Style.NORMAL
        else:
            text = f"Evaluations {used} / budget unavailable"
            style = Style.NORMAL
        if iteration is not None:
            text += f" · Iter {iteration}"
        yield from _wrap_line(StyledLine(text, style), columns)
        return
    if field == "active candidates":
        active = progress.get("active_candidates")
        frontier = progress.get("frontier")
        if active is None:
            yield from _wrap_line(StyledLine("Active candidates unavailable", Style.MUTED), columns)
            return
        parts = [f"Active candidates {active}"]
        if isinstance(frontier, list):
            parts.append(f"Frontier {len(frontier)}")
        yield from _wrap_line(StyledLine(" · ".join(parts)), columns)
        return
    if field == "splits":
        objective = progress.get("objective_name")
        splits = progress.get("splits")
        if objective is None and not isinstance(splits, dict):
            yield from _wrap_line(StyledLine("Objective & splits unavailable", Style.MUTED), columns)
            return
        parts = []
        if objective:
            label = "highest mean validation score" if objective == "valset_mean" else objective
            parts.append(f"Objective {label}")
        if isinstance(splits, dict):
            present = splits.get("present") or []
            parts.append(
                f"Splits {', '.join(present)}" if present else "Splits none observed"
            )
        yield from _wrap_line(StyledLine(" · ".join(parts)), columns)
        if isinstance(splits, dict) and splits.get("missing"):
            missing = ", ".join(splits["missing"])
            yield from _wrap_line(StyledLine(f"Missing splits: {missing}", Style.WARNING), columns)


def render_gepa_ai_frontier(progress: dict[str, Any], context) -> Iterator[StyledLine]:
    frontier = progress.get("frontier")
    if frontier is None:
        yield from _wrap_line(StyledLine("Candidate frontier unavailable", Style.MUTED), context.columns)
        return
    if not frontier:
        yield from _wrap_line(StyledLine("Candidate frontier empty", Style.MUTED), context.columns)
        return
    yield StyledLine("Candidate frontier", Style.HEADING)
    shown = _row_budget(context)
    for row in frontier[:shown]:
        cand_id = row["id"]
        score = _measurement(row.get("score"))
        parent = row.get("parent")
        origin = f"parent {_short_id(parent)}" if parent else "seed (no parent)"
        style = Style.SELECTED if cand_id == context.selected_key else Style.NORMAL
        yield from _wrap_line(
            StyledLine(f"{_short_id(cand_id)} · {score} · {origin}", style, cand_id),
            context.columns,
        )
    if len(frontier) > shown:
        yield from _wrap_line(
            StyledLine(f"… {len(frontier) - shown} more frontier candidates", Style.MUTED),
            context.columns,
        )


def render_gepa_ai_evidence_sections(
    progress: dict[str, Any], matched: dict[str, Any] | None, selected: str | None, context
) -> Iterator[StyledLine]:
    """Render gepa-ai per-example validation deltas, evaluator feedback, and missing split/lineage notices."""
    has_gepa_ai = (
        isinstance(progress.get("splits"), dict)
        or progress.get("objective_name") is not None
        or progress.get("frontier") is not None
        or (matched is not None and ("example_deltas" in matched or "feedback" in matched))
    )
    if not has_gepa_ai:
        return

    # Explicit unavailable lineage check when a frontier candidate has no lineage row (e.g. seed c0)
    # or when a lineage row names a parent that is absent from the candidate archive.
    if matched is None and selected:
        frontier_match = next(
            (row for row in (progress.get("frontier") or ()) if row.get("id") == selected),
            None,
        )
        if frontier_match is not None:
            score = _measurement(frontier_match.get("score"))
            yield from _wrap_line(
                StyledLine(
                    f"Lineage unavailable · {_short_id(selected)} (score {score}, no parent)",
                    Style.MUTED,
                ),
                context.columns,
            )
    elif matched is not None and (
        matched.get("parent") is None or matched.get("lineage_status") == "parent_unavailable"
    ):
        yield from _wrap_line(
            StyledLine("Parent lineage unavailable", Style.WARNING), context.columns
        )

    # Explicit missing splits notice.
    splits = progress.get("splits")
    if isinstance(splits, dict):
        val_split = splits.get("validation") or "valset"
        missing = splits.get("missing") or []
        if missing:
            yield from _wrap_line(
                StyledLine(f"Missing splits: {', '.join(missing)}", Style.WARNING),
                context.columns,
            )
    else:
        val_split = "valset"

    # Per-example validation gains / regressions against parent.
    yield from _wrap_line(
        StyledLine(f"Per-example deltas ({val_split})", Style.HEADING), context.columns
    )
    deltas = matched.get("example_deltas") if matched is not None else None
    if deltas:
        gains = sum(1 for row in deltas if row.get("delta") is not None and row["delta"] > 0)
        regressions = sum(1 for row in deltas if row.get("delta") is not None and row["delta"] < 0)
        unchanged = len(deltas) - gains - regressions
        summary_style = Style.ADDED if gains > regressions else Style.ERROR if regressions > gains else Style.NORMAL
        yield from _wrap_line(
            StyledLine(f"Gains {gains} · Regressions {regressions} · Unchanged {unchanged}", summary_style),
            context.columns,
        )
        for row in deltas:
            signed, style = _signed_delta(row.get("delta"))
            p_val = _measurement(row.get("parent"))
            c_val = _measurement(row.get("candidate"))
            yield from _wrap_line(
                StyledLine(f"{row['example']} · {p_val} → {c_val} · Δ {signed}", style),
                context.columns,
            )
    else:
        reason = (
            "Per-example deltas unavailable (parent lineage unavailable)"
            if matched is None or matched.get("parent") is None or matched.get("lineage_status") == "parent_unavailable"
            else "Per-example deltas unavailable"
        )
        yield from _wrap_line(StyledLine(reason, Style.MUTED), context.columns)

    # Evaluator feedback.
    yield StyledLine("Evaluator feedback", Style.HEADING)
    feedback = matched.get("feedback") if matched is not None else None
    if feedback:
        for item in feedback:
            yield from _wrap_line(StyledLine(f"• {item}"), context.columns)
    else:
        yield from _wrap_line(StyledLine("Evaluator feedback unavailable", Style.MUTED), context.columns)
