"""Declarative Glyph panel and evidence renderers for gepa-ai and Hillclimb AR-single."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import Any

from synth_code.cells import wrap_cells
from synth_code.limits import LIMITS
from synth_code.view import fit_cells
from synth_code.views import Diff, DiffKind, DiffLine, Pill, Style, StyledLine
from synth_code.views.primitives import render_content, tier_width

__all__ = [
    "GEPA_AI_EXTRA_FIELDS",
    "render_ar_single_evidence",
    "render_ar_single_spec",
    "render_ar_single_widget",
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
_PENDING_DISPOSITIONS = frozenset({"queued_for_rerun", "needs_rerun", "pending", "awaiting_reply", "escalated", "quota_paused"})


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
    if "?" in (low, high):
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
    low, high = held_out.get("ci_low"), held_out.get("ci_high")
    if low is None or high is None:
        return "No recommendation · no CI"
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
            parts.append(f"Objective {objective}")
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


# ---------------------------------------------------------------- Hillclimb AR-single


def _ar_single_incumbent_line(state: dict[str, Any], selected: str | None) -> StyledLine:
    inc = state.get("incumbent")
    if not isinstance(inc, dict):
        return StyledLine("Incumbent unavailable", Style.MUTED)
    inc_id = inc["id"]
    score = _measurement(inc.get("score"))
    split = f" ({inc['split']})" if inc.get("split") else ""
    style = Style.SELECTED if inc_id == selected else Style.NORMAL
    return StyledLine(f"Incumbent {_short_id(inc_id)} {score}{split}", style, inc_id)


def render_ar_single_spec(data: dict[str, Any], context, *, compact: bool) -> Iterator[StyledLine]:
    spec = data["spec"]
    state = data.get("ar_single") or {}
    title = f"{spec['icon']} {spec['name']}"
    role = Style(spec["role"])
    lifecycle = _format_label(state.get("lifecycle"), "Waiting")
    if compact:
        stage = _format_label(state.get("stage"), "stage ?")
        inc = state.get("incumbent")
        inc_text = (
            f"{_short_id(inc['id'])} {_measurement(inc.get('score'))}"
            if isinstance(inc, dict)
            else "incumbent ?"
        )
        pill = Pill(f"{title} · {stage} · {inc_text}", (state.get("lifecycle") or "waiting"))
        for index, line in enumerate(render_content(pill, context)):
            styled = StyledLine(line.text, role, line.key) if index == 0 else line
            yield from _wrap_line(styled, context.columns)
        return

    tier = "96" if tier_width(context) >= _WIDE_COLUMNS else "80" if tier_width(context) >= _STANDARD_COLUMNS else "48"
    fields = spec["tiers"][tier]
    yield from _wrap_line(StyledLine(f"{title}  ·  {lifecycle}", role), context.columns)

    for field in fields:
        if field == "stage":
            stage = _format_label(state.get("stage"), "unavailable")
            style = Style.MUTED if not state.get("stage") else Style.HEADING
            yield from _wrap_line(StyledLine(f"Stage {stage}", style), context.columns)
        elif field == "hypothesis":
            hyp = state.get("hypothesis")
            if hyp:
                yield from _wrap_line(StyledLine(f"Hypothesis: {hyp}"), context.columns)
            else:
                yield from _wrap_line(StyledLine("Hypothesis unavailable", Style.MUTED), context.columns)
        elif field == "incumbent":
            yield from _wrap_line(_ar_single_incumbent_line(state, context.selected_key), context.columns)
        elif field == "pending decision":
            decision = state.get("next_decision")
            if decision:
                yield from _wrap_line(StyledLine(f"Next decision: {decision}", Style.WARNING), context.columns)
            else:
                yield from _wrap_line(StyledLine("Next decision none pending", Style.MUTED), context.columns)
        elif field == "plan status":
            plan = state.get("plan_status")
            text = f"Plan {_format_label(plan)}"
            yield from _wrap_line(StyledLine(text, _disposition_style(plan)), context.columns)
        elif field == "critic disposition":
            worker = _format_label(state.get("worker_disposition"), "?")
            critic = _format_label(state.get("critic_disposition"), "?")
            style = _disposition_style(state.get("critic_disposition"))
            yield from _wrap_line(
                StyledLine(f"Worker {worker} · Critic {critic}", style), context.columns
            )
        elif field == "consult escalations":
            count = state.get("consult_escalations")
            if count is None:
                yield from _wrap_line(StyledLine("Consult escalations ?", Style.MUTED), context.columns)
            else:
                style = Style.WARNING if count > 0 else Style.NORMAL
                yield from _wrap_line(StyledLine(f"Consult escalations {count}", style), context.columns)
        elif field == "held-out":
            held = state.get("held_out")
            yield from _wrap_line(_format_held_out(held, state.get("lifecycle")), context.columns)
            rec = _held_out_recommendation(held)
            if rec is not None:
                yield from _wrap_line(StyledLine(rec), context.columns)
        elif field == "meters":
            yield from _render_meters(state.get("meters"), context.columns)


def render_ar_single_widget(widget: str, data: dict[str, Any], context) -> Iterator[StyledLine]:
    state = data.get("ar_single") or {}
    if widget == "project-timeline":
        timeline = state.get("timeline")
        if timeline is None:
            yield from _wrap_line(StyledLine("Project timeline unavailable", Style.MUTED), context.columns)
            return
        if not timeline:
            yield from _wrap_line(StyledLine("Project timeline empty", Style.MUTED), context.columns)
            return
        yield StyledLine("Project timeline", Style.HEADING)
        shown = _row_budget(context)
        for entry in timeline[-shown:]:
            status = _format_label(entry["status"])
            detail = f" · {entry['detail']}" if entry.get("detail") else ""
            yield from _wrap_line(
                StyledLine(f"{entry['stage']} · {status}{detail}", _disposition_style(entry["status"])),
                context.columns,
            )
    elif widget == "critic-review":
        critic = state.get("critic_disposition")
        summary = state.get("critic_summary")
        notes = state.get("consult_notes") or ()
        yield StyledLine("Critic review", Style.HEADING)
        if not critic and not summary:
            yield from _wrap_line(StyledLine("Critic review unavailable", Style.MUTED), context.columns)
        else:
            head = f"Verdict {_format_label(critic)}"
            if summary:
                head = f"{head} · {summary}"
            yield from _wrap_line(StyledLine(head, _disposition_style(critic)), context.columns)
        for note in notes[:_ROWS_NARROW]:
            yield from _wrap_line(StyledLine(f"Consult: {note}", Style.WARNING), context.columns)
    elif widget == "experiment-ledger":
        experiments = state.get("experiments")
        if experiments is None:
            yield from _wrap_line(StyledLine("Experiment log unavailable", Style.MUTED), context.columns)
            return
        if not experiments:
            yield from _wrap_line(StyledLine("Experiment log 0 entries", Style.MUTED), context.columns)
            return
        yield StyledLine("Experiment log", Style.HEADING)
        shown = _row_budget(context)
        for exp in experiments[-shown:]:
            exp_id = exp["id"]
            disp = _format_label(exp["disposition"])
            parts = [_short_id(exp_id), disp]
            if exp.get("change"):
                parts.append(exp["change"])
            if exp.get("evaluation"):
                parts.append(exp["evaluation"])
            style = Style.SELECTED if exp_id == context.selected_key else _disposition_style(exp["disposition"])
            yield from _wrap_line(StyledLine(" · ".join(parts), style, exp_id), context.columns)


def render_ar_single_evidence(data: dict[str, Any], context) -> Iterator[StyledLine]:
    state = data.get("ar_single") or {}
    experiments = state.get("experiments") or ()
    selected = context.selected_key
    matched = None
    if selected:
        matched = next((row for row in experiments if row.get("id") == selected), None)
    if matched is None and experiments and not selected:
        matched = experiments[-1]
    target_id = selected or (matched["id"] if matched else None) or (
        state["incumbent"]["id"] if isinstance(state.get("incumbent"), dict) else None
    )
    yield from _wrap_line(
        StyledLine(f"◇ Evidence · {_short_id(target_id) if target_id else 'latest'}", Style.HEADING),
        context.columns,
    )

    # 1. Decision rationale & evidence
    yield StyledLine("Decision rationale", Style.HEADING)
    if matched is not None:
        disp = _format_label(matched["disposition"])
        yield from _wrap_line(
            StyledLine(f"{_short_id(matched['id'])} · {disp}", _disposition_style(matched["disposition"])),
            context.columns,
        )
        if matched.get("change"):
            yield from _wrap_line(StyledLine(f"Change: {matched['change']}"), context.columns)
        if matched.get("evaluation"):
            yield from _wrap_line(StyledLine(f"Evaluated: {matched['evaluation']}"), context.columns)
        if matched.get("rationale"):
            yield from _wrap_line(StyledLine(f"Rationale: {matched['rationale']}"), context.columns)
        else:
            yield from _wrap_line(StyledLine("Decision rationale unavailable", Style.MUTED), context.columns)
        for ref in matched.get("evidence_refs") or ():
            yield from _wrap_line(StyledLine(f"Evidence: {ref}", Style.MUTED), context.columns)
    else:
        yield from _wrap_line(StyledLine("Experiment record unavailable", Style.MUTED), context.columns)

    # 2. Plan & policy diffs
    yield from _render_diff_section(
        "Plan diff",
        matched.get("plan_diff") if matched else None,
        "Plan diff unavailable",
        context,
    )
    yield from _render_diff_section(
        "Policy diff",
        matched.get("policy_diff") if matched else None,
        "Policy diff unavailable",
        context,
    )

    # 3. Evaluator results & held-out CI
    yield StyledLine("Evaluator results", Style.HEADING)
    results = matched.get("evaluator_results") if matched else None
    if results:
        for row in results:
            split = f" ({row['split']})" if row.get("split") else ""
            val = _measurement(row.get("value"))
            base = _measurement(row.get("baseline"))
            signed, style = _signed_delta(row.get("delta"))
            yield from _wrap_line(
                StyledLine(f"{row['metric']}{split} · {val} vs {base} · Δ {signed}", style),
                context.columns,
            )
    else:
        yield from _wrap_line(StyledLine("Evaluator results unavailable", Style.MUTED), context.columns)
    yield from _wrap_line(_format_held_out(state.get("held_out"), state.get("lifecycle")), context.columns)
    rec = _held_out_recommendation(state.get("held_out"))
    if rec is not None:
        yield from _wrap_line(StyledLine(rec), context.columns)

    # 4. Critic & consult feedback
    yield StyledLine("Critic & consult feedback", Style.HEADING)
    critic_fb = matched.get("critic_feedback") if matched else None
    consult_fb = matched.get("consult_feedback") if matched else None
    if critic_fb:
        yield from _wrap_line(StyledLine(f"Critic: {critic_fb}"), context.columns)
    else:
        yield from _wrap_line(StyledLine("Critic feedback unavailable", Style.MUTED), context.columns)
    if consult_fb:
        yield from _wrap_line(StyledLine(f"Consult: {consult_fb}", Style.WARNING), context.columns)
    else:
        yield from _wrap_line(StyledLine("Consult feedback unavailable", Style.MUTED), context.columns)
