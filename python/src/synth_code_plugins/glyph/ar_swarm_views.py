"""Declarative Glyph panel and evidence renderer for Hillclimb AR-swarm."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterator, Mapping
from typing import Any

from synth_code.labels import said_words
from synth_code.views import Pill, Style, StyledLine
from synth_code.views.primitives import render_content, tier_width

from .ar_evidence_join import MAX_CHANNELS_PER_ATTEMPT, match_swarm_worker
from .ar_lane_views import render_conflicts, render_lane_evidence, render_worker_lanes
from .optimizer_views import (
    _STANDARD_COLUMNS,
    _WIDE_COLUMNS,
    _disposition_style,
    _format_held_out,
    _format_label,
    _format_micros,
    _held_out_recommendation,
    _measurement,
    _render_meters,
    _row_budget,
    _run_state,
    _short_id,
    _signed_delta,
    _wrap_line,
)

__all__ = [
    "render_ar_swarm_evidence",
    "render_ar_swarm_spec",
    "render_ar_swarm_widget",
]


def _swarm_spend_lines(spend: dict[str, Any] | None, lifecycle: str | None) -> list[StyledLine]:
    if not isinstance(spend, dict):
        if lifecycle == "in_doubt":
            return [StyledLine("Spend in doubt", Style.WARNING)]
        return [StyledLine("Spend unavailable", Style.MUTED)]
    state = spend.get("state")
    unpriced = spend.get("unpriced_ops")
    receipt = spend.get("receipt_micros")
    estimate = spend.get("estimate_micros")
    budget = spend.get("budget_micros")
    lines: list[StyledLine] = []
    if state == "in_doubt" or (receipt is None and lifecycle == "in_doubt"):
        lines.append(StyledLine("Spend in doubt", Style.WARNING))
    elif state == "unknown" or (isinstance(unpriced, int) and unpriced > 0):
        extra = f" ({unpriced} unpriced ops)" if isinstance(unpriced, int) and unpriced > 0 else ""
        lines.append(StyledLine(f"Spend unknown{extra}", Style.WARNING))
    elif receipt is None:
        lines.append(StyledLine("Spend receipts unavailable", Style.MUTED))
    else:
        cap = f" / {_format_micros(budget)}" if budget is not None else ""
        lines.append(StyledLine(f"Spend {_format_micros(receipt)}{cap} (receipt)"))
    if estimate is not None:
        lines.append(StyledLine(f"Estimated spend {_format_micros(estimate)} (estimate)", Style.WARNING))
    return lines


def render_ar_swarm_spec(data: dict[str, Any], context, *, compact: bool) -> Iterator[StyledLine]:
    spec = data["spec"]
    state = data.get("ar_swarm") or {}
    title = f"{spec['icon']} {spec['name']}"
    role = Style(spec["role"])
    lifecycle = _run_state(state)
    inc = state.get("shared_incumbent")
    awaiting = state.get("awaiting_researcher")
    if compact:
        inc_text = (
            f"{_short_id(inc['id'])} {_measurement(inc.get('score'))}"
            if isinstance(inc, dict)
            else "incumbent ?"
        )
        await_text = f"awaiting {len(awaiting)}" if isinstance(awaiting, list) else "awaiting ?"
        pill = Pill(f"{title} · {inc_text} · {await_text}", lifecycle.lower() if state.get("heard_at") else state.get("lifecycle") or "waiting")
        for index, line in enumerate(render_content(pill, context)):
            styled = StyledLine(line.text, role, line.key) if index == 0 else line
            yield from _wrap_line(styled, context.columns)
        return

    tier = "96" if tier_width(context) >= _WIDE_COLUMNS else "80" if tier_width(context) >= _STANDARD_COLUMNS else "48"
    fields = spec["tiers"][tier]
    yield from _wrap_line(StyledLine(f"{title}  ·  {lifecycle}", role), context.columns)

    yield from _checkpoint_rows(state, context.columns)
    if state.get("source_id"):
        yield from _wrap_line(StyledLine(f"Source: {state['source_id']}", Style.MUTED), context.columns)
    counts = state.get("evidence_counts")
    if isinstance(counts, dict) and type(counts.get("total")) is int:
        summary_parts = [f"Attempts {counts['total']}"]
        for key, label in (
            ("passed", "passed"),
            ("failed", "failed"),
            ("error", "error"),
            ("cancelled", "cancelled"),
            ("pending", "pending"),
            ("in_doubt", "in doubt"),
        ):
            val = counts.get(key)
            if type(val) is int and val > 0:
                summary_parts.append(f"{val} {label}")
        yield from _wrap_line(StyledLine(" · ".join(summary_parts), Style.MUTED), context.columns)

    for field in fields:
        if field == "incumbent":
            if isinstance(inc, dict):
                inc_id = inc["id"]
                owner = f" ({inc['worker']})" if inc.get("worker") else ""
                style = Style.SELECTED if inc_id == context.selected_key else Style.NORMAL
                yield from _wrap_line(
                    StyledLine(f"Shared incumbent {_short_id(inc_id)} {_measurement(inc.get('score'))}{owner}", style, inc_id),
                    context.columns,
                )
            else:
                yield from _wrap_line(StyledLine("Shared incumbent unavailable", Style.MUTED), context.columns)
        elif field == "next decision":
            decision = state.get("next_decision")
            yield from _wrap_line(
                StyledLine(f"Next decision: {decision}", Style.WARNING)
                if decision
                else StyledLine("Next decision none pending", Style.MUTED),
                context.columns,
            )
        elif field == "blocked work":
            blocked = state.get("blocked_work")
            if blocked is None:
                yield from _wrap_line(StyledLine("Blocked work ?", Style.MUTED), context.columns)
            elif not blocked:
                yield from _wrap_line(StyledLine("Blocked work 0"), context.columns)
            else:
                lead = blocked[0]
                yield from _wrap_line(
                    StyledLine(f"Blocked work {len(blocked)} · {_short_id(lead['id'])}: {said_words(lead['reason'])}", Style.ERROR),
                    context.columns,
                )
        elif field == "awaiting researcher":
            if awaiting is None:
                yield from _wrap_line(StyledLine("Awaiting researcher ?", Style.MUTED), context.columns)
            elif not awaiting:
                yield from _wrap_line(StyledLine("Awaiting researcher 0"), context.columns)
            else:
                lead = awaiting[0]
                yield from _wrap_line(
                    StyledLine(
                        f"Awaiting researcher {len(awaiting)} · {_short_id(lead['id'])}: {lead['summary']}",
                        Style.WARNING,
                    ),
                    context.columns,
                )
        elif field == "reported spend":
            for line in _swarm_spend_lines(state.get("spend"), state.get("lifecycle")):
                yield from _wrap_line(line, context.columns)
        elif field == "held-out":
            held = state.get("held_out")
            yield from _wrap_line(_format_held_out(held, state.get("lifecycle")), context.columns)
            rec = _held_out_recommendation(held)
            if rec is not None:
                yield from _wrap_line(StyledLine(rec), context.columns)
        elif field == "meters":
            yield from _render_meters(state.get("meters"), context.columns)


def render_ar_swarm_widget(widget: str, data: dict[str, Any], context) -> Iterator[StyledLine]:
    state = data.get("ar_swarm") or {}
    if widget == "worker-lanes":
        yield from render_worker_lanes(state, context)
    elif widget == "swarm-conflicts":
        yield from render_conflicts(state.get("conflicts"), context)
    elif widget == "swarm-dock":
        workers = state.get("workers")
        if workers is None:
            yield from _wrap_line(StyledLine("Swarm lanes unavailable", Style.MUTED), context.columns)
            return
        if not workers:
            yield from _wrap_line(StyledLine("Swarm lanes 0 active", Style.MUTED), context.columns)
            return
        yield StyledLine("Swarm lanes", Style.HEADING)
        grouped: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
        for worker in workers:
            grouped.setdefault(worker["role"], []).append(worker)
        remaining = _row_budget(context)
        for role_name, members in grouped.items():
            if remaining <= 0:
                break
            yield from _wrap_line(StyledLine(f"Role: {role_name} ({len(members)})", Style.MUTED), context.columns)
            for member in members:
                if remaining <= 0:
                    break
                remaining -= 1
                worker_id = member["id"]
                status = _format_label(member["status"])
                parts = [_short_id(worker_id), status]
                if member.get("lane"):
                    parts.append(member["lane"])
                if member.get("progress_done") is not None and member.get("progress_total") is not None:
                    parts.append(f"{member['progress_done']}/{member['progress_total']}")
                if member.get("best_score") is not None:
                    parts.append(f"best {_measurement(member['best_score'])}")
                verdict = member.get("verifier_verdict")
                if isinstance(verdict, dict) and verdict.get("verdict") not in (None, "unavailable"):
                    parts.append(f"verdict {verdict['verdict']}")
                if member.get("sandbox_id"):
                    parts.append(f"sb {_short_id(member['sandbox_id'])}")
                if member.get("blocked_reason"):
                    parts.append(f"blocked: {member['blocked_reason']}")
                style = Style.SELECTED if worker_id == context.selected_key else _disposition_style(member["status"])
                yield from _wrap_line(StyledLine(" · ".join(parts), style, worker_id), context.columns)
    elif widget == "cross-member-frontier":
        frontier = state.get("frontier")
        if frontier is None:
            yield from _wrap_line(StyledLine("Cross-member frontier unavailable", Style.MUTED), context.columns)
            return
        if not frontier:
            yield from _wrap_line(StyledLine("Cross-member frontier empty", Style.MUTED), context.columns)
            return
        yield StyledLine("Cross-member frontier", Style.HEADING)
        for row in frontier[:_row_budget(context)]:
            cand_id = row["id"]
            parts = [_short_id(cand_id), _measurement(row.get("score"))]
            if row.get("worker"):
                parts.append(row["worker"])
            if row.get("matched_delta") is not None:
                signed, _ = _signed_delta(row["matched_delta"])
                parts.append(f"Δ {signed}")
            style = Style.SELECTED if cand_id == context.selected_key else Style.NORMAL
            yield from _wrap_line(StyledLine(" · ".join(parts), style, cand_id), context.columns)
    elif widget == "report-feed":
        reports = state.get("reports")
        if reports is None:
            yield from _wrap_line(StyledLine("Report feed unavailable", Style.MUTED), context.columns)
            return
        if not reports:
            yield from _wrap_line(StyledLine("Report feed 0 reports", Style.MUTED), context.columns)
            return
        yield StyledLine("Report feed", Style.HEADING)
        for report in reports[-_row_budget(context):]:
            rep_id = report["id"]
            parts = [_short_id(rep_id), _format_label(report["status"])]
            if report.get("author"):
                parts.append(report["author"])
            parts.append(report["summary"])
            if report.get("reply_state"):
                parts.append(f"reply: {report['reply_state']}")
            style = Style.SELECTED if rep_id == context.selected_key else _disposition_style(report["status"])
            yield from _wrap_line(StyledLine(" · ".join(parts), style, rep_id), context.columns)
    elif widget == "provider-health":
        providers = state.get("providers")
        if providers is None:
            yield from _wrap_line(StyledLine("Provider health unavailable", Style.MUTED), context.columns)
            return
        if not providers:
            yield from _wrap_line(StyledLine("Provider health none reported", Style.MUTED), context.columns)
            return
        yield StyledLine("Provider health", Style.HEADING)
        for prov in providers[:_row_budget(context)]:
            parts = [prov["id"], _format_label(prov["status"])]
            if prov.get("role"):
                parts.append(prov["role"])
            if prov.get("quota_pct") is not None:
                parts.append(f"{_measurement(prov['quota_pct'])}% quota")
            if prov.get("fallback"):
                parts.append(f"fallback → {prov['fallback']}")
            style = Style.WARNING if prov.get("fallback") or prov["status"] == "quota_paused" else _disposition_style(prov["status"])
            yield from _wrap_line(StyledLine(" · ".join(parts), style), context.columns)


def _match_swarm_target(state: dict[str, Any], selected: str | None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    workers = state.get("workers") or ()
    reports = state.get("reports") or ()
    if not selected:
        worker = workers[0] if workers else None
        report = None
        if worker and worker.get("decision_report_id"):
            report = next((r for r in reports if r.get("id") == worker["decision_report_id"]), None)
        if report is None and reports:
            report = reports[-1]
        return worker, report

    worker = match_swarm_worker(workers, selected)
    if worker is not None:
        rep_id = worker.get("decision_report_id")
        report = next((r for r in reports if rep_id and r.get("id") == rep_id), None)
        return worker, report

    report = next((r for r in reports if r.get("id") == selected), None)
    if report is not None:
        author = report.get("author")
        worker = next((w for w in workers if author and w.get("id") == author), None)
        return worker, report

    # Selected key may be a candidate from cross-member frontier or shared incumbent.
    frontier_row = next((f for f in (state.get("frontier") or ()) if f.get("id") == selected), None)
    if frontier_row and frontier_row.get("worker"):
        worker = next((w for w in workers if w.get("id") == frontier_row["worker"]), None)
    if worker is None:
        worker = next(
            (
                w for w in workers
                if isinstance(w.get("matched_comparison"), dict)
                and w["matched_comparison"].get("candidate") == selected
            ),
            None,
        )
    report = next((r for r in reports if r.get("candidate") == selected), None)
    if report is None and worker and worker.get("decision_report_id"):
        report = next((r for r in reports if r.get("id") == worker["decision_report_id"]), None)
    return worker, report


def _checkpoint_rows(state: dict, columns: int) -> Iterator[StyledLine]:
    for row in state.get("checkpoint_cancellations", ()):
        yield from _wrap_line(
            StyledLine(
                f"{row['worker_id']} · Cancelled {row['verification_phase']} checkpoint {row['attempt']}",
                Style.WARNING, row["evaluation_id"],
            ),
            columns,
        )
    for row in state.get("checkpoint_promotions", ()):
        yield from _wrap_line(
            StyledLine(
                f"{row['worker_id']} · Promoted · Reward {row['score']}",
                Style.ADDED, row["evaluation_id"],
            ),
            columns,
        )


def _checkpoint_evidence(state: dict, selected: str | None, columns: int, run: str | None) -> Iterator[StyledLine]:
    cancellations = state.get("checkpoint_cancellations", ())
    promotions = state.get("checkpoint_promotions", ())
    cancelled = next((row for row in cancellations if row["evaluation_id"] == selected), None)
    promoted = next((row for row in promotions if row["evaluation_id"] == selected), None)
    if cancelled is not None:
        fields = [
            ("Worker", cancelled["worker_id"]),
            ("Checkpoint", f"{cancelled['attempt']} · Cancelled ({cancelled['verification_phase']})"),
            ("Evaluation", cancelled["evaluation_id"]),
            ("Policy SHA-256", cancelled["policy_sha256"]),
            ("Operation", cancelled["operation_id"]),
            ("Source event", cancelled["source_event_seq"]),
            ("Disposition", "Not promoted"),
        ]
        for survivor in promotions:
            if survivor["worker_id"] != cancelled["worker_id"]:
                policy = (
                    "Same SHA-256" if survivor["policy_sha256"] == cancelled["policy_sha256"]
                    else survivor["policy_sha256"]
                )
                fields.extend([
                    ("Surviving worker", survivor["worker_id"]),
                    ("Surviving evaluation", survivor["evaluation_id"]),
                    ("Surviving checkpoint", survivor["attempt"]),
                    ("Surviving policy", policy),
                    ("Outcome", f"Promoted · Reward {survivor['score']}"),
                    ("Promotion source event", survivor["source_event_seq"]),
                ])
    elif promoted is not None:
        fields = [
            ("Worker", promoted["worker_id"]),
            ("Checkpoint", promoted["attempt"]),
            ("Evaluation", promoted["evaluation_id"]),
            ("Policy SHA-256", promoted["policy_sha256"]),
            ("Outcome", f"Promoted · Reward {promoted['score']}"),
            ("Promotion source event", promoted["source_event_seq"]),
        ]
    else:
        return
    yield StyledLine(f"Run · {_run_state(state)}", Style.HEADING)
    if run is not None:
        yield from _wrap_line(StyledLine(f"Run ID · {run}"), columns)
    for label, value in fields:
        yield from _wrap_line(StyledLine(f"{label} · {value}"), columns)


def render_ar_swarm_evidence(data: dict[str, Any], context) -> Iterator[StyledLine]:
    state = data.get("ar_swarm") or {}
    selected = context.selected_key
    if selected is None and (state.get("checkpoint_cancellations") or state.get("checkpoint_promotions")):
        yield from _checkpoint_rows(state, context.columns)
        return
    checkpoint = tuple(_checkpoint_evidence(state, selected, context.columns, data.get("run")))
    if checkpoint:
        yield from checkpoint
        return
    chosen = tuple(render_lane_evidence(state, selected, data.get("run"), context.columns))
    if chosen:
        yield from chosen
        return
    worker, report = _match_swarm_target(state, selected)
    heading_id = selected or (worker["id"] if worker else None) or (report["id"] if report else None)
    yield from _wrap_line(
        StyledLine(f"◇ Evidence · {_short_id(heading_id) if heading_id else 'latest'}", Style.HEADING),
        context.columns,
    )
    cancelled = state.get("lifecycle") == "cancelled"
    if cancelled:
        yield StyledLine("Run cancelled", Style.WARNING)

    # 1. Worker history
    yield StyledLine("Worker history", Style.HEADING)
    if worker is not None:
        if cancelled:
            yield from _wrap_line(
                StyledLine(f"Attempt · {worker['id']}", Style.MUTED), context.columns
            )
        meta = [f"{_short_id(worker['id'])} ({worker['role']})", _format_label(worker["status"])]
        if worker.get("lane"):
            meta.append(worker["lane"])
        if worker.get("provider"):
            meta.append(f"provider {worker['provider']}")
        yield from _wrap_line(
            StyledLine(" · ".join(meta), _disposition_style(worker["status"])), context.columns
        )
        if worker.get("blocked_reason"):
            yield from _wrap_line(
                StyledLine(f"Blocked: {worker['blocked_reason']}", Style.ERROR), context.columns
            )
        history = worker.get("history") or ()
        if history:
            for item in history:
                parts = [_short_id(item["experiment"]), _format_label(item["disposition"])]
                if item.get("score") is not None:
                    parts.append(_measurement(item["score"]))
                if item.get("summary"):
                    parts.append(item["summary"])
                yield from _wrap_line(
                    StyledLine(" · ".join(parts), _disposition_style(item["disposition"])),
                    context.columns,
                )
        else:
            yield from _wrap_line(StyledLine("Worker history unavailable", Style.MUTED), context.columns)
    else:
        yield from _wrap_line(StyledLine("Worker history unavailable", Style.MUTED), context.columns)

    # 2. Candidate comparison on matched evidence
    yield StyledLine("Matched candidate comparison", Style.HEADING)
    comp = worker.get("matched_comparison") if worker else None
    if isinstance(comp, dict):
        split = f" ({comp['split']})" if comp.get("split") else ""
        signed, style = _signed_delta(comp.get("delta"))
        yield from _wrap_line(
            StyledLine(
                f"{_short_id(comp['candidate'])} vs {_short_id(comp['baseline'])}{split} · Δ {signed}",
                style,
            ),
            context.columns,
        )
        yield from _wrap_line(
            StyledLine(
                f"Candidate {_measurement(comp.get('candidate_score'))} · Baseline {_measurement(comp.get('baseline_score'))}"
            ),
            context.columns,
        )
        matched_for_ci = {**comp, "mean_delta": comp.get("delta")}
        yield from _wrap_line(_format_held_out(matched_for_ci, state.get("lifecycle")), context.columns)
        rec = _held_out_recommendation(matched_for_ci)
        if rec is not None:
            yield from _wrap_line(StyledLine(rec), context.columns)
    else:
        yield from _wrap_line(StyledLine("Matched candidate comparison unavailable", Style.MUTED), context.columns)

    # 3. Critic verdict
    yield StyledLine("Critic verdict", Style.HEADING)
    verdict = worker.get("critic_verdict") if worker else None
    if isinstance(verdict, dict):
        parts = [_format_label(verdict["verdict"])]
        if verdict.get("critic"):
            parts.append(f"by {verdict['critic']}")
        yield from _wrap_line(
            StyledLine(" · ".join(parts), _disposition_style(verdict["verdict"])), context.columns
        )
        if verdict.get("reason"):
            yield from _wrap_line(StyledLine(f"Reason: {said_words(verdict['reason'])}"), context.columns)
    else:
        yield from _wrap_line(StyledLine("Critic verdict unavailable", Style.MUTED), context.columns)

    # 4. Report / request that led to decision
    yield StyledLine("Decision report", Style.HEADING)
    if report is not None:
        header = [_short_id(report["id"]), _format_label(report["status"])]
        if report.get("author"):
            header.append(report["author"])
        yield from _wrap_line(
            StyledLine(" · ".join(header), _disposition_style(report["status"])), context.columns
        )
        if report.get("request"):
            yield from _wrap_line(StyledLine(f"Request: {report['request']}"), context.columns)
        yield from _wrap_line(StyledLine(f"Summary: {report['summary']}"), context.columns)
        if report.get("reply_state") or report.get("reply_action"):
            reply = " · ".join(filter(None, (report.get("reply_state"), report.get("reply_action"))))
            yield from _wrap_line(StyledLine(f"Reply loop: {reply}", Style.WARNING), context.columns)
    else:
        yield from _wrap_line(StyledLine("Decision report unavailable", Style.MUTED), context.columns)

    # 5. Joined source-qualified identity, hypothesis, verifier verdict, output channels, and usage
    yield from _render_joined_evidence(data, state, worker, context.columns)


def _fmt_int(value: object) -> str:
    return str(value) if type(value) is int else "unavailable"


def _render_joined_evidence(
    data: Mapping[str, Any], state: Mapping[str, Any], worker: Mapping[str, Any] | None, columns: int,
) -> Iterator[StyledLine]:
    source_id = state.get("source_id") or data.get("source")
    run_id = data.get("run")
    yield StyledLine("Identity", Style.HEADING)
    for label, val in (
        ("Source", source_id),
        ("Run", run_id),
        ("Experiment", worker.get("experiment_id") if worker else None),
        ("Attempt", worker.get("attempt_id") if worker else None),
        ("Sandbox", worker.get("sandbox_id") if worker else None),
    ):
        line = f"{label}: {val}" if val else f"{label}: unavailable"
        yield from _wrap_line(StyledLine(line, Style.NORMAL if val else Style.MUTED), columns)
    if worker:
        for label, key in (("Harbor trial", "harbor_trial_id"), ("Containers rollout", "container_rollout_id")):
            if isinstance(identity := worker.get(key), str):
                yield from _wrap_line(StyledLine(f"{label}: {identity}", Style.MUTED), columns)
        for ref in worker.get("producer_refs") or ():
            yield from _wrap_line(StyledLine(f"Producer: {ref}", Style.MUTED), columns)
    merged_sources = worker.get("merged_sources") if worker else None
    if isinstance(merged_sources, list) and merged_sources:
        dedup = " (deduplicated)" if "harbor" in merged_sources and "synth_containers" in merged_sources else ""
        yield from _wrap_line(StyledLine(f"Sources: {' + '.join(merged_sources)}{dedup}", Style.MUTED), columns)

    yield StyledLine("Hypothesis", Style.HEADING)
    hypothesis = worker.get("hypothesis") if worker else None
    yield from _wrap_line(
        StyledLine(hypothesis) if isinstance(hypothesis, str) and hypothesis else StyledLine("Hypothesis unavailable", Style.MUTED),
        columns,
    )

    yield StyledLine("Verifier verdict", Style.HEADING)
    verdict = worker.get("verifier_verdict") if worker else None
    if isinstance(verdict, Mapping) and verdict.get("verdict") not in (None, "unavailable"):
        v_status = str(verdict["verdict"])
        parts = [_format_label(v_status)]
        if type(verdict.get("exit_code")) is int:
            parts.append(f"exit {verdict['exit_code']}")
        if verdict.get("reward_state") == "measured" and verdict.get("reward") is not None:
            parts.append(f"reward {_measurement(verdict['reward'])}")
        else:
            parts.append("reward unavailable")
        if verdict.get("source") and verdict["source"] != "unavailable":
            parts.append(str(verdict["source"]))
        yield from _wrap_line(StyledLine(" · ".join(parts), _disposition_style(v_status)), columns)
        if verdict.get("reason"):
            yield from _wrap_line(StyledLine(f"Reason: {said_words(verdict['reason'])}"), columns)
        if verdict.get("container_status"):
            yield from _wrap_line(StyledLine(f"Container: {verdict['container_status']}", Style.MUTED), columns)
    else:
        yield from _wrap_line(StyledLine("Verifier verdict unavailable", Style.MUTED), columns)

    yield StyledLine("Output channels", Style.HEADING)
    channels = worker.get("output_channels") if worker else None
    if isinstance(channels, list) and channels:
        for ch in channels[:MAX_CHANNELS_PER_ATTEMPT]:
            ch_state, ch_name = ch.get("state", "unavailable"), ch.get("name", "channel")
            if ch_state == "available":
                size_tag = f" ({ch['total_bytes']} B)" if type(ch.get("total_bytes")) is int else ""
                yield from _wrap_line(StyledLine(f"[{ch_name}]{size_tag}", Style.MUTED), columns)
                if ch.get("truncated"):
                    yield from _wrap_line(StyledLine("… earlier bytes omitted", Style.MUTED), columns)
                for line in ch.get("lines") or ():
                    yield from _wrap_line(StyledLine(f"  {line}" if line else "  "), columns)
            elif ch_state == "empty":
                yield from _wrap_line(StyledLine(f"[{ch_name}] empty (0 B)", Style.MUTED), columns)
            elif ch_state == "unsafe_refused":
                yield from _wrap_line(StyledLine(f"[{ch_name}] refused · {said_words(ch.get('reason_code') or 'unsafe')}", Style.WARNING), columns)
            else:
                why = f" · {said_words(ch['reason_code'])}" if ch.get("reason_code") else ""
                yield from _wrap_line(StyledLine(f"[{ch_name}] unavailable{why}", Style.MUTED), columns)
    else:
        yield from _wrap_line(StyledLine("Output channels unavailable", Style.MUTED), columns)

    yield StyledLine("Usage", Style.HEADING)
    usage = worker.get("usage") if worker else None
    if isinstance(usage, Mapping) and usage.get("state") in ("measured", "partial", "in_doubt"):
        if usage["state"] == "in_doubt":
            why = f" · {said_words(usage['reason_code'])}" if usage.get("reason_code") else ""
            yield from _wrap_line(StyledLine(f"Usage in doubt{why}", Style.WARNING), columns)
        tok = (
            f"Tokens in {_fmt_int(usage.get('input_tokens'))} · out {_fmt_int(usage.get('output_tokens'))}"
            f" · cached {_fmt_int(usage.get('cached_tokens'))} · total {_fmt_int(usage.get('total_tokens'))}"
        )
        yield from _wrap_line(StyledLine(tok, Style.MUTED), columns)
        cost_micros, wall_ms = usage.get("cost_usd_micros"), usage.get("wall_ms")
        cost_text = _format_micros(cost_micros) if type(cost_micros) is int else "unavailable"
        wall_text = f"{wall_ms} ms" if type(wall_ms) is int else "unavailable"
        yield from _wrap_line(
            StyledLine(f"Cost {cost_text} · Turns {_fmt_int(usage.get('turns'))} · Wall {wall_text}", Style.MUTED),
            columns,
        )
    else:
        reason = usage.get("reason_code") if isinstance(usage, Mapping) else None
        suffix = f" · {said_words(reason)}" if reason and reason != "usage_absent" else ""
        yield from _wrap_line(StyledLine(f"Usage unavailable{suffix}", Style.MUTED), columns)
