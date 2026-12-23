"""Deterministic per-step root-cause failure classification for TracePress."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Sequence

from .contracts import (
    DEFAULT_LIMITS,
    AnalysisLimits,
    FailureCategory,
    Finding,
    FindingProvenance,
    NormalizedStep,
    Severity,
    StepRef,
)
from .redact import clip_text, redact_text

__all__ = (
    "BUDGET_STOP_REASONS",
    "CATEGORY_LABELS",
    "SEVERITY_ORDER",
    "TIMEOUT_STOP_REASONS",
    "TRUNCATION_STOP_REASONS",
    "classify_steps",
    "is_error_step",
    "step_category",
)

_FAILED_STATUSES = frozenset(
    {"failed", "failure", "error", "errored", "refused", "timed_out", "timeout", "crashed"}
)
TRUNCATION_STOP_REASONS = frozenset(
    {
        "length",
        "max_tokens",
        "context_length_exceeded",
        "max_steps",
        "engine_truncated",
        "input_token_budget_exhausted",
        "truncated",
    }
)
TIMEOUT_STOP_REASONS = frozenset(
    {"timeout", "timed_out", "deadline_exceeded", "time_budget_exhausted"}
)
BUDGET_STOP_REASONS = frozenset(
    {"usd_budget_exhausted", "call_budget_exhausted", "quota_exceeded", "budget_exhausted"}
)
_ASSISTANT_ROLES = frozenset({"agent", "assistant", "model"})
_ASSISTANT_KINDS = frozenset({"agent", "assistant", "model_response", "message.completed", "atif.agent"})
_TOOL_ROLES = frozenset({"tool", "function"})
_TIMEOUT_EXIT_CODE = 124

_TIMEOUT_RE = re.compile(
    r"\b(?:timed?\s*out|timeout|deadline[\s_-]exceeded|time_budget_exhausted|504\b)\b",
    re.IGNORECASE,
)
_CREDENTIAL_RE = re.compile(
    r"\b(?:unauthorized|invalid[_ ]api[_ ]key|authentication[\s_-]failed|quota[\s_-]exceeded|"
    r"rate[\s_-]limit(?:ed|\s+exceeded)?|insufficient[_ ]quota|billing[\s_-]hard[\s_-]limit|"
    r"budget[\s_-]exhausted|usd_budget_exhausted|permission[\s_-]denied|forbidden|401|403|429)\b",
    re.IGNORECASE,
)
_MALFORMED_RE = re.compile(
    r"\b(?:malformed[_ ]output|jsondecodeerror|json_decode_error|invalid[_ ]json|"
    r"schema[_ ]validation[_ ]failed|parse[_ ]error|empty[_ ]response|empty[_ ]output)\b",
    re.IGNORECASE,
)
_TRUNCATION_RE = re.compile(
    r"\b(?:context[\s_-]length[\s_-]exceeded|maximum context length|prompt is too long|"
    r"max_tokens reached|context[\s_-]window[\s_-]exceeded|engine_truncated)\b",
    re.IGNORECASE,
)
_ASSERTION_RE = re.compile(
    r"\b(?:assertionerror|keyerror|valueerror|runtimeerror|typeerror|traceback|"
    r"grader_error|verifier_failed|evaluation_failed|non-zero exit|exit code [1-9])\b",
    re.IGNORECASE,
)
_LOOP_RE = re.compile(r"\b(?:tool_error_loop|repeated_tool_error)\b", re.IGNORECASE)

CATEGORY_LABELS: dict[FailureCategory, str] = {
    FailureCategory.TOOL_ERROR_LOOP: "Tool error loop",
    FailureCategory.TIMEOUT_DEADLINE: "Timeout / deadline exceeded",
    FailureCategory.CREDENTIAL_QUOTA: "Credential / quota failure",
    FailureCategory.REWARD_REGRESSION: "Reward regression",
    FailureCategory.MALFORMED_OUTPUT: "Empty or malformed output",
    FailureCategory.ASSERTION_EXIT_FAILURE: "Assertion or non-zero exit failure",
    FailureCategory.TRUNCATION_CONTEXT_CAP: "Truncation or context cap",
}
SEVERITY_ORDER: dict[Severity, int] = {Severity.CRITICAL: 0, Severity.WARNING: 1, Severity.INFO: 2}


def _finding_id(category: FailureCategory, ref: StepRef, signature: str) -> str:
    raw = f"{category.value}|{ref.trace_path}|{ref.step_index}|{ref.line_number}|{ref.byte_offset}|{signature}"
    return f"tp-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:12]}"


def is_error_step(step: NormalizedStep) -> bool:
    if (step.status or "").lower() in _FAILED_STATUSES or step.error is not None:
        return True
    return step.exit_code is not None and step.exit_code != 0


def _is_tool_step(step: NormalizedStep) -> bool:
    return bool(step.tool_name) or step.role.lower() in _TOOL_ROLES or "tool" in step.kind.lower()


def step_category(step: NormalizedStep) -> tuple[FailureCategory, str, str] | None:
    """Return ``(category, summary, signature)`` for a failing step, else ``None``."""
    stop = (step.stop_reason or "").lower()
    if stop in TIMEOUT_STOP_REASONS or step.exit_code == _TIMEOUT_EXIT_CODE:
        return FailureCategory.TIMEOUT_DEADLINE, "Execution hit timeout/deadline", f"timeout:{stop or step.exit_code}"
    if stop in BUDGET_STOP_REASONS:
        return FailureCategory.CREDENTIAL_QUOTA, f"Execution stopped by budget limit ({stop})", f"budget:{stop}"
    if stop in TRUNCATION_STOP_REASONS:
        return FailureCategory.TRUNCATION_CONTEXT_CAP, f"Output truncated at cap ({stop})", f"truncate:{stop}"

    if is_error_step(step):
        signal = " ".join(p for p in (step.error, step.status, step.stop_reason, step.text) if p)
        for pattern, category, msg, sig in (
            (_LOOP_RE, FailureCategory.TOOL_ERROR_LOOP, "Repeated tool error loop signaled", "loop:explicit"),
            (_TIMEOUT_RE, FailureCategory.TIMEOUT_DEADLINE, "Step timed out or exceeded deadline", "timeout:signal"),
            (_CREDENTIAL_RE, FailureCategory.CREDENTIAL_QUOTA, "Credential, auth, rate-limit, or quota error", "credential:signal"),
            (_TRUNCATION_RE, FailureCategory.TRUNCATION_CONTEXT_CAP, "Context window or token cap exceeded", "truncate:signal"),
            (_MALFORMED_RE, FailureCategory.MALFORMED_OUTPUT, "Malformed or unparseable output", "malformed:signal"),
        ):
            if pattern.search(signal):
                return category, msg, sig
        if step.exit_code is not None and step.exit_code != 0:
            return FailureCategory.ASSERTION_EXIT_FAILURE, f"Command exited with status {step.exit_code}", f"exit:{step.exit_code}"
        if _ASSERTION_RE.search(signal):
            return FailureCategory.ASSERTION_EXIT_FAILURE, "Assertion, exception, or grader failure", "assert:signal"
        return FailureCategory.ASSERTION_EXIT_FAILURE, f"Step failed with status {step.status or 'error'}", f"status:{step.status or 'error'}"

    if (
        step.role.lower() in _ASSISTANT_ROLES
        and step.kind in _ASSISTANT_KINDS
        and not step.has_tool_calls
        and not step.text.strip()
    ):
        return (
            FailureCategory.MALFORMED_OUTPUT,
            "Assistant emitted an empty response with no tool calls",
            "malformed:empty_assistant",
        )
    return None


def _excerpt(step: NormalizedStep, limits: AnalysisLimits, redact: bool, seen: list[str]) -> str:
    clipped = clip_text(step.error or step.text or step.raw_preview, limits.max_snippet_chars)
    if not redact:
        return clipped
    cleaned, kinds = redact_text(clipped)
    seen.extend(kinds)
    return cleaned


def _make_loop_finding(
    steps: Sequence[NormalizedStep],
    indices: list[int],
    *,
    title: str,
    summary: str,
    sig: str,
    limits: AnalysisLimits,
    redact_exports: bool,
    secrets: list[str],
    model: str | None,
) -> Finding:
    first = steps[indices[0]]
    return Finding(
        finding_id=_finding_id(FailureCategory.TOOL_ERROR_LOOP, first.step_ref, sig),
        category=FailureCategory.TOOL_ERROR_LOOP,
        severity=Severity.CRITICAL,
        title=title,
        summary=summary,
        step_ref=first.step_ref,
        related_refs=tuple(steps[i].step_ref for i in indices),
        evidence_excerpt=_excerpt(first, limits, redact_exports, secrets),
        grader_evidence_ref=first.grader_evidence_ref,
        native_grade=first.native_grade,
        provenance=FindingProvenance.DETERMINISTIC_RULE,
        model=model,
        source_format=first.source_format,
        signature=sig,
    )


def classify_steps(
    steps: Sequence[NormalizedStep],
    *,
    limits: AnalysisLimits = DEFAULT_LIMITS,
    redact_exports: bool = True,
    model: str | None = None,
) -> tuple[tuple[Finding, ...], tuple[str, ...]]:
    """Classify normalized trace steps into cited deterministic findings."""
    findings: list[Finding] = []
    secrets: list[str] = []
    loop_covered: set[int] = set()
    by_tool: dict[str, list[int]] = defaultdict(list)
    streak: list[int] = []
    streaks: list[tuple[str, list[int]]] = []

    for idx, step in enumerate(steps):
        if _is_tool_step(step) and is_error_step(step):
            streak.append(idx)
            if step.tool_name:
                by_tool[step.tool_name].append(idx)
        else:
            if len(streak) >= limits.tool_loop_threshold:
                streaks.append((steps[streak[0]].tool_name or "tool", list(streak)))
            streak.clear()
    if len(streak) >= limits.tool_loop_threshold:
        streaks.append((steps[streak[0]].tool_name or "tool", list(streak)))

    for tool_name, indices in sorted(by_tool.items()):
        if len(indices) >= limits.tool_loop_threshold and not set(indices).issubset(loop_covered):
            lo, hi = steps[indices[0]].step_ref.step_index, steps[indices[-1]].step_ref.step_index
            findings.append(
                _make_loop_finding(
                    steps,
                    indices,
                    title=f"Repeated failures in tool '{tool_name}' ({len(indices)}x)",
                    summary=f"Tool '{tool_name}' failed {len(indices)} times (steps {lo}..{hi}).",
                    sig=f"tool_loop:{tool_name}:{len(indices)}",
                    limits=limits,
                    redact_exports=redact_exports,
                    secrets=secrets,
                    model=model,
                )
            )
            loop_covered.update(indices)

    for label, indices in streaks:
        if not set(indices).issubset(loop_covered):
            lo, hi = steps[indices[0]].step_ref.step_index, steps[indices[-1]].step_ref.step_index
            findings.append(
                _make_loop_finding(
                    steps,
                    indices,
                    title=f"Consecutive tool failure loop ({len(indices)}x)",
                    summary=f"{len(indices)} consecutive tool calls failed (steps {lo}..{hi}).",
                    sig=f"tool_streak:{label}:{len(indices)}",
                    limits=limits,
                    redact_exports=redact_exports,
                    secrets=secrets,
                    model=model,
                )
            )
            loop_covered.update(indices)

    peak_reward: float | None = None
    peak_ref: StepRef | None = None
    for idx, step in enumerate(steps):
        if idx not in loop_covered and (classified := step_category(step)) is not None:
            category, summary, sig = classified
            findings.append(
                Finding(
                    finding_id=_finding_id(category, step.step_ref, sig),
                    category=category,
                    severity=Severity.CRITICAL,
                    title=CATEGORY_LABELS[category],
                    summary=f"{summary} at step {step.step_ref.step_index}.",
                    step_ref=step.step_ref,
                    evidence_excerpt=_excerpt(step, limits, redact_exports, secrets),
                    grader_evidence_ref=step.grader_evidence_ref,
                    native_grade=step.native_grade,
                    provenance=FindingProvenance.DETERMINISTIC_RULE,
                    model=model,
                    source_format=step.source_format,
                    signature=sig,
                )
            )
        if step.reward is not None:
            baseline = step.baseline_reward if step.baseline_reward is not None else peak_reward
            if baseline is not None and step.reward < baseline:
                drop = baseline - step.reward
                rel_drop = drop / abs(baseline) if baseline != 0 else 1.0
                if drop >= limits.reward_drop_threshold and rel_drop >= limits.reward_drop_ratio:
                    sig = f"reward_drop:{baseline:.4g}->{step.reward:.4g}"
                    related = (peak_ref,) if step.baseline_reward is None and peak_ref is not None else ()
                    findings.append(
                        Finding(
                            finding_id=_finding_id(FailureCategory.REWARD_REGRESSION, step.step_ref, sig),
                            category=FailureCategory.REWARD_REGRESSION,
                            severity=Severity.CRITICAL,
                            title="Measured reward regressed",
                            summary=f"Reward dropped from {baseline:.4g} to {step.reward:.4g} (delta {-drop:.4g}) at step {step.step_ref.step_index}.",
                            step_ref=step.step_ref,
                            related_refs=related,
                            evidence_excerpt=_excerpt(step, limits, redact_exports, secrets),
                            grader_evidence_ref=step.grader_evidence_ref,
                            native_grade=step.native_grade,
                            provenance=FindingProvenance.DETERMINISTIC_RULE,
                            model=model,
                            source_format=step.source_format,
                            signature=sig,
                        )
                    )
            if peak_reward is None or step.reward > peak_reward:
                peak_reward, peak_ref = step.reward, step.step_ref

    findings.sort(
        key=lambda f: (
            SEVERITY_ORDER[f.severity],
            f.step_ref.trace_path,
            f.step_ref.step_index,
            f.category.value,
            f.finding_id,
        )
    )
    return tuple(findings[: limits.max_findings]), tuple(dict.fromkeys(secrets))
