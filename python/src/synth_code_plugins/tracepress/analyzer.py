"""Map/reduce trace diagnosis pipeline, clustering, digesting, and trace comparison."""

from __future__ import annotations

import hashlib
import json
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from pathlib import Path

from .cache import AnalysisCache, CachedMapResult, make_cache_key
from .classify import (
    BUDGET_STOP_REASONS,
    CATEGORY_LABELS,
    SEVERITY_ORDER,
    TIMEOUT_STOP_REASONS,
    TRUNCATION_STOP_REASONS,
    classify_steps,
    is_error_step,
    step_category,
)
from .contracts import (
    DEFAULT_LIMITS,
    AnalysisLimits,
    AnalysisReport,
    AnalysisScope,
    FailureCategory,
    FailureCluster,
    Finding,
    FindingProvenance,
    NormalizedStep,
    OversizePolicy,
    SourceCoverage,
    SourceStatus,
    StageName,
    StageProgress,
    StageStatus,
    TraceDiff,
    TracePressError,
    TracePressErrorCode,
    UsageSummary,
)
from .policy import MAX_MODEL_CALLS, SHOAL_PROVIDER_ROUTE
from .reader import ParsedTrace, discover_targets, read_trace_file, resolve_root
from .redact import clip_text, redact_text

__all__ = ("MapHook", "analyze_traces", "classify_steps", "compare_traces")

MapHook = Callable[[ParsedTrace, AnalysisScope], tuple[Sequence[Finding], int | None, int | None]]
_TERMINAL_STOP_REASONS = TRUNCATION_STOP_REASONS | TIMEOUT_STOP_REASONS | BUDGET_STOP_REASONS


def _cluster_findings(findings: Sequence[Finding]) -> tuple[FailureCluster, ...]:
    grouped: dict[FailureCategory, list[Finding]] = defaultdict(list)
    for finding in findings:
        grouped[finding.category].append(finding)
    clusters = [
        FailureCluster(
            category=category,
            severity=min((f.severity for f in items), key=lambda s: SEVERITY_ORDER[s]),
            count=len(items),
            title=CATEGORY_LABELS[category],
            finding_ids=tuple(f.finding_id for f in items),
            representative_ref=items[0].step_ref,
        )
        for category, items in grouped.items()
    ]
    clusters.sort(key=lambda c: (-c.count, SEVERITY_ORDER[c.severity], c.category.value))
    return tuple(clusters)


def _compute_report_digest(
    *,
    scope: AnalysisScope,
    provenance: FindingProvenance,
    coverage: Sequence[SourceCoverage],
    native_grades: dict[str, float],
    clusters: Sequence[FailureCluster],
    findings: Sequence[Finding],
    insufficient: int = 0,
) -> str:
    canonical = {
        "model": scope.model,
        "provider_route": scope.provider_route,
        "prompt_version": scope.prompt_version,
        "provenance": provenance.value,
        "limits": scope.limits.fingerprint(),
        "coverage": [
            {
                "path": c.path,
                "format": c.format,
                "records_read": c.records_read,
                "bytes_read": c.bytes_read,
                "truncated": c.truncated,
                "content_sha256": c.content_sha256,
                "status": c.status.value,
            }
            for c in coverage
        ],
        "native_grades": dict(sorted(native_grades.items())),
        "clusters": [c.to_dict() for c in clusters],
        "findings": [f.to_dict() for f in findings],
    }
    if insufficient:
        canonical["insufficient_model_evidence"] = insufficient
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def analyze_traces(
    scope: AnalysisScope,
    *,
    cache_dir: Path | None = None,
    map_hook: MapHook | None = None,
    now: float | None = None,
    max_model_calls: int | None = None,
) -> AnalysisReport:
    """Run bounded map/reduce TracePress diagnosis over saved traces inside ``scope.root_dir``."""
    upstream_proxy = scope.provider_route == SHOAL_PROVIDER_ROUTE
    upstream_map = None
    if upstream_proxy:
        from synth_code.shoal import STEP_MODEL

        from .shoal_map import ShoalMap

        if (
            map_hook is not None or scope.model != STEP_MODEL or not scope.redact_exports
            or type(max_model_calls) is not int or not 1 <= max_model_calls <= MAX_MODEL_CALLS
        ):
            raise TracePressError(
                TracePressErrorCode.APPROVAL_REQUIRED, SHOAL_PROVIDER_ROUTE,
                f"Select {STEP_MODEL}, keep redaction enabled, and explicitly cap model calls at 1–{MAX_MODEL_CALLS}.",
            )
        upstream_map = ShoalMap(max_model_calls)
        map_hook = upstream_map
    elif max_model_calls is not None:
        raise TracePressError(TracePressErrorCode.INVALID_SCOPE, "max_model_calls", f"Requires {SHOAL_PROVIDER_ROUTE}.")
    _, root_resolved = resolve_root(scope.root_dir)
    clock = time.time() if now is None else now
    targets = discover_targets(root_resolved, scope.targets, limits=scope.limits)
    cache = AnalysisCache(cache_dir, limits=scope.limits) if cache_dir is not None else None
    provenance = FindingProvenance.MODEL_FINDING if map_hook is not None else FindingProvenance.DETERMINISTIC_RULE

    coverage: list[SourceCoverage] = []
    parsed_traces: list[ParsedTrace] = []
    warnings: list[str] = []
    native_grades: dict[str, float] = {}
    total_bytes = 0
    parse_degraded = False

    for item in targets:
        if item.missing:
            if scope.fail_on_missing:
                raise TracePressError(TracePressErrorCode.FILE_NOT_FOUND, item.rel_path, "trace not found")
            parse_degraded = True
            warnings.append(f"missing source: {item.rel_path}")
            coverage.append(SourceCoverage(item.rel_path, "unknown", SourceStatus.MISSING, 0, 0, detail="source file not found"))
            continue
        try:
            parsed = read_trace_file(
                root_resolved,
                item.rel_path,
                limits=scope.limits,
                oversize_policy=scope.oversize_policy,
                now=clock,
                trial_id=item.trial_id,
                grader_evidence_ref=item.grader_evidence_ref,
            )
        except TracePressError as exc:
            if exc.code is TracePressErrorCode.MALFORMED_TRACE and not scope.fail_on_corrupt:
                parse_degraded = True
                warnings.append(f"corrupt source: {exc.subject}: {exc.detail}")
                coverage.append(SourceCoverage(item.rel_path, "unknown", SourceStatus.CORRUPT, 0, 0, detail=exc.detail))
                continue
            raise
        if total_bytes + parsed.bytes_read > scope.limits.max_total_bytes:
            if scope.oversize_policy is OversizePolicy.REFUSE:
                raise TracePressError(
                    TracePressErrorCode.TOTAL_BYTES_EXCEEDED,
                    parsed.rel_path,
                    f"cumulative bytes exceed max_total_bytes={scope.limits.max_total_bytes}",
                )
            parse_degraded = True
            warnings.append(f"oversized scope: stopped before {parsed.rel_path}")
            coverage.append(
                SourceCoverage(parsed.rel_path, parsed.source_format, SourceStatus.OVERSIZED, 0, 0, truncated=True, detail="skipped due to max_total_bytes")
            )
            continue
        total_bytes += parsed.bytes_read
        if parsed.status is SourceStatus.STALE:
            parse_degraded = True
            warnings.append(f"stale source: {parsed.rel_path}")
        elif parsed.status is SourceStatus.OVERSIZED:
            parse_degraded = True
            warnings.append(f"truncated source: {parsed.rel_path}: {parsed.detail}")
        if parsed.native_grade is not None:
            native_grades.setdefault(item.trial_id or parsed.rel_path, parsed.native_grade)
        coverage.append(
            SourceCoverage(
                path=parsed.rel_path,
                format=parsed.source_format,
                status=parsed.status,
                records_read=len(parsed.steps),
                bytes_read=parsed.bytes_read,
                truncated=parsed.truncated,
                stale_age_seconds=parsed.stale_age_seconds,
                content_sha256=parsed.content_sha256,
                detail=parsed.detail,
                native_grade=parsed.native_grade,
                incomplete_spans=parsed.incomplete_spans,
            )
        )
        parsed_traces.append(parsed)

    all_findings: list[Finding] = []
    all_secrets: list[str] = []
    cache_hits = cache_misses = tokens_in = tokens_out = 0
    measured_inputs = measured_outputs = True
    model_calls_observed = False
    insufficient = 0
    for parsed in parsed_traces:
        key = make_cache_key(
            content_sha256=parsed.content_sha256,
            trace_path=parsed.rel_path,
            prompt_version=(f"{scope.prompt_version}:tracepress-0.2.7:corroborated-v2" if upstream_proxy else scope.prompt_version),
            model=scope.model,
            provider_route=scope.provider_route,
            limits=scope.limits,
            redact_exports=scope.redact_exports,
            provenance=provenance,
            native_grade=parsed.native_grade,
            grader_evidence_ref=parsed.steps[0].grader_evidence_ref if parsed.steps else None,
        )
        cached = cache.get(key) if cache is not None else None
        rejected = 0
        if cached is not None:
            cache_hits += 1
            file_findings, file_secrets = cached.findings, cached.redacted_kinds
            rejected = cached.insufficient
        else:
            cache_misses += 1
            if map_hook is not None and parsed.steps:
                raw_findings, tin, tout = map_hook(parsed, scope)
                rejected = upstream_map.insufficient if upstream_map is not None else 0
                file_findings, file_secrets = tuple(raw_findings), ()
                model_calls_observed = True
                measured_inputs &= tin is not None
                measured_outputs &= tout is not None
                tokens_in += tin or 0
                tokens_out += tout or 0
            else:
                file_findings, file_secrets = classify_steps(
                    parsed.steps, limits=scope.limits, redact_exports=scope.redact_exports, model=scope.model
                )
                tin = tout = None
            if cache is not None:
                cache.put(key, CachedMapResult(file_findings, file_secrets, tin, tout, rejected))
        insufficient += rejected
        all_findings.extend(file_findings)
        all_secrets.extend(file_secrets)

    all_findings.sort(
        key=lambda f: (
            SEVERITY_ORDER[f.severity],
            f.step_ref.trace_path,
            f.step_ref.step_index,
            f.category.value,
            f.finding_id,
        )
    )
    if len(all_findings) > scope.limits.max_findings:
        warnings.append(f"findings capped at max_findings={scope.limits.max_findings}")
        all_findings = all_findings[: scope.limits.max_findings]
    final_findings = tuple(all_findings)
    clusters = _cluster_findings(final_findings)
    map_status = (
        StageStatus.SKIPPED
        if not parsed_traces
        else (StageStatus.CACHED if cache_hits == len(parsed_traces) else StageStatus.COMPLETED)
    )
    stages = (
        StageProgress(StageName.DISCOVER, StageStatus.COMPLETED, len(targets), len(targets)),
        StageProgress(StageName.PARSE, StageStatus.DEGRADED if parse_degraded else StageStatus.COMPLETED, len(parsed_traces), len(targets)),
        StageProgress(StageName.MAP, map_status, len(parsed_traces), len(parsed_traces), cache_hits=cache_hits, cache_misses=cache_misses),
        StageProgress(StageName.REDUCE, StageStatus.COMPLETED, len(final_findings), len(final_findings)),
        StageProgress(StageName.PROJECT, StageStatus.COMPLETED, len(clusters), len(clusters)),
    )
    usage = UsageSummary(
        input_tokens=tokens_in if model_calls_observed and measured_inputs else None,
        output_tokens=tokens_out if model_calls_observed and measured_outputs else None,
        total_tokens=tokens_in + tokens_out if model_calls_observed and measured_inputs and measured_outputs else None,
        model=scope.model,
        provider_route=scope.provider_route,
        unavailable_reason=(
            "offline_deterministic_no_model_calls" if map_hook is None else
            "no_uncached_model_calls" if not model_calls_observed else
            "model_usage_partial_or_unreported" if not (measured_inputs and measured_outputs) else
            "cost_not_reported_by_map_hook"
        ),
    )
    digest = _compute_report_digest(
        scope=scope, provenance=provenance, coverage=coverage, native_grades=native_grades, clusters=clusters, findings=final_findings,
        insufficient=insufficient,
    )
    return AnalysisReport(
        report_digest=digest,
        scope_root=str(root_resolved),
        model=scope.model,
        provider_route=scope.provider_route,
        prompt_version=scope.prompt_version,
        provenance=provenance,
        coverage=tuple(coverage),
        stages=stages,
        cache_hits=cache_hits,
        cache_misses=cache_misses,
        usage=usage,
        native_grades=native_grades,
        clusters=clusters,
        findings=final_findings,
        redacted_secret_kinds=tuple(dict.fromkeys(all_secrets)),
        warnings=tuple(warnings),
        insufficient_model_evidence=insufficient,
    )


def _step_summary(step: NormalizedStep, limits: AnalysisLimits) -> str:
    cleaned, _ = redact_text(clip_text(step.error or step.tool_name or step.text or step.kind, limits.max_snippet_chars))
    status = f" status={step.status}" if step.status else ""
    exit_part = f" exit={step.exit_code}" if step.exit_code is not None else ""
    return f"{step.role}/{step.kind}{status}{exit_part}: {cleaned}"


def _step_signature(step: NormalizedStep) -> tuple[object, ...]:
    cat = step_category(step)
    stop = (step.stop_reason or "").lower()
    return (
        step.role,
        step.kind,
        step.tool_name,
        is_error_step(step),
        cat[0].value if cat is not None else None,
        step.exit_code if step.exit_code not in (None, 0) else 0,
        stop if stop in _TERMINAL_STOP_REASONS else None,
    )


def _divergence_reason(failed: NormalizedStep, healthy: NormalizedStep) -> str:
    if failed.role != healthy.role or failed.kind != healthy.kind:
        return f"step kind diverged ({failed.role}/{failed.kind} vs {healthy.role}/{healthy.kind})"
    if failed.tool_name != healthy.tool_name:
        return f"tool choice diverged ({failed.tool_name!r} vs {healthy.tool_name!r})"
    f_cat, h_cat = step_category(failed), step_category(healthy)
    if f_cat != h_cat:
        return f"outcome diverged ({f_cat[0].value if f_cat else 'healthy'} vs {h_cat[0].value if h_cat else 'healthy'})"
    if failed.exit_code != healthy.exit_code:
        return f"exit_code diverged ({failed.exit_code} vs {healthy.exit_code})"
    return "status diverged"


def compare_traces(
    failed_path: Path | str,
    healthy_path: Path | str,
    *,
    root_dir: Path,
    limits: AnalysisLimits = DEFAULT_LIMITS,
) -> TraceDiff:
    """Compare a failed trace against a healthy control and report the earliest divergence step."""
    failed = read_trace_file(root_dir, failed_path, limits=limits, oversize_policy=OversizePolicy.REFUSE)
    healthy = read_trace_file(root_dir, healthy_path, limits=limits, oversize_policy=OversizePolicy.REFUSE)
    failed_cats = tuple(dict.fromkeys(f.category for f in classify_steps(failed.steps, limits=limits)[0]))
    healthy_cats = tuple(dict.fromkeys(f.category for f in classify_steps(healthy.steps, limits=limits)[0]))

    shared = min(len(failed.steps), len(healthy.steps))
    for idx in range(shared):
        f_step, h_step = failed.steps[idx], healthy.steps[idx]
        delta = (f_step.reward - h_step.reward) if f_step.reward is not None and h_step.reward is not None else None
        if _step_signature(f_step) != _step_signature(h_step):
            return TraceDiff(
                failed.rel_path, healthy.rel_path, True, idx, f_step.step_ref, h_step.step_ref,
                _divergence_reason(f_step, h_step), _step_summary(f_step, limits),
                _step_summary(h_step, limits), failed_cats, healthy_cats, delta,
            )
        if delta is not None and -delta >= limits.reward_drop_threshold:
            return TraceDiff(
                failed.rel_path, healthy.rel_path, True, idx, f_step.step_ref, h_step.step_ref,
                f"reward diverged by {delta:+.4g}", _step_summary(f_step, limits),
                _step_summary(h_step, limits), failed_cats, healthy_cats, delta,
            )
    if len(failed.steps) != len(healthy.steps):
        f_ref = failed.steps[shared].step_ref if shared < len(failed.steps) else None
        h_ref = healthy.steps[shared].step_ref if shared < len(healthy.steps) else None
        return TraceDiff(
            failed.rel_path, healthy.rel_path, True, shared, f_ref, h_ref,
            f"trace length diverged (failed={len(failed.steps)}, healthy={len(healthy.steps)})",
            _step_summary(failed.steps[shared], limits) if f_ref else None,
            _step_summary(healthy.steps[shared], limits) if h_ref else None,
            failed_cats, healthy_cats,
        )
    return TraceDiff(
        failed.rel_path, healthy.rel_path, False, None, None, None,
        "no semantic divergence across aligned steps", None, None, failed_cats, healthy_cats,
    )
