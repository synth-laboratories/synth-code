"""TracePress failure-diagnosis bundled pack (SYN-6641)."""

from __future__ import annotations

import json
import os
import stat
import time
from hashlib import sha256
from pathlib import Path
from typing import Any

from synth_code.limits import LIMITS
from synth_code_plugins._sdk.contracts import Health
from synth_code_plugins._sdk.pack import SourcePublisher, load_pack
from synth_code_plugins._sdk.records import COUNT, NUMBER, record, sequence, text

from .analyzer import MapHook, analyze_traces, classify_steps, compare_traces
from .cache import AnalysisCache, CachedMapResult, make_cache_key
from .contracts import (
    ANALYZER_VERSION,
    DEFAULT_LIMITS,
    GLYPH_PAYLOAD_SCHEMA,
    STEP_REF_SCHEMA,
    TRACEPRESS_SCHEMA,
    AnalysisLimits,
    AnalysisReport,
    AnalysisScope,
    FailureCategory,
    FailureCluster,
    Finding,
    FindingProvenance,
    NormalizedStep,
    OversizePolicy,
    Severity,
    SourceCoverage,
    SourceStatus,
    StageName,
    StageProgress,
    StageStatus,
    StepRef,
    StepWindow,
    TraceDiff,
    TracePressError,
    TracePressErrorCode,
    UsageSummary,
    validate_provider_route,
)
from .glyph_view import (
    CLUSTER_MARK_KIND,
    SPAN_MARK_KIND,
    build_cluster_bar_mark,
    build_glyph_payload,
    layout,
    pack_state_payload,
    present,
    register_tracepress_marks,
    render_report_text,
    responsive,
)
from .normalize import redact_text
from .reader import (
    ParsedTrace,
    discover_targets,
    open_contained_file,
    open_step,
    read_trace_file,
)

__all__ = (
    "ANALYZER_VERSION",
    "CLUSTER_MARK_KIND",
    "DEFAULT_LIMITS",
    "GLYPH_PAYLOAD_SCHEMA",
    "PACK",
    "SPAN_MARK_KIND",
    "STATE",
    "STEP_REF_SCHEMA",
    "TRACEPRESS_SCHEMA",
    "AnalysisCache",
    "AnalysisLimits",
    "AnalysisReport",
    "AnalysisScope",
    "CachedMapResult",
    "FailureCategory",
    "FailureCluster",
    "Finding",
    "FindingProvenance",
    "MapHook",
    "NormalizedStep",
    "OversizePolicy",
    "ParsedTrace",
    "Severity",
    "SourceCoverage",
    "SourceStatus",
    "StageName",
    "StageProgress",
    "StageStatus",
    "StepRef",
    "StepWindow",
    "TraceDiff",
    "TracePressError",
    "TracePressErrorCode",
    "UsageSummary",
    "analyze_traces",
    "build_cluster_bar_mark",
    "build_glyph_payload",
    "classify_steps",
    "compare_traces",
    "discover_targets",
    "follow",
    "layout",
    "make_cache_key",
    "open_contained_file",
    "open_step",
    "pack_state_payload",
    "present",
    "read_trace_file",
    "redact_text",
    "register_tracepress_marks",
    "render_report_text",
    "validate_provider_route",
)

_POLL_INTERVAL_SECONDS = 0.5


def _read_snapshot_file(path: Path) -> bytes:
    limit = DEFAULT_LIMITS.max_state_payload_bytes
    parent_fd = os.open(path.parent.resolve(strict=True), os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("TracePress snapshot endpoint must be a regular file")
        if st.st_size > limit:
            raise ValueError("TracePress snapshot exceeds the source byte bound")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("TracePress snapshot exceeds the source byte bound")
    return raw


def follow(source: SourcePublisher, endpoint: str | None) -> None:
    """Publish a retained TracePress state snapshot file to the authenticated source gateway."""
    if not endpoint:
        raise ValueError("TracePress requires a diagnosis snapshot file path")
    path = Path(endpoint)
    run: str | None = None
    previous: bytes | None = None
    heartbeat = 0.0
    while True:
        raw = _read_snapshot_file(path)
        data: dict[str, Any] = json.loads(raw.decode("utf-8"))
        source.validate(data)
        if run is None:
            run = str(data["run"])
            source.bind_job(run, data)
        elif run != data["run"]:
            raise ValueError("TracePress report identity changed")
        if raw != previous:
            source.fact(f"{source.job_key}-{sha256(raw).hexdigest()[:32]}", data)
            source.update(data)
            previous = raw
        if time.monotonic() >= heartbeat:
            degraded = bool(data.get("sources_stale") or data.get("sources_missing"))
            source.health(Health.STALE if degraded else Health.CONNECTED)
            heartbeat = time.monotonic() + LIMITS.source_heartbeat_seconds
        time.sleep(_POLL_INTERVAL_SECONDS)


_CLUSTER = record(
    ("category", "count", "severity"),
    category=text(48),
    count=COUNT,
    severity=text(16),
)
_OPENED_STEP = record(
    ("event", "kind", "step_index", "output"),
    event=text(96),
    kind=text(64),
    step_index=COUNT,
    output=text(320),
    exit_code=NUMBER,
)
_STAGE = record(
    ("name", "status", "processed", "total"),
    name=text(16),
    status=text(16),
    processed=COUNT,
    total=COUNT,
)
_OPENED_GRADER = record(
    ("path", "status", "output"),
    path=text(192),
    status=text(32),
    output=text(192),
    native_grade=NUMBER,
)
_FINDING = record(
    ("id", "category", "status", "title", "step_uri", "line_number", "byte_offset"),
    id=text(64),
    category=text(48),
    status=text(24),
    title=text(80),
    step_uri=text(192),
    line_number=COUNT,
    byte_offset=COUNT,
    native_grade=NUMBER,
    excerpt=text(160),
    opened_step=_OPENED_STEP,
    opened_grader=_OPENED_GRADER,
    inspection_fault=text(64),
)
STATE = record(
    (
        "run",
        "status",
        "provenance",
        "provider_route",
        "sources_total",
        "sources_parsed",
        "sources_missing",
        "sources_stale",
        "sources_corrupt",
        "records_read",
        "cache_hits",
        "cache_misses",
        "finding_count",
        "critical_count",
        "clusters",
        "findings",
    ),
    run=text(64),
    status=text(32),
    provenance=text(32),
    provider_route=text(64),
    sources_total=COUNT,
    sources_parsed=COUNT,
    sources_missing=COUNT,
    sources_stale=COUNT,
    sources_corrupt=COUNT,
    records_read=COUNT,
    cache_hits=COUNT,
    cache_misses=COUNT,
    total_tokens=COUNT,
    insufficient_model_evidence=COUNT,
    stages=sequence(_STAGE, len(StageName)),
    finding_count=COUNT,
    critical_count=COUNT,
    clusters=sequence(_CLUSTER, DEFAULT_LIMITS.max_state_clusters),
    findings=sequence(_FINDING, DEFAULT_LIMITS.max_state_findings),
)

PACK = load_pack(
    __name__,
    {"tracepress-state": STATE, "finding-key": text(64)},
    present,
    follow,
    responsive=responsive,
)
