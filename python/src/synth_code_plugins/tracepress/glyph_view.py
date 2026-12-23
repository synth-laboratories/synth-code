"""Glyph projection payloads, optional custom domain marks, and TUI/Rex panel layout."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from synth_code.cells import wrap_cells
from synth_code.labels import code_words, said_words
from synth_code.views import Card, Pill, Style, StyledLine, Table, TableRow
from synth_code.views.primitives import TieredRenderContext

from synth_code_plugins._sdk.research_overview import (
    completion,
    field,
    heading,
    observation,
    overview,
    value,
)

from .contracts import (
    DEFAULT_LIMITS,
    GLYPH_PAYLOAD_SCHEMA,
    AnalysisLimits,
    AnalysisReport,
    SourceStatus,
    StepWindow,
)
from .normalize import clip_text, sanitize_display

__all__ = (
    "CLUSTER_MARK_KIND",
    "SPAN_MARK_KIND",
    "build_cluster_bar_mark",
    "build_glyph_payload",
    "layout",
    "pack_state_payload",
    "present",
    "register_tracepress_marks",
    "render_report_text",
    "responsive",
)

SPAN_MARK_KIND = "tracepress.span_timeline"
CLUSTER_MARK_KIND = "tracepress.failure_clusters"
_BAR_WIDTH = 16


def _overall_status(report: AnalysisReport) -> str:
    if not report.coverage:
        return "empty"
    if report.findings:
        return "findings_detected"
    if any(c.status is not SourceStatus.FRESH for c in report.coverage):
        return "degraded_sources"
    if report.insufficient_model_evidence:
        return "insufficient_evidence"
    return "healthy"


def _bar(count: int, maximum: int, *, monochrome: bool = False) -> str:
    if maximum <= 0 or count <= 0:
        return "·" * _BAR_WIDTH
    filled = max(1, round((count / maximum) * _BAR_WIDTH))
    fill = "#" if monochrome else "█"
    return fill * filled + "·" * (_BAR_WIDTH - filled)


def _coverage_counts(report: AnalysisReport) -> dict[str, int]:
    counts = {status.value: 0 for status in SourceStatus}
    for item in report.coverage:
        counts[item.status.value] += 1
    return {
        "total_sources": len(report.coverage),
        "records_read": sum(c.records_read for c in report.coverage),
        "bytes_read": sum(c.bytes_read for c in report.coverage),
        "incomplete_spans": sum(c.incomplete_spans for c in report.coverage),
        **counts,
    }


def build_glyph_payload(
    report: AnalysisReport,
    *,
    selected_finding_id: str | None = None,
    step_window: StepWindow | None = None,
    glyph_active: bool = True,
    monochrome: bool = False,
) -> dict[str, Any]:
    """Build a structured Glyph projection payload with clean degradation when Glyph is inactive."""
    cov = _coverage_counts(report)
    total_findings = len(report.findings)
    max_cluster = max((c.count for c in report.clusters), default=0)
    total_lookups = report.cache_hits + report.cache_misses
    hit_rate = (report.cache_hits / total_lookups) if total_lookups > 0 else None

    cluster_bars = [
        {
            "category": cluster.category.value,
            "label": cluster.title,
            "severity": cluster.severity.value,
            "count": cluster.count,
            "share": round(cluster.count / total_findings, 4) if total_findings > 0 else 0.0,
            "bar": _bar(cluster.count, max_cluster, monochrome=monochrome or not glyph_active),
            "representative_ref": cluster.representative_ref.to_dict(),
        }
        for cluster in report.clusters
    ]
    finding_rows = [
        {
            "finding_id": f.finding_id,
            "severity": f.severity.value,
            "category": f.category.value,
            "title": sanitize_display(f.title),
            "trace_path": f.step_ref.trace_path,
            "step_index": f.step_ref.step_index,
            "line_number": f.step_ref.line_number,
            "byte_offset": f.step_ref.byte_offset,
            "step_uri": f.step_ref.uri(),
            "step_ref": f.step_ref.to_dict(),
            "provenance": f.provenance.value,
            "native_grade": f.native_grade,
            "grader_evidence_ref": f.grader_evidence_ref,
        }
        for f in report.findings
    ]

    selected = None
    if selected_finding_id is not None:
        selected = next((f for f in report.findings if f.finding_id == selected_finding_id), None)
    elif report.findings:
        selected = report.findings[0]

    step_detail: dict[str, Any] | None = None
    if selected is not None:
        step_detail = {
            "finding_id": selected.finding_id,
            "title": sanitize_display(selected.title),
            "summary": sanitize_display(selected.summary),
            "evidence_excerpt": sanitize_display(selected.evidence_excerpt),
            "step_ref": selected.step_ref.to_dict(),
            "related_refs": [ref.to_dict() for ref in selected.related_refs],
            "grader_evidence_ref": selected.grader_evidence_ref,
            "native_grade": selected.native_grade,
            "overwrites_native_grade": False,
            "window": step_window.to_dict() if step_window is not None else None,
        }

    plain_text = render_report_text(report, selected_finding_id=selected.finding_id if selected else None, glyph_active=glyph_active)
    return {
        "schema": GLYPH_PAYLOAD_SCHEMA,
        "glyph_active": glyph_active,
        "degraded_mode": None if glyph_active else "plain_text_glyph_inactive",
        "status": _overall_status(report),
        "report_digest": report.report_digest,
        "provenance": report.provenance.value,
        "overwrites_native_grade": False,
        "model": report.model,
        "provider_route": report.provider_route,
        "coverage": cov,
        "sources": [c.to_dict() for c in report.coverage],
        "stages": [s.to_dict() for s in report.stages],
        "cache": {
            "hits": report.cache_hits,
            "misses": report.cache_misses,
            "hit_rate": hit_rate,
        },
        "usage": report.usage.to_dict(),
        "native_grades": dict(sorted(report.native_grades.items())),
        "panels": None
        if not glyph_active
        else {
            "cluster_bars": cluster_bars,
            "finding_table": {
                "columns": ("ID", "Severity", "Category", "Step", "Provenance", "Native grade"),
                "rows": finding_rows,
            },
            "step_detail": step_detail,
        },
        "cluster_bars": cluster_bars,
        "finding_table": {
            "columns": ("ID", "Severity", "Category", "Step", "Provenance", "Native grade"),
            "rows": finding_rows,
        },
        "step_detail": step_detail,
        "plain_text": plain_text,
        "warnings": list(report.warnings),
    }


def render_report_text(
    report: AnalysisReport,
    *,
    selected_finding_id: str | None = None,
    glyph_active: bool = True,
) -> str:
    """Render a deterministic, ANSI-free summary shared by CLI, logs, and Glyph fallback."""
    cov = _coverage_counts(report)
    status = _overall_status(report)
    lines = [
        f"TracePress · {status} · digest {report.report_digest[:12]}",
        f"Provenance: {code_words(report.provenance.value)} (native grades read-only) · route: {report.provider_route}",
        (
            f"Coverage: {cov['fresh']} fresh, {cov['stale']} stale, {cov['missing']} missing, "
            f"{cov['corrupt']} corrupt, {cov['oversized']} oversized "
            f"({cov['records_read']} records, {cov['bytes_read']} bytes)"
        ),
        f"Cache: {report.cache_hits} hits / {report.cache_misses} misses",
    ]
    if not glyph_active:
        lines.append("Note: Glyph pack inactive; showing plain-text diagnosis projection.")
    usage = report.usage
    tok = "unavailable" if usage.total_tokens is None else f"{usage.total_tokens} tokens"
    lines.append(f"Usage: {tok} ({usage.unavailable_reason or 'measured'})")
    if report.clusters:
        max_count = max(c.count for c in report.clusters)
        lines.append("Failure clusters:")
        for cluster in report.clusters:
            bar = _bar(cluster.count, max_count, monochrome=True)
            lines.append(f"  {code_words(cluster.category.value):<24} {bar} {cluster.count}")
    else:
        lines.append("Findings: none (0 critical).")
    for finding in report.findings:
        marker = "▸" if finding.finding_id == selected_finding_id else " "
        grade = "—" if finding.native_grade is None else f"{finding.native_grade:.4g}"
        lines.append(
            f"{marker} [{finding.finding_id}] {code_words(finding.severity.value)} {code_words(finding.category.value)} "
            f"| {finding.step_ref.uri()} | grade={grade}"
        )
        lines.append(f"    {sanitize_display(finding.summary)}")
    for warning in report.warnings:
        lines.append(f"warning: {sanitize_display(warning)}")
    return "\n".join(lines) + "\n"


def pack_state_payload(
    report: AnalysisReport, *, limits: AnalysisLimits = DEFAULT_LIMITS
) -> dict[str, Any]:
    """Project an ``AnalysisReport`` into the bounded ``tracepress-state`` SDK wire record."""
    cov = _coverage_counts(report)
    total_sources = cov["total_sources"]
    parsed_sources = cov["fresh"] + cov["stale"] + cov["oversized"]
    return {
        "run": clip_text(report.report_digest[:32], 64),
        "status": _overall_status(report),
        "provenance": report.provenance.value,
        "provider_route": clip_text(report.provider_route, 64),
        "sources_total": total_sources,
        "sources_parsed": parsed_sources,
        "sources_missing": cov["missing"],
        "sources_stale": cov["stale"],
        "sources_corrupt": cov["corrupt"],
        "records_read": cov["records_read"],
        "cache_hits": report.cache_hits,
        "cache_misses": report.cache_misses,
        "total_tokens": report.usage.total_tokens,
        "insufficient_model_evidence": report.insufficient_model_evidence,
        "stages": [
            {"name": stage.stage.value, "status": stage.status.value,
             "processed": stage.items_processed, "total": stage.items_total}
            for stage in report.stages
        ],
        "finding_count": len(report.findings),
        "critical_count": len(report.critical_findings()),
        "clusters": [
            {
                "category": c.category.value,
                "count": c.count,
                "severity": c.severity.value,
            }
            for c in report.clusters[: limits.max_state_clusters]
        ],
        "findings": [
            {
                "id": f.finding_id,
                "category": f.category.value,
                "status": "failed" if f.severity.value == "critical" else f.severity.value,
                "title": clip_text(f.title, 80),
                "step_uri": clip_text(f.step_ref.uri(), 192),
                "line_number": f.step_ref.line_number,
                "byte_offset": f.step_ref.byte_offset,
                "native_grade": f.native_grade,
                "excerpt": clip_text(f.evidence_excerpt, 160),
            }
            for f in report.findings[: limits.max_state_findings]
        ],
    }


def present(view: str, fact: Mapping[str, Any], frame: Mapping[str, Any], selected: str | None) -> object:
    """SDK view renderer shared by the terminal and scoped Rex source viewer."""
    data = dict(fact) | dict(frame)
    status = said_words(str(data.get("status", "empty")))
    if view == "tracepress-pill":
        crit = data.get("critical_count")
        detail = status if crit is None else f"{status} · {crit} critical"
        return Pill("TracePress", detail)
    if view == "tracepress-findings":
        rows = tuple(
            TableRow(
                (row["id"], said_words(row["category"]), row["step_uri"], row.get("native_grade")),
                row["id"],
            )
            for row in data.get("findings", ())
        )
        return Table(("Finding", "Category", "Step", "Native grade"), rows)
    return Card(
        "TracePress diagnosis",
        (
            f"Status: {status}",
            f"Findings: {value(data.get('finding_count'))} ({value(data.get('critical_count'))} critical)",
            f"Cache: {value(data.get('cache_hits'))} hits / {value(data.get('cache_misses'))} misses",
        ),
    )


def layout(data: Mapping[str, Any], ctx: Any) -> Iterable[tuple[str, Style, str | None]]:
    """Responsive overview panel lines rendered via ``_sdk.research_overview.overview``."""
    if isinstance(ctx, TieredRenderContext) and ctx.inspecting:
        yield from _inspection(data, ctx)
        return
    yield heading(f"◇ TracePress  ·  {said_words(data.get('status', 'empty'))}  ·  {said_words(data.get('provenance') or '—')}")
    yield field("Sources", completion(data.get("sources_parsed"), data.get("sources_total"), ctx.columns))
    yield field(
        "Issues",
        f"missing {value(data.get('sources_missing'))}  stale {value(data.get('sources_stale'))}  "
        f"corrupt {value(data.get('sources_corrupt'))}",
    )
    yield field(
        "Cache",
        f"{value(data.get('cache_hits'))} hits  {value(data.get('cache_misses'))} misses  "
        f"tokens {value(data.get('total_tokens'))}",
    )
    if insufficient := data.get("insufficient_model_evidence"):
        yield field("Insufficient evidence", value(insufficient))
    if stages := data.get("stages"):
        summary = " · ".join(f"{said_words(stage['name'])} {said_words(stage['status'])}" for stage in stages)
        for line in wrap_cells(f"Stages  {summary}", ctx.columns):
            yield line, Style.NORMAL, None
    clusters = data.get("clusters", ())
    if clusters:
        top = max(c["count"] for c in clusters)
        yield heading("Failure clusters")
        for cluster in clusters:
            yield field(cluster["category"], f"{_bar(cluster['count'], top, monochrome=True)}  {cluster['count']}")
    yield heading("Findings (native grades read-only)")
    findings = data.get("findings", ())
    if not findings:
        yield field("Status", "0 findings")
        return
    for row in findings:
        label = f"{row['id']}  {row['category']}  L{row['line_number']}  {row['title']}"
        yield observation(row, label, ctx.selected_key)
        if ctx.selected_key == row["id"]:
            yield field("Step", row["step_uri"])
            yield field("Native grade", value(row.get("native_grade")))
            if row.get("excerpt"):
                yield field("Evidence", row["excerpt"])


def _inspection(data: Mapping[str, Any], ctx: Any) -> Iterable[tuple[str, Style, str | None]]:
    row = next((finding for finding in data.get("findings", ()) if finding["id"] == ctx.selected_key), None)
    if row is None:
        yield heading("Step unavailable")
        return
    step = row.get("opened_step")
    if step is None:
        yield heading("Step unavailable")
        yield field("Reason", row.get("inspection_fault", "no verified step in retained report"))
        return
    yield heading("Verified trace step")
    for line in wrap_cells(row["step_uri"], ctx.columns):
        yield line, Style.NORMAL, None
    yield field("Position", f"step {step['step_index']} · line {row['line_number']} · byte {row['byte_offset']}")
    yield field("Event", f"{said_words(step['event'])} · {said_words(step['kind'])}")
    if step.get("exit_code") is not None:
        yield field("Exit code", value(step["exit_code"]))
    for line in wrap_cells(step["output"], ctx.columns):
        yield line, Style.NORMAL, None
    yield heading("Grader evidence")
    grader = row.get("opened_grader")
    if grader is None:
        yield field("Status", "unavailable")
        return
    for line in wrap_cells(grader["path"], ctx.columns):
        yield line, Style.NORMAL, None
    yield field("Native grade", value(grader.get("native_grade")))
    if grader["status"]:
        yield field("Status", said_words(str(grader["status"])))
    for line in wrap_cells(grader["output"], ctx.columns):
        yield line, Style.NORMAL, None


_render_overview = overview("tracepress-overview", present, layout)
_render_finding = overview("tracepress-findings", present, _inspection)


def responsive(view: str, fact: Mapping[str, Any], frame: Mapping[str, Any], ctx: Any):
    if view == "tracepress-findings" and isinstance(ctx, TieredRenderContext) and ctx.inspecting:
        return _render_finding(view, fact, frame, ctx)
    return _render_overview(view, fact, frame, ctx)


def build_cluster_bar_mark(
    payload: Mapping[str, Any],
    width: int,
    focus_index: int,
    disclosed_ids: frozenset[str],
    monochrome: bool,
) -> tuple[str, str, tuple[Any, ...], tuple[StyledLine, ...]]:
    """Non-spatial Glyph custom mark builder compatible with ``DomainMarkRegistry``."""
    from synth_code_plugins.glyph.domain_marks import MarkDatum

    title = clip_text(str(payload.get("title", "TracePress failure clusters")), 96)
    raw_clusters = payload.get("clusters", ())
    items = tuple(
        MarkDatum(
            record_id=str(c["category"]),
            label=clip_text(str(c.get("label", c["category"])), 96),
            value=int(c["count"]),
            units="findings",
            source_ref=str(c["representative_ref"]["uri"] if isinstance(c.get("representative_ref"), Mapping) else c["source_ref"]),
            glyph="!" if c.get("severity") == "critical" else "·",
            disclosure=f"severity={c.get('severity', 'info')}",
        )
        for c in raw_clusters
    )
    vmax = max((int(d.value) for d in items if d.value is not None), default=1)
    scale = f"linear 0..{vmax} findings"
    native: list[StyledLine] = [StyledLine(clip_text(f"{title} · {scale}", width), Style.HEADING)]
    for idx, datum in enumerate(items):
        sel = idx == focus_index
        bar = _bar(int(datum.value or 0), vmax, monochrome=monochrome)
        style = Style.NORMAL if monochrome else (Style.ADDED if sel else Style.NORMAL)
        line = clip_text(
            f"{'▸' if sel else ' '} {datum.record_id} {bar} {datum.formatted_value()} | {datum.source_ref}",
            width,
        )
        native.append(StyledLine(line, style, key=datum.record_id))
        if datum.record_id in disclosed_ids and datum.disclosure:
            native.append(StyledLine(clip_text(f"    detail: {datum.disclosure}", width), Style.MUTED, key=datum.record_id))
    return title, scale, items, tuple(native)


def register_tracepress_marks(registry: Any) -> None:
    """Register TracePress non-spatial marks onto a caller-supplied Glyph ``DomainMarkRegistry``."""
    from synth_code_plugins.glyph.domain_marks import (
        DomainMarkSpec,
        build_span_timeline_mark,
    )

    registry.register(
        DomainMarkSpec(
            kind=SPAN_MARK_KIND,
            pack_id="tracepress",
            geometry="non_spatial",
            builder=build_span_timeline_mark,
            description="Scaled horizontal TracePress trace span timeline",
        )
    )
    registry.register(
        DomainMarkSpec(
            kind=CLUSTER_MARK_KIND,
            pack_id="tracepress",
            geometry="non_spatial",
            builder=build_cluster_bar_mark,
            description="TracePress failure cluster counts bound to representative step refs",
        )
    )
