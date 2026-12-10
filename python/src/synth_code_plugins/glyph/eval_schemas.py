"""Strict bounded Glyph board schemas for multi-episode evaluation runs."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from synth_code_plugins._sdk.records import NUMBER, record, sequence, text
from synth_code_plugins._sdk.schemas import SchemaCatalog

__all__ = [
    "EPISODE_STEP_SCHEMA",
    "EVAL_CATALOG",
    "MAX_EPISODE_STEPS_PER_LANE",
    "MAX_STEP_ACTION_CHARS",
    "MAX_STEP_REASON_CHARS",
    "MAX_STEP_REF_CHARS",
    "MAX_STEP_UNLOCKS",
    "EpisodeStep",
    "episode_step_from_wire",
    "episode_step_to_wire",
    "validate_episode_steps",
    "validate_eval_board",
]

EPISODE_STEP_SCHEMA = "synth.glyph-episode-step.v1"
MAX_EPISODE_STEPS_PER_LANE = 512
MAX_STEP_UNLOCKS = 32
MAX_STEP_ACTION_CHARS = 48
MAX_STEP_REASON_CHARS = 95
MAX_STEP_REF_CHARS = 256
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ANSI_CHARS = ("\x1b", "\x9b", "\x9d")
_STEP_WIRE_KEYS = frozenset({
    "run", "arm", "seed", "step", "action", "unlocked",
    "position", "available", "unavailable_reason",
    "rollout_ref", "rollout_sha256",
})
_STEP_REQUIRED_KEYS = frozenset({"run", "arm", "seed", "step"})


def _check_step_text(value: object, label: str, max_len: int) -> str:
    if type(value) is not str or not value:
        raise ValueError(f"{label} must be a non-empty string")
    if len(value) > max_len:
        raise ValueError(f"{label} exceeds {max_len} chars")
    if any(ch in value for ch in _ANSI_CHARS):
        raise ValueError(f"{label} must not contain raw ANSI escapes")
    if any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value):
        raise ValueError(f"{label} must not contain control characters")
    return value


def _check_rollout_ref(value: object, label: str) -> str:
    checked = _check_step_text(value, label, MAX_STEP_REF_CHARS)
    if not checked.strip():
        raise ValueError(f"{label} must not be blank")
    return checked


def _check_sha256(value: object, label: str) -> str:
    if type(value) is not str or not _HEX64_RE.fullmatch(value):
        raise ValueError(f"{label} must be a 64-char lowercase hex digest")
    return value


def _check_position(value: object, label: str) -> tuple[int, int] | None:
    if value is None:
        return None
    if type(value) is not tuple or len(value) != 2:
        raise ValueError(f"{label} must be a (x, y) tuple of non-negative ints or None")
    x, y = value
    if type(x) is not int or type(y) is not int or x < 0 or y < 0:
        raise ValueError(f"{label} coordinates must be non-negative ints")
    return (x, y)


@dataclass(frozen=True, slots=True)
class EpisodeStep:
    """Typed per-step rollout record; unrecorded steps stay explicitly unavailable."""

    run: str
    arm: str
    seed: str
    step: int
    action: str | None
    unlocked: tuple[str, ...]
    position: tuple[int, int] | None = None
    available: bool = True
    unavailable_reason: str | None = None
    rollout_ref: str | None = None
    rollout_sha256: str | None = None

    def __post_init__(self) -> None:
        _check_step_text(self.run, "episode_step.run", 128)
        _check_step_text(self.arm, "episode_step.arm", 80)
        _check_step_text(self.seed, "episode_step.seed", 95)
        if type(self.step) is not int or self.step < 0:
            raise ValueError("episode_step.step must be a non-negative integer")
        if self.action is not None:
            _check_step_text(self.action, "episode_step.action", MAX_STEP_ACTION_CHARS)
        if type(self.unlocked) is not tuple:
            raise ValueError("episode_step.unlocked must be a tuple of strings")
        if len(self.unlocked) > MAX_STEP_UNLOCKS:
            raise ValueError(f"episode_step.unlocked exceeds limit ({MAX_STEP_UNLOCKS})")
        for idx, item in enumerate(self.unlocked):
            _check_step_text(item, f"episode_step.unlocked[{idx}]", 64)
        _check_position(self.position, "episode_step.position")
        if type(self.available) is not bool:
            raise ValueError("episode_step.available must be a boolean")
        if self.unavailable_reason is not None:
            _check_step_text(self.unavailable_reason, "episode_step.unavailable_reason", MAX_STEP_REASON_CHARS)
        if self.rollout_ref is not None:
            _check_rollout_ref(self.rollout_ref, "episode_step.rollout_ref")
        if self.rollout_sha256 is not None:
            _check_sha256(self.rollout_sha256, "episode_step.rollout_sha256")

    @property
    def achievements_available(self) -> bool:
        """Return True when both the step record and achievement deltas were recorded."""
        return self.available and self.unavailable_reason != "achievements_unavailable"

    @property
    def effective_unavailable_reason(self) -> str:
        """Return a concise non-empty label describing why data is absent."""
        return self.unavailable_reason or "step_not_recorded"

    @classmethod
    def unavailable(
        cls,
        *,
        run: str,
        arm: str,
        seed: str,
        step: int,
        reason: str = "step_not_recorded",
        rollout_ref: str | None = None,
        rollout_sha256: str | None = None,
    ) -> EpisodeStep:
        """Build an explicit unrecorded-step sentinel without coercing values to zero."""
        return cls(
            run=run,
            arm=arm,
            seed=seed,
            step=step,
            action=None,
            unlocked=(),
            position=None,
            available=False,
            unavailable_reason=reason,
            rollout_ref=rollout_ref,
            rollout_sha256=rollout_sha256,
        )

    def to_wire(self) -> dict[str, Any]:
        """Serialize strictly to a JSON-compatible dictionary."""
        return episode_step_to_wire(self)

    @classmethod
    def from_wire(cls, raw: object) -> EpisodeStep:
        """Decode and validate a wire dictionary fail-closed."""
        return episode_step_from_wire(raw)


def episode_step_to_wire(step: EpisodeStep) -> dict[str, Any]:
    """Serialize an :class:`EpisodeStep` without coercing missing fields."""
    if not isinstance(step, EpisodeStep):
        raise TypeError("expected EpisodeStep instance")
    wire: dict[str, Any] = {
        "run": step.run,
        "arm": step.arm,
        "seed": step.seed,
        "step": step.step,
        "action": step.action,
        "unlocked": list(step.unlocked),
        "position": None if step.position is None else [step.position[0], step.position[1]],
        "available": step.available,
        "unavailable_reason": step.unavailable_reason,
    }
    if step.rollout_ref is not None:
        wire["rollout_ref"] = step.rollout_ref
    if step.rollout_sha256 is not None:
        wire["rollout_sha256"] = step.rollout_sha256
    return wire


def episode_step_from_wire(raw: object) -> EpisodeStep:
    """Validate and decode a wire dict into a frozen :class:`EpisodeStep`."""
    if not isinstance(raw, dict):
        raise TypeError("episode step wire record must be an object")
    extra = sorted(set(raw) - _STEP_WIRE_KEYS)
    if extra:
        raise ValueError(f"episode step has unexpected keys: {extra}")
    missing = sorted(_STEP_REQUIRED_KEYS - set(raw))
    if missing:
        raise ValueError(f"episode step missing required keys: {missing}")
    raw_unlocked = raw.get("unlocked", [])
    if not isinstance(raw_unlocked, (list, tuple)):
        raise ValueError("episode_step.unlocked must be a list of strings")
    raw_pos = raw.get("position")
    if raw_pos is None:
        pos: tuple[int, int] | None = None
    elif isinstance(raw_pos, (list, tuple)) and len(raw_pos) == 2:
        pos = (raw_pos[0], raw_pos[1])
    else:
        raise ValueError("episode_step.position must be a 2-element list/tuple or null")
    return EpisodeStep(
        run=raw["run"],
        arm=raw["arm"],
        seed=raw["seed"],
        step=raw["step"],
        action=raw.get("action"),
        unlocked=tuple(raw_unlocked),
        position=pos,
        available=raw.get("available", True),
        unavailable_reason=raw.get("unavailable_reason"),
        rollout_ref=raw.get("rollout_ref"),
        rollout_sha256=raw.get("rollout_sha256"),
    )


def validate_episode_steps(
    steps: object,
    *,
    max_steps: int = MAX_EPISODE_STEPS_PER_LANE,
) -> tuple[EpisodeStep, ...]:
    """Validate a bounded sequence of :class:`EpisodeStep` records or wire objects."""
    if type(max_steps) is not int or not 1 <= max_steps <= MAX_EPISODE_STEPS_PER_LANE:
        raise ValueError(f"max_steps must be in 1..{MAX_EPISODE_STEPS_PER_LANE}")
    if not isinstance(steps, (list, tuple)):
        raise TypeError("episode steps must be a list or tuple")
    if len(steps) > max_steps:
        raise ValueError(f"episode steps exceed limit ({len(steps)} > {max_steps})")
    parsed: list[EpisodeStep] = []
    seen: set[tuple[str, str, str, int]] = set()
    for item in steps:
        record_step = item if isinstance(item, EpisodeStep) else episode_step_from_wire(item)
        key = (record_step.run, record_step.arm, record_step.seed, record_step.step)
        if key in seen:
            raise ValueError(f"duplicate episode step for {key!r}")
        seen.add(key)
        parsed.append(record_step)
    return tuple(sorted(parsed, key=lambda item: (item.run, item.arm, item.seed, item.step)))


def _optional(schema: dict) -> dict:
    return {**schema, "type": [schema["type"], "null"]}


_SEQ = {"type": "integer", "minimum": 0}
_BOOL = {"type": "boolean"}
_MAX_EVAL_SLICE_BYTES = 24_576

_EVAL_COUNTS = record(
    (
        "planned", "launched", "running", "waiting", "queued",
        "ended", "eligible", "judged", "unmeasured", "failed", "lost",
    ),
    planned=_SEQ, launched=_SEQ, running=_SEQ, waiting=_SEQ, queued=_SEQ,
    ended=_SEQ, eligible=_SEQ, judged=_SEQ, unmeasured=_SEQ, failed=_SEQ, lost=_SEQ,
)
_COUNT_ITEM = record(("name", "count"), name=text(95), count=_SEQ)

_EVAL_META_KEYS = frozenset({
    "target", "protocol", "world", "world_levels", "policy_label",
    "model", "model_returned", "provider", "effort",
    "max_steps", "max_calls", "max_seconds", "max_usd", "aggregate_max_usd",
    "parallelism", "engine_sha256", "native_source_sha256", "achievement_definition",
})
_EVAL_META = record(
    target=_optional(text(64)),
    protocol=_optional(text(64)),
    world=_optional(text(64)),
    world_levels=_optional(_SEQ),
    policy_label=_optional(text(80)),
    model=_optional(text(128)),
    model_returned=_optional(text(128)),
    provider=_optional(text(48)),
    effort=_optional(text(32)),
    max_steps=_optional(_SEQ),
    max_calls=_optional(_SEQ),
    max_seconds=_optional(_SEQ),
    max_usd=NUMBER,
    aggregate_max_usd=NUMBER,
    parallelism=_optional(_SEQ),
    engine_sha256=_optional(text(64)),
    native_source_sha256=_optional(text(64)),
    achievement_definition=_optional(text(128)),
)

_EVAL_SUMMARY = record(
    ("phase",),
    phase={"enum": ["queued", "running", "waiting", "settled", "incomplete"]},
    cohort_mean_reward=NUMBER,
    cohort_min_reward=NUMBER,
    cohort_median_reward=NUMBER,
    cohort_max_reward=NUMBER,
    provisional_mean_reward=NUMBER,
    leading_settled_lane=_optional(text(95)),
    total_calls=_optional(_SEQ),
    total_prompt_tokens=_optional(_SEQ),
    total_completion_tokens=_optional(_SEQ),
    total_cached_tokens=_optional(_SEQ),
    total_estimated_usd=NUMBER,
    cost_basis=_optional(text(48)),
    achievement_totals=sequence(_COUNT_ITEM, 12),
    stop_reasons=sequence(_COUNT_ITEM, 12),
    last_event_ms=_optional(_SEQ),
)

_LANE_RECEIPT_KEYS = frozenset({
    "calls", "prompt_tokens", "completion_tokens", "cached_tokens",
    "estimated_usd", "cost_basis", "checkpoint_rel", "checkpoint_sha256",
    "frame_rel", "result_rel", "result_sha256", "last_event_ms",
    "model_returned", "error_summary", "benchmark_eligible",
})
_UNLOCK_ENTRY = record(
    ("step", "name"),
    step=_SEQ,
    name=text(64),
    frame_rel=_optional(text(160)),
    checkpoint_rel=_optional(text(160)),
    checkpoint_sha256=_optional(text(64)),
)
_POSITION_FIELD = {
    "type": ["array", "null"],
    "minItems": 2,
    "maxItems": 2,
    "items": _SEQ,
}
_EPISODE_STEP_ENTRY = record(
    ("run", "arm", "seed", "step", "action", "unlocked", "position", "available", "unavailable_reason"),
    run=text(128),
    arm=text(80),
    seed=text(95),
    step=_SEQ,
    action=_optional(text(MAX_STEP_ACTION_CHARS)),
    unlocked=sequence(text(64), MAX_STEP_UNLOCKS),
    position=_POSITION_FIELD,
    available=_BOOL,
    unavailable_reason=_optional(text(MAX_STEP_REASON_CHARS)),
    rollout_ref=_optional(text(MAX_STEP_REF_CHARS)),
    rollout_sha256=_optional(text(64)),
)
_LANE_CORE = record(
    ("id", "seed", "status", "step", "reward_state", "achievement_count"),
    id=text(95),
    seed=_SEQ,
    policy_label=_optional(text(80)),
    request_id=_optional(text(64)),
    attempt_id=_optional(text(64)),
    attempt_count=_SEQ,
    prior_attempt=_optional(text(64)),
    status={"enum": ["queued", "waiting", "running", "completed", "error", "cancelled", "in_doubt", "lost"]},
    waiting_on=_optional(text(64)),
    finality=_optional(text(32)),
    step=_SEQ,
    max_steps=_optional(_SEQ),
    reward=NUMBER,
    reward_state={"enum": ["measured", "provisional", "unavailable"]},
    unavailable_reason=_optional(text(95)),
    unavailable_blame=_optional(text(48)),
    reward_delta=NUMBER,
    reward_history=sequence(NUMBER, 16),
    achievement_count=_SEQ,
    achievements=sequence(text(64), 32),
    latest_unlock=_optional(text(64)),
    level=_optional(_SEQ),
    action=_optional(text(48)),
    stop_reason=_optional(text(95)),
)
_LANE_RECEIPTS = record(
    calls=_optional(_SEQ),
    prompt_tokens=_optional(_SEQ),
    completion_tokens=_optional(_SEQ),
    cached_tokens=_optional(_SEQ),
    estimated_usd=NUMBER,
    cost_basis=_optional(text(48)),
    checkpoint_rel=_optional(text(160)),
    checkpoint_sha256=_optional(text(64)),
    frame_rel=_optional(text(160)),
    result_rel=_optional(text(160)),
    result_sha256=_optional(text(64)),
    last_event_ms=_optional(_SEQ),
    model_returned=_optional(text(128)),
    error_summary=_optional(text(160)),
    benchmark_eligible=_optional(_BOOL),
)

EVAL_CATALOG = SchemaCatalog(
    "glyph",
    {
        "eval-counts": _EVAL_COUNTS,
        "eval-summary": _EVAL_SUMMARY,
        "eval-meta": _EVAL_META,
        "eval-lane": _LANE_CORE,
        "eval-lane-receipts": _LANE_RECEIPTS,
        "eval-unlock": _UNLOCK_ENTRY,
        "eval-episode-step": _EPISODE_STEP_ENTRY,
    },
)


def validate_eval_board(run_id: str, payload: dict) -> None:
    """Validate an eval board header and every per-seed lane against bounded schemas."""
    if not isinstance(payload, dict):
        raise TypeError("eval board must be an object")
    lanes = payload.get("lanes")
    if not isinstance(lanes, list) or len(lanes) > 32:
        raise ValueError("eval.lanes must be a bounded list (<= 32)")
    counts = payload.get("counts")
    EVAL_CATALOG.encode("eval-counts", run_id, counts, 4096)
    meta = {k: v for k, v in payload.items() if k in _EVAL_META_KEYS}
    summary = {k: v for k, v in payload.items() if k not in _EVAL_META_KEYS and k not in {"lanes", "counts"}}
    EVAL_CATALOG.encode("eval-meta", run_id, meta, _MAX_EVAL_SLICE_BYTES)
    EVAL_CATALOG.encode("eval-summary", run_id, summary, _MAX_EVAL_SLICE_BYTES)
    for lane in lanes:
        if not isinstance(lane, dict):
            raise TypeError("eval lane must be an object")
        unlocks = lane.get("unlock_history")
        if not isinstance(unlocks, list) or len(unlocks) > 12:
            raise ValueError("eval lane unlock_history must be a bounded list (<= 12)")
        for entry in unlocks:
            EVAL_CATALOG.encode("eval-unlock", run_id, entry, 1024)
        lane_steps = lane.get("episode_steps")
        if lane_steps is not None:
            if not isinstance(lane_steps, list) or len(lane_steps) > MAX_EPISODE_STEPS_PER_LANE:
                raise ValueError(f"eval lane episode_steps must be a bounded list (<= {MAX_EPISODE_STEPS_PER_LANE})")
            for step_entry in lane_steps:
                EVAL_CATALOG.encode("eval-episode-step", run_id, step_entry, 1024)
                if isinstance(step_entry, dict):
                    if step_entry.get("rollout_ref") is not None:
                        _check_rollout_ref(step_entry["rollout_ref"], "episode_step.rollout_ref")
                    if step_entry.get("rollout_sha256") is not None:
                        _check_sha256(step_entry["rollout_sha256"], "episode_step.rollout_sha256")
        receipts = {k: v for k, v in lane.items() if k in _LANE_RECEIPT_KEYS}
        core = {
            k: v
            for k, v in lane.items()
            if k not in _LANE_RECEIPT_KEYS and k not in {"unlock_history", "episode_steps"}
        }
        EVAL_CATALOG.encode("eval-lane", run_id, core, 4096)
        EVAL_CATALOG.encode("eval-lane-receipts", run_id, receipts, 4096)
