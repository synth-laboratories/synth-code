"""Declarative Glyph panel and evidence renderers for Hillclimb AR-single.

The gepa-ai renderers and the shared helpers live in ``synth_code_plugins._sdk.optimizer_render``
(SYN-6630); this module re-exports them for the Glyph pack's specs.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from synth_code.labels import said_words
from synth_code.views import Pill, Style, StyledLine
from synth_code.views.primitives import render_content, tier_width

from synth_code_plugins._sdk.optimizer_render import (
    _ROWS_NARROW,
    _STANDARD_COLUMNS,
    _WIDE_COLUMNS,
    GEPA_AI_EXTRA_FIELDS,
    _disposition_style,
    _format_held_out,
    _format_label,
    _format_micros,
    _held_out_recommendation,
    _measurement,
    _render_diff_section,
    _render_meters,
    _row_budget,
    _run_state,
    _short_id,
    _signed_delta,
    _wrap_line,
    interval_consistent,
    render_gepa_ai_evidence_sections,
    render_gepa_ai_field,
    render_gepa_ai_frontier,
)

__all__ = [
    "GEPA_AI_EXTRA_FIELDS",
    "_STANDARD_COLUMNS",
    "_WIDE_COLUMNS",
    "_disposition_style",
    "_format_held_out",
    "_format_label",
    "_format_micros",
    "_held_out_recommendation",
    "_measurement",
    "_render_meters",
    "_row_budget",
    "_short_id",
    "_signed_delta",
    "_wrap_line",
    "interval_consistent",
    "render_ar_single_evidence",
    "render_ar_single_spec",
    "render_ar_single_widget",
    "render_gepa_ai_evidence_sections",
    "render_gepa_ai_field",
    "render_gepa_ai_frontier",
]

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
    lifecycle = _run_state(state)
    if compact:
        stage = _format_label(state.get("stage"), "stage ?")
        inc = state.get("incumbent")
        inc_text = (
            f"{_short_id(inc['id'])} {_measurement(inc.get('score'))}"
            if isinstance(inc, dict)
            else "incumbent ?"
        )
        pill = Pill(f"{title} · {stage} · {inc_text}", lifecycle.lower() if state.get("heard_at") else state.get("lifecycle") or "waiting")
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
                StyledLine(f"{said_words(entry['stage'])} · {status}{detail}", _disposition_style(entry["status"])),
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
