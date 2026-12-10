"""Per-format trace record normalization into ``NormalizedStep``."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any

from .contracts import NormalizedStep, StepRef
from .redact import clip_text, redact_text, sanitize_display

__all__ = (
    "clip_text",
    "extract_native_grade",
    "normalize_atif_step",
    "normalize_harbor_result",
    "normalize_record",
    "normalize_span_row",
    "redact_text",
    "sanitize_display",
)


_FACT_IN_PROGRESS_PHASES = frozenset({"pending", "running", "queued", "in_progress"})
_FACT_FAILED_STATUSES = frozenset(
    {"failed", "failure", "error", "errored", "refused", "timed_out", "timeout", "crashed"}
)


def _as_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _as_int(value: object) -> int | None:
    return value if type(value) is int else None


def _as_number(value: object) -> float | None:
    return float(value) if type(value) in (int, float) and math.isfinite(value) else None


def _content_text(value: object) -> tuple[str, bool, str | None]:
    if isinstance(value, str):
        return value, False, None
    if isinstance(value, list):
        parts: list[str] = []
        has_tools, tool_name = False, None
        for block in value:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping):
                if str(block.get("type", "")) in ("tool_use", "tool_call", "function_call"):
                    has_tools = True
                    tool_name = tool_name or _as_str(block.get("name"))
                text = block.get("text") or block.get("content") or block.get("output")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts), has_tools, tool_name
    if isinstance(value, Mapping):
        text = value.get("text") or value.get("message") or value.get("output")
        if isinstance(text, str):
            return text, False, _as_str(value.get("name"))
    return "", False, None


def _extract_tokens(container: Mapping[str, Any]) -> tuple[int | None, int | None]:
    usage = container.get("usage") or container.get("metrics")
    if not isinstance(usage, Mapping):
        return None, None
    tin = _as_int(usage.get("input_tokens") or usage.get("prompt_tokens"))
    tout = _as_int(usage.get("output_tokens") or usage.get("completion_tokens"))
    return (tin if tin is not None and tin >= 0 else None), (
        tout if tout is not None and tout >= 0 else None
    )


def _error_string(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, Mapping):
        keys = ("code", "type", "exception_type", "message", "exception_message", "reason", "detail")
        parts = [str(value[k]) for k in keys if isinstance(value.get(k), str) and value.get(k)]
        return ": ".join(parts) if parts else json.dumps(value, sort_keys=True, ensure_ascii=False)
    return None


def extract_native_grade(doc: Mapping[str, Any]) -> float | None:
    """Read a finite numeric grade from a Harbor or trace result document without mutation."""
    for key in ("reward", "score"):
        if (direct := _as_number(doc.get(key))) is not None:
            return direct
    verifier = doc.get("verifier_result")
    rewards = verifier.get("rewards") if isinstance(verifier, Mapping) else None
    if isinstance(rewards, Mapping):
        for key in ("reward", "score", "accuracy", "pass"):
            if (candidate := _as_number(rewards.get(key))) is not None:
                return candidate
        values = [v for v in (_as_number(item) for item in rewards.values()) if v is not None]
        if values:
            return sum(values) / len(values)
    return None


def _preview(obj: Mapping[str, Any], limit: int) -> str:
    return clip_text(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str), limit)


def normalize_record(
    record: Mapping[str, Any],
    *,
    trace_path: str,
    step_index: int,
    line_number: int,
    byte_offset: int,
    snippet_chars: int,
    default_trial_id: str | None = None,
    grader_evidence_ref: str | None = None,
    native_grade: float | None = None,
) -> NormalizedStep:
    """Normalize one JSONL/NDJSON record from Synth Code, Glyph, Claude/Codex, or rollout logs."""
    body = record.get("body") if isinstance(record.get("body"), Mapping) else None
    payload = record.get("payload") if isinstance(record.get("payload"), Mapping) else None
    if _as_str(record.get("schema")) == "synth.trace-stream-event.v2" and body is not None:
        return _normalize_glyph_event(
            record, body, trace_path, step_index, line_number, byte_offset, snippet_chars,
            default_trial_id, grader_evidence_ref, native_grade,
        )
    if "seq" in record and "kind" in record and payload is not None:
        return _normalize_journal_event(
            record, payload, trace_path, step_index, line_number, byte_offset, snippet_chars,
            default_trial_id, grader_evidence_ref, native_grade,
        )
    event_id = _as_str(record.get("event_id")) or _as_str(record.get("id")) or _as_str(record.get("uuid"))
    if event_id is None and _as_int(record.get("seq")) is not None:
        event_id = str(record["seq"])
    ref = StepRef(
        trace_path,
        _as_str(record.get("run_id")) or _as_str(record.get("session_id")),
        _as_str(record.get("trial_id")) or default_trial_id,
        _as_str(record.get("episode_id")) or _as_str(record.get("span_ref")),
        step_index,
        event_id,
        line_number,
        byte_offset,
    )
    role = _as_str(record.get("role")) or _as_str(record.get("source")) or _as_str(record.get("actor")) or "event"
    kind = _as_str(record.get("kind")) or _as_str(record.get("type")) or _as_str(record.get("event")) or role
    msg_source = next((record[k] for k in ("content", "message", "output", "text") if record.get(k) is not None), None)
    text, has_tools, block_tool = _content_text(msg_source)
    if isinstance(record.get("tool_calls"), list) and record["tool_calls"]:
        has_tools = True
        first = record["tool_calls"][0]
        if isinstance(first, Mapping):
            block_tool = block_tool or _as_str(first.get("function_name")) or _as_str(first.get("name"))
    status = _as_str(record.get("status")) or _as_str(record.get("state"))
    if record.get("is_error") is True and status is None:
        status = "error"
    error = _error_string(record.get("error")) or _error_string(record.get("exception"))
    if error is None and record.get("is_error") is True:
        error = text.strip() or "tool_error"
    exit_code = _as_int(record.get("exit_code"))
    if exit_code is None:
        exit_code = _as_int(record.get("returncode"))
    reward = _as_number(record.get("reward"))
    if reward is None:
        reward = _as_number(record.get("score"))
    tin, tout = _extract_tokens(record)
    fmt = "session_jsonl" if ("type" in record and ("content" in record or "message" in record)) else "rollout_jsonl"
    return NormalizedStep(
        step_ref=ref,
        source_format=fmt,
        role=role,
        kind=kind,
        tool_name=_as_str(record.get("tool_name")) or _as_str(record.get("tool")) or block_tool,
        text=text,
        error=error,
        status=status,
        exit_code=exit_code,
        reward=reward,
        baseline_reward=_as_number(record.get("baseline_reward")),
        stop_reason=_as_str(record.get("stop_reason")) or _as_str(record.get("finish_reason")),
        duration_ms=_as_number(record.get("duration_ms")),
        has_tool_calls=has_tools,
        tokens_in=tin,
        tokens_out=tout,
        raw_preview=_preview(record, snippet_chars),
        grader_evidence_ref=grader_evidence_ref,
        native_grade=native_grade if native_grade is not None else reward,
    )


def _resolve_fact_rows(
    inner: Mapping[str, Any], dialect: str | None
) -> tuple[list[Any], str, str]:
    identity = inner.get("row_identity")
    if isinstance(identity, Mapping):
        path = identity.get("rows")
        if isinstance(path, list) and path and all(isinstance(part, str) and part for part in path):
            cursor: Any = inner
            for part in path:
                if not isinstance(cursor, Mapping):
                    return [], "world", "episode"
                cursor = cursor.get(part)
            if isinstance(cursor, list):
                subject_key = _as_str(identity.get("subject")) or "world"
                episode_key = _as_str(identity.get("episode")) or "episode"
                return cursor, subject_key, episode_key
    if dialect == "heldout-verification":
        verification = inner.get("verification")
        if isinstance(verification, Mapping) and isinstance(verification.get("worlds"), list):
            return verification["worlds"], "world", "episode"
    return [], "world", "episode"


def _format_fact_row_label(
    row: Mapping[str, Any], index: int, subject_key: str, episode_key: str
) -> str:
    subject = row.get(subject_key)
    if isinstance(subject, (str, int)) and not isinstance(subject, bool) and subject != "":
        head = f"{subject_key}={subject}"
    else:
        head = f"row={index}"
    details: list[str] = []
    episode = _as_str(row.get(episode_key))
    if episode is not None and episode_key != subject_key:
        details.append(f"{episode_key}={episode}")
    witness = _as_str(row.get("witness"))
    if witness is not None:
        details.append(f"witness={witness}")
    return f"{head} ({', '.join(details)})" if details else head


def _extract_source_fact_signal(
    payload: Mapping[str, Any],
) -> tuple[str | None, str | None, float | None, float | None]:
    inner = payload.get("payload")
    if not isinstance(inner, Mapping):
        return None, None, None, None
    dialect = _as_str(payload.get("dialect"))
    rows, subject_key, episode_key = _resolve_fact_rows(inner, dialect)
    if not rows:
        return None, None, None, None
    issues: list[str] = []
    worst_drop: tuple[float, float, float] | None = None
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            continue
        label = _format_fact_row_label(row, index, subject_key, episode_key)
        row_status = _as_str(row.get("status")) or _as_str(row.get("search_phase"))
        phase = (row_status or "").lower()
        row_error = _error_string(row.get("error")) or _error_string(row.get("exception"))
        if row_error is not None or phase in _FACT_FAILED_STATUSES:
            issues.append(f"{label}: {row_error or row_status}")
            continue
        base = _as_number(row.get("baseline_reward"))
        cand = _as_number(row.get("candidate_reward"))
        if phase not in _FACT_IN_PROGRESS_PHASES:
            if base is not None and cand is None:
                issues.append(f"{label}: missing candidate_reward (baseline_reward={base:g})")
                continue
            if "candidate_reward" in row and cand is None:
                issues.append(f"{label}: missing candidate_reward")
                continue
            if "baseline_reward" in row and base is None and cand is not None:
                issues.append(f"{label}: missing baseline_reward (candidate_reward={cand:g})")
                continue
        if base is not None and cand is not None and cand < base:
            delta = cand - base
            if worst_drop is None or delta < worst_drop[0]:
                worst_drop = (delta, cand, base)
    fact_status: str | None = None
    fact_error: str | None = None
    if issues:
        tag = dialect or _as_str(payload.get("source")) or "source.fact"
        fact_status = "failed"
        fact_error = f"evaluation_failed: {tag} reported {len(issues)} faulted row(s): " + "; ".join(issues)
    fact_reward, fact_base = (worst_drop[1], worst_drop[2]) if worst_drop is not None else (None, None)
    return fact_status, fact_error, fact_reward, fact_base


def _normalize_journal_event(
    record: Mapping[str, Any],
    payload: Mapping[str, Any],
    trace_path: str,
    step_index: int,
    line_number: int,
    byte_offset: int,
    snippet_chars: int,
    default_trial_id: str | None,
    grader_evidence_ref: str | None,
    native_grade: float | None,
) -> NormalizedStep:
    kind = str(record["kind"])
    ref = StepRef(
        trace_path,
        _as_str(record.get("run_id")) or _as_str(record.get("run")),
        _as_str(record.get("trial_id")) or default_trial_id,
        _as_str(record.get("turn")),
        step_index,
        f"seq:{record['seq']}",
        line_number,
        byte_offset,
    )
    status = _as_str(payload.get("status"))
    error = _error_string(payload.get("error")) or _error_string(payload.get("refusal"))
    stop_reason = _as_str(payload.get("stop_reason"))
    outcome = payload.get("outcome")
    if isinstance(outcome, Mapping):
        status = status or _as_str(outcome.get("kind"))
        error = error or _error_string(outcome.get("error")) or _error_string(outcome.get("reason"))
        stop_reason = stop_reason or _as_str(outcome.get("stop_reason"))
    if kind.endswith((".failed", ".refused", ".timed_out", ".error")) and status is None:
        status = "failed"
    reward, baseline_reward = _as_number(payload.get("reward")), _as_number(payload.get("baseline_reward"))
    pair = payload.get("pair")
    if isinstance(pair, Mapping) and pair.get("disposition") == "scored":
        reward, baseline_reward = _as_number(pair.get("candidate")), _as_number(pair.get("baseline"))
    if kind == "source.fact":
        fact_status, fact_error, fact_reward, fact_base = _extract_source_fact_signal(payload)
        status = status or fact_status
        error = error or fact_error
        if reward is None and fact_reward is not None:
            reward, baseline_reward = fact_reward, fact_base
    text, has_tools, _ = _content_text(
        payload.get("message") or payload.get("text") or payload.get("summary") or payload.get("parts")
    )
    tin, tout = _extract_tokens(payload)
    return NormalizedStep(
        step_ref=ref,
        source_format="synth_code_journal",
        role=_as_str(record.get("role")) or _as_str(payload.get("role")) or "journal",
        kind=kind,
        tool_name=_as_str(payload.get("tool")) or _as_str(payload.get("tool_name")) or _as_str(payload.get("name")),
        text=text,
        error=error,
        status=status,
        exit_code=_as_int(payload.get("exit_code")),
        reward=reward,
        baseline_reward=baseline_reward,
        stop_reason=stop_reason,
        has_tool_calls=has_tools,
        tokens_in=tin,
        tokens_out=tout,
        raw_preview=_preview(record, snippet_chars),
        grader_evidence_ref=grader_evidence_ref,
        native_grade=native_grade if native_grade is not None else reward,
    )


def _normalize_glyph_event(
    record: Mapping[str, Any],
    body: Mapping[str, Any],
    trace_path: str,
    step_index: int,
    line_number: int,
    byte_offset: int,
    snippet_chars: int,
    default_trial_id: str | None,
    grader_evidence_ref: str | None,
    native_grade: float | None,
) -> NormalizedStep:
    ref = StepRef(
        trace_path,
        _as_str(record.get("run_id")),
        default_trial_id or _as_str(record.get("subject")),
        _as_str(body.get("world")) or _as_str(body.get("attempt")),
        step_index,
        _as_str(record.get("event_id")) or str(record.get("seq", step_index)),
        line_number,
        byte_offset,
    )
    error = _error_string(body.get("error"))
    status = _as_str(body.get("termination")) or _as_str(body.get("lifecycle"))
    failed_attempts = body.get("failed_attempts")
    if (
        isinstance(failed_attempts, list)
        and failed_attempts
        and error is None
        and isinstance(failed_attempts[-1], Mapping)
    ):
        error, status = _error_string(failed_attempts[-1]), "error"
    reward = _as_number(body.get("reward"))
    if reward is None:
        reward = _as_number(body.get("score"))
    return NormalizedStep(
        step_ref=ref,
        source_format="glyph_stream_v2",
        role="stream",
        kind=str(record.get("kind", "glyph.event")),
        error=error,
        status=status,
        stop_reason=_as_str(body.get("stop_reason")),
        reward=reward,
        raw_preview=_preview(record, snippet_chars),
        grader_evidence_ref=grader_evidence_ref,
        native_grade=native_grade if native_grade is not None else reward,
    )


def normalize_atif_step(
    step: Mapping[str, Any],
    *,
    session_id: str | None,
    trace_path: str,
    step_index: int,
    line_number: int,
    byte_offset: int,
    snippet_chars: int,
    default_trial_id: str | None = None,
    grader_evidence_ref: str | None = None,
    native_grade: float | None = None,
) -> NormalizedStep:
    """Normalize one ATIF-v1.x trajectory step."""
    extra = step.get("extra") if isinstance(step.get("extra"), Mapping) else {}
    step_id = step.get("step_id")
    event_id = f"step:{step_id}" if step_id is not None else f"seq:{extra.get('journal_sequence', step_index)}"
    ref = StepRef(trace_path, session_id, default_trial_id, _as_str(extra.get("turn")), step_index, event_id, line_number, byte_offset)
    role = _as_str(step.get("source")) or _as_str(extra.get("role")) or "agent"
    tool_calls = step.get("tool_calls") if isinstance(step.get("tool_calls"), list) else []
    tool_name = (
        _as_str(tool_calls[0].get("function_name")) or _as_str(tool_calls[0].get("name"))
        if tool_calls and isinstance(tool_calls[0], Mapping)
        else None
    ) or _as_str(extra.get("tool_name"))
    text, block_tools, block_tool = _content_text(step.get("message"))
    error = _error_string(step.get("error")) or _error_string(extra.get("error"))
    exit_code = _as_int(extra.get("exit_code"))
    status = _as_str(step.get("status")) or _as_str(extra.get("status"))
    obs = step.get("observation")
    if isinstance(obs, Mapping) and isinstance(obs.get("results"), list):
        for res in obs["results"]:
            if isinstance(res, Mapping):
                if res.get("is_error") is True:
                    status = status or "error"
                    error = error or _error_string(res.get("error")) or _as_str(res.get("content"))
                exit_code = exit_code if exit_code is not None else _as_int(res.get("exit_code"))
                tool_name = tool_name or _as_str(res.get("function_name")) or _as_str(res.get("name"))
    tin, tout = _extract_tokens(step)
    return NormalizedStep(
        step_ref=ref,
        source_format="atif",
        role=role,
        kind=f"atif.{role}",
        tool_name=tool_name or block_tool,
        text=text,
        error=error,
        status=status,
        exit_code=exit_code,
        reward=_as_number(extra.get("reward")),
        baseline_reward=_as_number(extra.get("baseline_reward")),
        stop_reason=_as_str(step.get("stop_reason")) or _as_str(extra.get("stop_reason")),
        has_tool_calls=bool(tool_calls) or block_tools,
        tokens_in=tin,
        tokens_out=tout,
        raw_preview=_preview(step, snippet_chars),
        grader_evidence_ref=grader_evidence_ref,
        native_grade=native_grade,
    )


def normalize_span_row(
    row: Mapping[str, Any],
    *,
    source_name: str,
    trace_path: str,
    step_index: int,
    line_number: int,
    byte_offset: int,
    snippet_chars: int,
) -> NormalizedStep:
    """Normalize one ``tracepress-spans`` row, keeping missing duration_ms as None."""
    span_ref = _as_str(row.get("span_ref")) or f"span/{step_index}"
    operation = _as_str(row.get("operation")) or "span"
    ref = StepRef(trace_path, source_name, None, span_ref, step_index, span_ref, line_number, byte_offset)
    return NormalizedStep(
        step_ref=ref,
        source_format="tracepress_spans",
        role="span",
        kind=operation,
        tool_name=operation,
        text=f"{operation} calls={row.get('calls')}",
        error=_error_string(row.get("error")),
        status=_as_str(row.get("status")),
        duration_ms=_as_number(row.get("duration_ms")),
        raw_preview=_preview(row, snippet_chars),
    )


def normalize_harbor_result(
    doc: Mapping[str, Any],
    *,
    trace_path: str,
    line_number: int,
    byte_offset: int,
    snippet_chars: int,
    trial_id: str | None,
) -> NormalizedStep:
    """Normalize a Harbor job or trial ``result.json`` while preserving native grades read-only."""
    native_grade = extract_native_grade(doc)
    run_id = _as_str(doc.get("id")) or _as_str(doc.get("job_id")) or _as_str(doc.get("trial_name"))
    error = _error_string(doc.get("exception_info")) or _error_string(doc.get("error"))
    status = _as_str(doc.get("status")) or ("error" if error is not None else None)
    ref = StepRef(trace_path, run_id, trial_id, run_id, 0, run_id or "result", line_number, byte_offset)
    return NormalizedStep(
        step_ref=ref,
        source_format="harbor_result",
        role="grader",
        kind="harbor.result",
        error=error,
        status=status,
        exit_code=_as_int(doc.get("exit_code")),
        reward=native_grade,
        stop_reason=_as_str(doc.get("stop_reason")),
        raw_preview=_preview(doc, snippet_chars),
        grader_evidence_ref=trace_path,
        native_grade=native_grade,
    )
