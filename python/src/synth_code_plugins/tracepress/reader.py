"""Bounded trace parsing with exact line/byte offsets and verified ``open_step`` reader."""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .containment import discover_targets, open_contained_file, resolve_root
from .contracts import (
    DEFAULT_LIMITS,
    AnalysisLimits,
    NormalizedStep,
    OversizePolicy,
    SourceStatus,
    StepRef,
    StepWindow,
    TracePressError,
    TracePressErrorCode,
)
from .normalize import (
    extract_native_grade,
    normalize_atif_step,
    normalize_harbor_result,
    normalize_record,
    normalize_span_row,
)
from .redact import clip_text, redact_text

__all__ = (
    "ParsedTrace",
    "discover_targets",
    "open_contained_file",
    "open_step",
    "read_trace_file",
    "resolve_root",
)

_JSON_WS = " \t\r\n"


@dataclass(frozen=True, slots=True)
class ParsedTrace:
    """Normalized records, freshness state, and digest for one trace file."""

    rel_path: str
    source_format: str
    status: SourceStatus
    steps: tuple[NormalizedStep, ...]
    bytes_read: int
    truncated: bool
    stale_age_seconds: float | None
    content_sha256: str
    native_grade: float | None
    incomplete_spans: int
    detail: str | None = None


def _skip_ws(text: str, pos: int) -> int:
    length = len(text)
    while pos < length and text[pos] in _JSON_WS:
        pos += 1
    return pos


def _freshness(st: os.stat_result, limits: AnalysisLimits, now: float) -> tuple[SourceStatus, float]:
    age = max(0.0, now - st.st_mtime)
    if limits.stale_after_seconds is not None and age > limits.stale_after_seconds:
        return SourceStatus.STALE, age
    return SourceStatus.FRESH, age


def _read_bounded_bytes(
    stream: Any, st: os.stat_result, rel_path: str, limits: AnalysisLimits, policy: OversizePolicy
) -> tuple[bytes, bool]:
    if st.st_size > limits.max_file_bytes and policy is OversizePolicy.REFUSE:
        raise TracePressError(
            TracePressErrorCode.FILE_TOO_LARGE,
            rel_path,
            f"file size {st.st_size} exceeds max_file_bytes={limits.max_file_bytes}",
        )
    raw = stream.read(limits.max_file_bytes + 1)
    if len(raw) > limits.max_file_bytes:
        if policy is OversizePolicy.REFUSE:
            raise TracePressError(
                TracePressErrorCode.FILE_TOO_LARGE,
                rel_path,
                f"file read exceeded max_file_bytes={limits.max_file_bytes}",
            )
        return raw[: limits.max_file_bytes], True
    return raw, False


def _scan_json_locations(text: str, array_key: str) -> list[tuple[Any, int, int]]:
    """Decode each item inside top-level ``array_key`` with exact (1-based line, UTF-8 byte_offset)."""
    decoder = json.JSONDecoder()
    pos = _skip_ws(text, 0)
    if pos >= len(text) or text[pos] != "{":
        return []
    pos += 1
    last_char, last_byte, last_line = 0, 0, 1

    def _locate(char_index: int) -> tuple[int, int]:
        nonlocal last_char, last_byte, last_line
        chunk = text[last_char:char_index]
        last_byte += len(chunk.encode("utf-8"))
        last_line += chunk.count("\n")
        last_char = char_index
        return last_line, last_byte

    items: list[tuple[Any, int, int]] = []
    while (pos := _skip_ws(text, pos)) < len(text) and text[pos] != "}":
        key, pos = decoder.raw_decode(text, pos)
        pos = _skip_ws(text, pos)
        if pos >= len(text) or text[pos] != ":":
            break
        pos = _skip_ws(text, pos + 1)
        if key == array_key and pos < len(text) and text[pos] == "[":
            pos += 1
            while (pos := _skip_ws(text, pos)) < len(text) and text[pos] != "]":
                line_no, byte_off = _locate(pos)
                elem, pos = decoder.raw_decode(text, pos)
                items.append((elem, line_no, byte_off))
                pos = _skip_ws(text, pos)
                if pos < len(text) and text[pos] == ",":
                    pos += 1
            return items
        _, pos = decoder.raw_decode(text, pos)
        pos = _skip_ws(text, pos)
        if pos < len(text) and text[pos] == ",":
            pos += 1
    return items


def _find_top_level_key(text: str, candidates: tuple[str, ...]) -> tuple[int, int]:
    decoder = json.JSONDecoder()
    pos = _skip_ws(text, 0)
    if pos >= len(text) or text[pos] != "{":
        return 1, 0
    pos += 1
    while (pos := _skip_ws(text, pos)) < len(text) and text[pos] != "}":
        key_start = pos
        key, pos = decoder.raw_decode(text, pos)
        if key in candidates:
            prefix = text[:key_start]
            return prefix.count("\n") + 1, len(prefix.encode("utf-8"))
        pos = _skip_ws(text, pos)
        if pos < len(text) and text[pos] == ":":
            pos = _skip_ws(text, pos + 1)
        _, pos = decoder.raw_decode(text, pos)
        pos = _skip_ws(text, pos)
        if pos < len(text) and text[pos] == ",":
            pos += 1
    return 1, 0


def _sibling_native_grade(root_dir: Path, grader_ref: str | None, limits: AnalysisLimits) -> float | None:
    if grader_ref is None:
        return None
    stream, st, rel_posix = open_contained_file(root_dir, grader_ref)
    with stream:
        raw, _ = _read_bounded_bytes(stream, st, rel_posix, limits, OversizePolicy.REFUSE)
    doc = json.loads(raw.decode("utf-8"))
    return extract_native_grade(doc) if isinstance(doc, Mapping) else None


def read_trace_file(
    root_dir: Path,
    target: Path | str,
    *,
    limits: AnalysisLimits = DEFAULT_LIMITS,
    oversize_policy: OversizePolicy = OversizePolicy.REFUSE,
    now: float | None = None,
    trial_id: str | None = None,
    grader_evidence_ref: str | None = None,
) -> ParsedTrace:
    """Safely read and normalize one JSONL, NDJSON, ATIF, Harbor, or span trace file."""
    clock = time.time() if now is None else now
    stream, st, rel_posix = open_contained_file(root_dir, target)
    with stream:
        raw, byte_truncated = _read_bounded_bytes(stream, st, rel_posix, limits, oversize_policy)
    status, age = _freshness(st, limits, clock)
    if byte_truncated:
        status = SourceStatus.OVERSIZED
    digest = hashlib.sha256(raw).hexdigest()
    paired_grade = (
        _sibling_native_grade(root_dir, grader_evidence_ref, limits)
        if grader_evidence_ref and grader_evidence_ref != rel_posix
        else None
    )
    if rel_posix.endswith((".jsonl", ".ndjson")):
        return _parse_jsonl(
            raw, rel_posix, status, age, digest, byte_truncated, limits, oversize_policy,
            trial_id, grader_evidence_ref, paired_grade,
        )
    if rel_posix.endswith(".json"):
        if byte_truncated:
            return ParsedTrace(
                rel_posix, "json", SourceStatus.OVERSIZED, (), len(raw), True, age, digest,
                paired_grade, 0, detail="JSON trace truncated at max_file_bytes before parsing",
            )
        return _parse_json(
            raw, rel_posix, status, age, digest, limits, oversize_policy,
            trial_id, grader_evidence_ref, paired_grade,
        )
    raise TracePressError(
        TracePressErrorCode.UNSUPPORTED_FORMAT,
        rel_posix,
        "supported extensions are .jsonl, .ndjson, and .json",
    )


def _parse_jsonl(
    raw: bytes,
    rel_posix: str,
    status: SourceStatus,
    age: float,
    digest: str,
    byte_truncated: bool,
    limits: AnalysisLimits,
    oversize_policy: OversizePolicy,
    trial_id: str | None,
    grader_ref: str | None,
    paired_grade: float | None,
) -> ParsedTrace:
    steps: list[NormalizedStep] = []
    truncated = byte_truncated
    detail: str | None = "truncated at max_file_bytes" if byte_truncated else None
    offset = 0
    lines = raw.splitlines(keepends=True)
    for line_no, raw_line in enumerate(lines, start=1):
        line_offset = offset
        offset += len(raw_line)
        if byte_truncated and line_no == len(lines) and not raw_line.endswith(b"\n"):
            break
        if len(raw_line) > limits.max_line_bytes:
            if oversize_policy is OversizePolicy.REFUSE:
                raise TracePressError(
                    TracePressErrorCode.LINE_TOO_LARGE,
                    f"{rel_posix}:{line_no}",
                    f"line byte length {len(raw_line)} exceeds max_line_bytes={limits.max_line_bytes}",
                )
            truncated, status = True, SourceStatus.OVERSIZED
            detail = f"truncated at line {line_no} exceeding max_line_bytes"
            break
        stripped = raw_line.strip()
        if not stripped:
            continue
        if len(steps) >= limits.max_records_per_file:
            if oversize_policy is OversizePolicy.REFUSE:
                raise TracePressError(
                    TracePressErrorCode.TOO_MANY_RECORDS,
                    f"{rel_posix}:{line_no}",
                    f"record count exceeds max_records_per_file={limits.max_records_per_file}",
                )
            truncated, status = True, SourceStatus.OVERSIZED
            detail = f"truncated at max_records_per_file={limits.max_records_per_file}"
            break
        try:
            obj = json.loads(stripped.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TracePressError(
                TracePressErrorCode.MALFORMED_TRACE,
                f"{rel_posix}:{line_no}@{line_offset}",
                f"invalid JSONL record: {exc}",
            ) from exc
        if not isinstance(obj, Mapping):
            raise TracePressError(
                TracePressErrorCode.MALFORMED_TRACE,
                f"{rel_posix}:{line_no}@{line_offset}",
                "each JSONL trace record must be a JSON object",
            )
        steps.append(
            normalize_record(
                obj,
                trace_path=rel_posix,
                step_index=len(steps),
                line_number=line_no,
                byte_offset=line_offset,
                snippet_chars=limits.max_snippet_chars,
                default_trial_id=trial_id,
                grader_evidence_ref=grader_ref,
                native_grade=paired_grade,
            )
        )
    fmt = steps[0].source_format if steps else "jsonl"
    return ParsedTrace(
        rel_posix, fmt, status, tuple(steps), len(raw), truncated, age, digest, paired_grade, 0, detail
    )


def _cap_records(
    located: list[tuple[Any, int, int]],
    rel_posix: str,
    limits: AnalysisLimits,
    policy: OversizePolicy,
    status: SourceStatus,
) -> tuple[list[tuple[Any, int, int]], bool, str | None, SourceStatus]:
    if len(located) <= limits.max_records_per_file:
        return located, False, None, status
    if policy is OversizePolicy.REFUSE:
        raise TracePressError(
            TracePressErrorCode.TOO_MANY_RECORDS,
            rel_posix,
            f"record count {len(located)} exceeds max_records_per_file={limits.max_records_per_file}",
        )
    return (
        located[: limits.max_records_per_file],
        True,
        f"truncated at max_records_per_file={limits.max_records_per_file}",
        SourceStatus.OVERSIZED,
    )


def _parse_json(
    raw: bytes,
    rel_posix: str,
    status: SourceStatus,
    age: float,
    digest: str,
    limits: AnalysisLimits,
    oversize_policy: OversizePolicy,
    trial_id: str | None,
    grader_ref: str | None,
    paired_grade: float | None,
) -> ParsedTrace:
    try:
        text = raw.decode("utf-8")
        doc = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TracePressError(
            TracePressErrorCode.MALFORMED_TRACE, rel_posix, f"invalid JSON trace: {exc}"
        ) from exc
    if not isinstance(doc, Mapping):
        raise TracePressError(
            TracePressErrorCode.MALFORMED_TRACE, rel_posix, "JSON trace root must be an object"
        )
    if isinstance(doc.get("steps"), list):
        located, truncated, detail, status = _cap_records(
            _scan_json_locations(text, "steps"), rel_posix, limits, oversize_policy, status
        )
        session_id = doc.get("session_id") if isinstance(doc.get("session_id"), str) else None
        steps = tuple(
            normalize_atif_step(
                item, session_id=session_id, trace_path=rel_posix, step_index=idx,
                line_number=line_no, byte_offset=byte_off, snippet_chars=limits.max_snippet_chars,
                default_trial_id=trial_id, grader_evidence_ref=grader_ref, native_grade=paired_grade,
            )
            for idx, (item, line_no, byte_off) in enumerate(located)
            if isinstance(item, Mapping)
        )
        return ParsedTrace(rel_posix, "atif", status, steps, len(raw), truncated, age, digest, paired_grade, 0, detail)
    if doc.get("source") == "tracepress-spans" and isinstance(doc.get("rows"), list):
        located, truncated, detail, status = _cap_records(
            _scan_json_locations(text, "rows"), rel_posix, limits, oversize_policy, status
        )
        steps = tuple(
            normalize_span_row(
                item, source_name=str(doc["source"]), trace_path=rel_posix, step_index=idx,
                line_number=line_no, byte_offset=byte_off, snippet_chars=limits.max_snippet_chars,
            )
            for idx, (item, line_no, byte_off) in enumerate(located)
            if isinstance(item, Mapping)
        )
        incomplete = sum(1 for step in steps if step.duration_ms is None)
        return ParsedTrace(
            rel_posix, "tracepress_spans", status, steps, len(raw), truncated, age, digest,
            paired_grade, incomplete, detail,
        )
    line_no, byte_off = _find_top_level_key(text, ("exception_info", "error", "verifier_result", "status", "reward"))
    step = normalize_harbor_result(
        doc, trace_path=rel_posix, line_number=line_no, byte_offset=byte_off,
        snippet_chars=limits.max_snippet_chars, trial_id=trial_id,
    )
    return ParsedTrace(rel_posix, "harbor_result", status, (step,), len(raw), False, age, digest, step.native_grade, 0)


def open_step(
    step_ref: StepRef,
    *,
    root_dir: Path,
    context_window: int = 2,
    limits: AnalysisLimits = DEFAULT_LIMITS,
    redact: bool = True,
) -> StepWindow:
    """Open the verified step at ``step_ref`` with strict containment and bounded context."""
    if not isinstance(step_ref, StepRef):
        raise TracePressError(TracePressErrorCode.INVALID_STEP_REF, "step_ref", "expected StepRef")
    if type(context_window) is not int or context_window < 0:
        raise TracePressError(TracePressErrorCode.INVALID_LIMITS, "context_window", "must be int >= 0")
    clamped = min(context_window, limits.max_context_window)
    truncated = clamped < context_window
    parsed = read_trace_file(
        root_dir, step_ref.trace_path, limits=limits, oversize_policy=OversizePolicy.REFUSE,
        trial_id=step_ref.trial_id,
    )
    if step_ref.step_index >= len(parsed.steps):
        raise TracePressError(
            TracePressErrorCode.STEP_NOT_FOUND,
            step_ref.uri(),
            f"step_index {step_ref.step_index} out of range (records={len(parsed.steps)})",
        )
    target = parsed.steps[step_ref.step_index]
    if target.step_ref.line_number != step_ref.line_number or target.step_ref.byte_offset != step_ref.byte_offset:
        raise TracePressError(
            TracePressErrorCode.STEP_NOT_FOUND,
            step_ref.uri(),
            f"expected line={target.step_ref.line_number} offset={target.step_ref.byte_offset}",
        )
    if step_ref.event_id is not None and target.step_ref.event_id != step_ref.event_id:
        raise TracePressError(
            TracePressErrorCode.STEP_NOT_FOUND,
            step_ref.uri(),
            f"event_id mismatch: expected {target.step_ref.event_id!r}",
        )
    redacted_kinds: list[str] = []
    remaining_bytes = limits.max_context_bytes

    def _serialize(step: NormalizedStep) -> dict[str, Any] | None:
        nonlocal remaining_bytes, truncated
        preview, text = step.raw_preview, clip_text(step.text, limits.max_snippet_chars)
        error = clip_text(step.error, limits.max_snippet_chars) if step.error else None
        if redact:
            preview, k1 = redact_text(preview)
            text, k2 = redact_text(text)
            redacted_kinds.extend((*k1, *k2))
            if error is not None:
                error, k3 = redact_text(error)
                redacted_kinds.extend(k3)
        entry: dict[str, Any] = {
            "step_ref": step.step_ref.to_dict(),
            "role": step.role,
            "kind": step.kind,
            "tool_name": step.tool_name,
            "status": step.status,
            "exit_code": step.exit_code,
            "reward": step.reward,
            "stop_reason": step.stop_reason,
            "duration_ms": step.duration_ms,
            "text": text,
            "error": error,
            "preview": preview,
        }
        size = len(json.dumps(entry, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        if size > remaining_bytes:
            truncated = True
            return None
        remaining_bytes -= size
        return entry

    target_entry = _serialize(target)
    if target_entry is None:
        raise TracePressError(
            TracePressErrorCode.FILE_TOO_LARGE,
            step_ref.uri(),
            f"step payload exceeds max_context_bytes={limits.max_context_bytes}",
        )
    before_rows: list[Mapping[str, Any]] = []
    for step in reversed(parsed.steps[max(0, step_ref.step_index - clamped) : step_ref.step_index]):
        if (encoded := _serialize(step)) is None:
            break
        before_rows.append(encoded)
    before_rows.reverse()
    after_rows: list[Mapping[str, Any]] = []
    for step in parsed.steps[step_ref.step_index + 1 : min(len(parsed.steps), step_ref.step_index + clamped + 1)]:
        if (encoded := _serialize(step)) is None:
            break
        after_rows.append(encoded)
    return StepWindow(
        target_ref=target.step_ref,
        target_record=target_entry,
        before=tuple(before_rows),
        after=tuple(after_rows),
        context_window_used=clamped,
        truncated=truncated,
        redacted_kinds=tuple(dict.fromkeys(redacted_kinds)),
        source_format=parsed.source_format,
        source_sha256=parsed.content_sha256,
    )
