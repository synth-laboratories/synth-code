"""Strict bounded Glyph board schemas for Hillclimb AR-single and AR-swarm."""

from __future__ import annotations

from synth_code.limits import LIMITS

from synth_code_plugins._sdk.records import NUMBER, record, sequence, text
from synth_code_plugins._sdk.schemas import SchemaCatalog

__all__ = ["AR_CATALOG", "validate_ar_single", "validate_ar_swarm"]


def _optional(schema: dict) -> dict:
    return {**schema, "type": [schema["type"], "null"]}


_SEQ = {"type": "integer", "minimum": 0}
_BOARD_ITEMS_MAX = LIMITS.glyph_ar_board_items_max
_METERS_MAX = LIMITS.glyph_ar_meters_max
_DIFF_LINES_MAX = LIMITS.gepa_ai_glyph_diff_lines
_DIFF_CHARS_MAX = LIMITS.gepa_ai_glyph_diff_line_chars
_FEEDBACK_ROWS_MAX = LIMITS.gepa_ai_glyph_feedback_rows
_REASON_CHARS_MAX = LIMITS.gepa_ai_glyph_reason_chars
_MAX_SLICE_BYTES = 16384

_HELD_OUT = _optional(
    record(
        ("mean_delta", "pairs", "ci_low", "ci_high"),
        mean_delta=NUMBER,
        pairs=_optional(_SEQ),
        ci_low=NUMBER,
        ci_high=NUMBER,
        ci_method=_optional(text(48)),
    )
)

_CANDIDATE = _optional(
    record(
        ("id",),
        id=text(95),
        score=NUMBER,
        split=_optional(text(48)),
        worker=_optional(text(64)),
    )
)

_METER = record(
    ("unit", "source"),
    id=_optional(text(64)),
    label=_optional(text(64)),
    unit={"enum": ["USD", "quota_pct", "wall_seconds", "gpu_hours"]},
    value=NUMBER,
    budget=NUMBER,
    source={"enum": ["receipt", "estimate", "unavailable", "unknown", "in_doubt"]},
    reset_at=_optional(text(48)),
    unpriced_ops=_optional(_SEQ),
)

_TIMELINE_ENTRY = record(
    ("stage", "status"),
    stage=text(64),
    status=text(32),
    detail=_optional(text(160)),
)

_EVALUATOR_RESULT = record(
    ("metric",),
    metric=text(95),
    value=NUMBER,
    baseline=NUMBER,
    delta=NUMBER,
    split=_optional(text(48)),
)

_AR_EXPERIMENT = record(
    ("id", "disposition"),
    id=text(95),
    change=_optional(text(_REASON_CHARS_MAX)),
    evaluation=_optional(text(160)),
    disposition=text(48),
    score=NUMBER,
    parent_score=NUMBER,
    parent=_optional(text(95)),
    plan_diff=_optional(sequence(text(_DIFF_CHARS_MAX), _DIFF_LINES_MAX)),
    policy_diff=_optional(sequence(text(_DIFF_CHARS_MAX), _DIFF_LINES_MAX)),
    evaluator_results=_optional(sequence(_EVALUATOR_RESULT, _METERS_MAX)),
    critic_feedback=_optional(text(_REASON_CHARS_MAX)),
    consult_feedback=_optional(text(_REASON_CHARS_MAX)),
    rationale=_optional(text(_REASON_CHARS_MAX)),
    evidence_refs=_optional(sequence(text(160), _FEEDBACK_ROWS_MAX)),
)

_AR_SINGLE_BASE = record(
    ("cursor", "lifecycle", "stage", "hypothesis", "incumbent", "next_decision"),
    cursor=_SEQ,
    lifecycle=_optional(text(32)),
    heard_at=_optional(text(32)),
    stage=_optional(text(64)),
    hypothesis=_optional(text(_REASON_CHARS_MAX)),
    plan_status=_optional(text(64)),
    incumbent=_CANDIDATE,
    next_decision=_optional(text(_REASON_CHARS_MAX)),
    worker_disposition=_optional(text(64)),
    critic_disposition=_optional(text(64)),
    critic_summary=_optional(text(_REASON_CHARS_MAX)),
    consult_escalations=_optional(_SEQ),
    consult_notes=_optional(sequence(text(160), _FEEDBACK_ROWS_MAX)),
    held_out=_HELD_OUT,
    rows_not_shown=_SEQ,
)

_BLOCKED_ITEM = record(
    ("id", "reason"),
    id=text(95),
    reason=text(160),
    worker=_optional(text(64)),
    role=_optional(text(48)),
)

_AWAITING_ITEM = record(
    ("id", "summary"),
    id=text(95),
    summary=text(160),
    action=_optional(text(95)),
    worker=_optional(text(64)),
)

_SWARM_SPEND = _optional(
    record(
        receipt_micros=_optional(_SEQ),
        estimate_micros=_optional(_SEQ),
        budget_micros=_optional(_SEQ),
        state={"enum": ["measured", "unavailable", "unknown", "in_doubt", None]},
        unpriced_ops=_optional(_SEQ),
    )
)

_EVIDENCE_COUNTS = _optional(
    record(
        (
            "total",
            "passed",
            "failed",
            "error",
            "cancelled",
            "pending",
            "in_doubt",
            "unavailable",
        ),
        total=_SEQ,
        passed=_SEQ,
        failed=_SEQ,
        error=_SEQ,
        cancelled=_SEQ,
        pending=_SEQ,
        in_doubt=_SEQ,
        unavailable=_SEQ,
        deduplicated_container_records=_optional(_SEQ),
    )
)

_VERIFIER_VERDICT = _optional(
    record(
        ("verdict",),
        verdict={"enum": ["passed", "failed", "error", "cancelled", "pending", "in_doubt", "unavailable"]},
        raw_status=_optional(text(48)),
        exit_code={"type": ["integer", "null"]},
        reward=NUMBER,
        reward_state={"enum": ["measured", "unavailable", None]},
        reason=_optional(text(_REASON_CHARS_MAX)),
        source={"enum": ["harbor", "synth_containers", "hillclimb", "unavailable", None]},
        container_status=_optional(text(48)),
    )
)

_OUTPUT_CHANNEL = record(
    ("name", "state"),
    name=text(64),
    state={"enum": ["available", "empty", "unavailable", "unsafe_refused"]},
    lines=sequence(text(_DIFF_CHARS_MAX), 16),
    total_bytes=_optional(_SEQ),
    truncated={"type": "boolean"},
    reason_code=_optional(text(64)),
)

_ATTEMPT_USAGE = _optional(
    record(
        ("state",),
        state={"enum": ["measured", "partial", "unavailable", "in_doubt"]},
        input_tokens=_optional(_SEQ),
        output_tokens=_optional(_SEQ),
        cached_tokens=_optional(_SEQ),
        total_tokens=_optional(_SEQ),
        cost_usd_micros=_optional(_SEQ),
        turns=_optional(_SEQ),
        wall_ms=_optional(_SEQ),
        reason_code=_optional(text(64)),
    )
)

_AR_SWARM_BASE = record(
    ("cursor", "lifecycle", "shared_incumbent"),
    cursor=_SEQ,
    lifecycle=_optional(text(32)),
    heard_at=_optional(text(32)),
    shared_incumbent=_CANDIDATE,
    next_decision=_optional(text(_REASON_CHARS_MAX)),
    controls=_optional(
        record(
            ("pack", "verbs"),
            pack=text(64),
            verbs=sequence({"enum": ["pause", "resume", "cancel"]}, 3),
        )
    ),
    spend=_SWARM_SPEND,
    held_out=_HELD_OUT,
    rows_not_shown=_SEQ,
    source_id=_optional(text(128)),
    content_sha256=_optional(text(96)),
)

_WORKER_HISTORY = record(
    ("experiment", "disposition"),
    experiment=text(95),
    disposition=text(48),
    score=NUMBER,
    summary=_optional(text(160)),
)

_CRITIC_VERDICT = _optional(
    record(
        ("verdict",),
        verdict=text(48),
        reason=_optional(text(_REASON_CHARS_MAX)),
        critic=_optional(text(64)),
    )
)

_MATCHED_COMPARISON = _optional(
    record(
        ("candidate", "baseline"),
        candidate=text(95),
        baseline=text(95),
        split=_optional(text(48)),
        candidate_score=NUMBER,
        baseline_score=NUMBER,
        delta=NUMBER,
        pairs=_optional(_SEQ),
        ci_low=NUMBER,
        ci_high=NUMBER,
        ci_method=_optional(text(48)),
    )
)

_SWARM_WORKER = record(
    ("id", "role", "status"),
    id=text(95),
    role=text(48),
    status=text(32),
    lane=_optional(text(95)),
    progress_done=_optional(_SEQ),
    progress_total=_optional(_SEQ),
    best_score=NUMBER,
    blocked_reason=_optional(text(160)),
    provider=_optional(text(64)),
    history=_optional(sequence(_WORKER_HISTORY, _METERS_MAX)),
    critic_verdict=_CRITIC_VERDICT,
    matched_comparison=_MATCHED_COMPARISON,
    decision_report_id=_optional(text(95)),
    experiment_id=_optional(text(95)),
    attempt_id=_optional(text(95)),
    sandbox_id=_optional(text(128)),
    hypothesis=_optional(text(_REASON_CHARS_MAX)),
    merged_sources=_optional(sequence({"enum": ["harbor", "hillclimb", "synth_containers"]}, 4)),
    producer_refs=_optional(sequence(text(96), 8)),
    harbor_trial_id=_optional(text(64)),
    container_rollout_id=_optional(text(64)),
)

_CHECKPOINT_CANCELLATION = record(
    ("worker_id", "evaluation_id", "attempt", "policy_sha256", "operation_id", "verification_phase", "source_event_seq"),
    worker_id=text(95), evaluation_id=text(160), attempt=text(95),
    policy_sha256=text(64), operation_id=text(160),
    verification_phase={"enum": ["queued", "admission", "running"]}, source_event_seq=_SEQ,
)

_CHECKPOINT_PROMOTION = record(
    ("worker_id", "evaluation_id", "attempt", "policy_sha256", "score", "source_event_seq"),
    worker_id=text(95), evaluation_id=text(160), attempt=text(95),
    policy_sha256=text(64), score=NUMBER, source_event_seq=_SEQ,
)


_LANE_STATE = {"enum": ["working", "settled", "failed", "cancelled", "disqualified", "stale"]}

_LANE_ATTEMPT = record(
    ("slot", "state", "source_event_seq"),
    slot=text(95),
    state=_LANE_STATE,
    score=NUMBER,
    change=_optional(text(_REASON_CHARS_MAX)),
    failure=_optional(text(_REASON_CHARS_MAX)),
    source_event_seq=_SEQ,
)

_SWARM_LANE = record(
    ("worker", "state", "slot", "step", "leads", "attempts"),
    worker=text(95),
    state=_LANE_STATE,
    slot=text(95),
    step=_SEQ,
    activity=_optional(text(160)),
    model=_optional(text(95)),
    best_score=NUMBER,
    best_candidate=_optional(text(95)),
    leads={"type": "boolean"},
    failure=_optional(text(_REASON_CHARS_MAX)),
    cost_usd=NUMBER,
    cost_unreported=_optional(_SEQ),
    attempts=sequence(_LANE_ATTEMPT, _METERS_MAX),
)

_SWARM_CONFLICT = record(
    ("id", "candidate", "workers", "verdict", "reason", "outcome", "source_event_seq"),
    id=text(64),
    candidate=text(95),
    workers=sequence(text(95), _BOARD_ITEMS_MAX),
    score=NUMBER,
    scores=sequence(NUMBER, 4),
    leader=_optional(text(95)),
    leader_score=NUMBER,
    verdict={"enum": ["accept", "reject", "rerun"]},
    reason=text(_REASON_CHARS_MAX),
    reviewer=_optional(text(95)),
    outcome={"enum": ["promoted", "not_promoted"]},
    source_event_seq=_SEQ,
)

_SWARM_FRONTIER = record(
    ("id",),
    id=text(95),
    score=NUMBER,
    worker=_optional(text(64)),
    parent=_optional(text(95)),
    split=_optional(text(48)),
    matched_delta=NUMBER,
)

_SWARM_REPORT = record(
    ("id", "summary", "status"),
    id=text(95),
    summary=text(_REASON_CHARS_MAX),
    status=text(32),
    author=_optional(text(64)),
    role=_optional(text(48)),
    reply_state=_optional(text(64)),
    reply_action=_optional(text(95)),
    candidate=_optional(text(95)),
    request=_optional(text(160)),
)

_SWARM_PROVIDER = record(
    ("id", "status"),
    id=text(64),
    role=_optional(text(48)),
    status=text(32),
    quota_pct=NUMBER,
    fallback=_optional(text(95)),
)

AR_CATALOG = SchemaCatalog(
    "glyph",
    {
        "ar-meter": _METER,
        "ar-single-base": _AR_SINGLE_BASE,
        "ar-single-timeline": _TIMELINE_ENTRY,
        "ar-single-experiment": _AR_EXPERIMENT,
        "ar-swarm-base": _AR_SWARM_BASE,
        "ar-swarm-evidence-counts": _EVIDENCE_COUNTS,
        "ar-swarm-blocked": _BLOCKED_ITEM,
        "ar-swarm-awaiting": _AWAITING_ITEM,
        "ar-swarm-worker": _SWARM_WORKER,
        "ar-swarm-verifier-verdict": _VERIFIER_VERDICT,
        "ar-swarm-output-channel": _OUTPUT_CHANNEL,
        "ar-swarm-usage": _ATTEMPT_USAGE,
        "ar-swarm-checkpoint-cancellation": _CHECKPOINT_CANCELLATION,
        "ar-swarm-checkpoint-promotion": _CHECKPOINT_PROMOTION,
        "ar-swarm-lane": _SWARM_LANE,
        "ar-swarm-conflict": _SWARM_CONFLICT,
        "ar-swarm-frontier": _SWARM_FRONTIER,
        "ar-swarm-report": _SWARM_REPORT,
        "ar-swarm-provider": _SWARM_PROVIDER,
    },
)

_AR_SINGLE_LIST_FIELDS = {
    "meters": ("ar-meter", _METERS_MAX),
    "timeline": ("ar-single-timeline", _BOARD_ITEMS_MAX),
    "experiments": ("ar-single-experiment", _BOARD_ITEMS_MAX),
}

_AR_SWARM_LIST_FIELDS = {
    "blocked_work": ("ar-swarm-blocked", _BOARD_ITEMS_MAX),
    "awaiting_researcher": ("ar-swarm-awaiting", _BOARD_ITEMS_MAX),
    "meters": ("ar-meter", _METERS_MAX),
    "workers": ("ar-swarm-worker", _BOARD_ITEMS_MAX),
    "lanes": ("ar-swarm-lane", _BOARD_ITEMS_MAX),
    "conflicts": ("ar-swarm-conflict", _BOARD_ITEMS_MAX),
    "checkpoint_cancellations": ("ar-swarm-checkpoint-cancellation", _BOARD_ITEMS_MAX),
    "checkpoint_promotions": ("ar-swarm-checkpoint-promotion", _BOARD_ITEMS_MAX),
    "frontier": ("ar-swarm-frontier", _BOARD_ITEMS_MAX),
    "reports": ("ar-swarm-report", _BOARD_ITEMS_MAX),
    "providers": ("ar-swarm-provider", _METERS_MAX),
}


def _validate_list_slices(
    run_id: str, snapshot: dict, slices: dict[str, tuple[str, int]]
) -> None:
    for field, (schema_name, cap) in slices.items():
        if field not in snapshot or snapshot[field] is None:
            continue
        items = snapshot[field]
        if not isinstance(items, list) or len(items) > cap:
            raise ValueError(f"Glyph {field} must be a list of at most {cap} items")
        for item in items:
            AR_CATALOG.encode(schema_name, run_id, item, _MAX_SLICE_BYTES)


def validate_ar_single(run_id: str, snapshot: dict) -> None:
    if not isinstance(snapshot, dict):
        raise ValueError("Glyph ar_single snapshot must be an object")
    if "experiments" not in snapshot:
        raise ValueError("Glyph ar_single snapshot requires experiments")
    base = {k: v for k, v in snapshot.items() if k not in _AR_SINGLE_LIST_FIELDS}
    AR_CATALOG.encode("ar-single-base", run_id, base, _MAX_SLICE_BYTES)
    _validate_list_slices(run_id, snapshot, _AR_SINGLE_LIST_FIELDS)


_WORKER_EVIDENCE_FIELDS = frozenset({"verifier_verdict", "output_channels", "usage"})


def _validate_swarm_workers(run_id: str, workers: object) -> None:
    if workers is None:
        return
    if not isinstance(workers, list) or len(workers) > _BOARD_ITEMS_MAX:
        raise ValueError(f"Glyph workers must be a list of at most {_BOARD_ITEMS_MAX} items")
    for item in workers:
        if not isinstance(item, dict):
            raise TypeError("Glyph worker row must be an object")
        core = {k: v for k, v in item.items() if k not in _WORKER_EVIDENCE_FIELDS}
        AR_CATALOG.encode("ar-swarm-worker", run_id, core, _MAX_SLICE_BYTES)
        if "verifier_verdict" in item and item["verifier_verdict"] is not None:
            AR_CATALOG.encode("ar-swarm-verifier-verdict", run_id, item["verifier_verdict"], _MAX_SLICE_BYTES)
        if "usage" in item and item["usage"] is not None:
            AR_CATALOG.encode("ar-swarm-usage", run_id, item["usage"], _MAX_SLICE_BYTES)
        if "output_channels" in item and item["output_channels"] is not None:
            channels = item["output_channels"]
            if not isinstance(channels, list) or len(channels) > 8:
                raise ValueError("Glyph output_channels must be a list of at most 8 items")
            for channel in channels:
                AR_CATALOG.encode("ar-swarm-output-channel", run_id, channel, _MAX_SLICE_BYTES)


def validate_ar_swarm(run_id: str, snapshot: dict) -> None:
    if not isinstance(snapshot, dict):
        raise ValueError("Glyph ar_swarm snapshot must be an object")
    if "workers" not in snapshot:
        raise ValueError("Glyph ar_swarm snapshot requires workers")
    base = {
        k: v
        for k, v in snapshot.items()
        if k not in _AR_SWARM_LIST_FIELDS and k != "evidence_counts"
    }
    AR_CATALOG.encode("ar-swarm-base", run_id, base, _MAX_SLICE_BYTES)
    if "evidence_counts" in snapshot and snapshot["evidence_counts"] is not None:
        AR_CATALOG.encode("ar-swarm-evidence-counts", run_id, snapshot["evidence_counts"], _MAX_SLICE_BYTES)
    _validate_swarm_workers(run_id, snapshot["workers"])
    other_slices = {k: v for k, v in _AR_SWARM_LIST_FIELDS.items() if k != "workers"}
    _validate_list_slices(run_id, snapshot, other_slices)
