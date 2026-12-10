"""Glyph source projection and isolated version-one pack tool adapter."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import sys
from collections import Counter
from itertools import islice
from pathlib import Path
from statistics import mean, median
from subprocess import TimeoutExpired

COUNTS = ("ended", "planned", "judged", "queued", "running")
MAX_REQUEST_BYTES = 65_536
MAX_REPLY_BYTES = 33_280
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_SOURCE_ENTRIES = 4096
_SOURCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class BackendError(Exception):
    def __init__(self, code: str, stage: str, cause: str):
        super().__init__(code)
        self.detail = {"code": code, "stage": stage, "cause": cause}


_EXTENSION_METRICS = {
    "harbor:step": "recorded steps",
    "containers:rollout": "recorded rollouts",
    "craftax:episode": "recorded episodes",
    "hillclimb:pareto": "pareto records",
}


def _check_map_body(body: object) -> tuple[list[str], int | None]:
    if not isinstance(body, dict):
        raise TypeError("Malformed Craftax map rows in Glyph projection")
    rows = body.get("rows")
    if (
        type(rows) is not list
        or not 1 <= len(rows) <= 24
        or any(type(row) is not str or not 1 <= len(row) <= 96 for row in rows)
        or len({len(row) for row in rows}) != 1
    ):
        raise ValueError("Malformed Craftax map rows in Glyph projection")
    step = body.get("step")
    if step is not None and (type(step) is not int or step < 0):
        raise ValueError("Malformed Craftax map step")
    return rows, step


def _is_step_regression(prev_rollout: object, prev_step: object, rollout_id: str | None, step: int | None) -> bool:
    return (
        rollout_id is not None
        and prev_rollout == rollout_id
        and type(prev_step) is int
        and type(step) is int
        and step < prev_step
    )


def _extra_projection(projection):
    counts = Counter(event["kind"] for event in projection["extensions"])
    if "containers:rollout" in counts:
        counts["containers:rollout"] = len({
            event["subject"] for event in projection["extensions"]
            if event["kind"] == "containers:rollout"
        })
    metrics = [
        {"name": label, "value": counts[kind]}
        for kind, label in _EXTENSION_METRICS.items()
        if kind in counts
    ]
    map_events = sorted(
        (event for event in projection["extensions"] if event["kind"] == "craftax:map"),
        key=lambda event: (event["seq"], event["event_id"]),
    )
    if not map_events:
        return metrics, [], None, None, {}
    latest_map = None
    trial_maps: dict[str, dict] = {}
    for event in map_events:
        body = event["body"]
        try:
            event_rows, event_step = _check_map_body(body)
        except (TypeError, ValueError):
            continue
        rollout_id = body.get("rollout")
        if not (isinstance(rollout_id, str) and 1 <= len(rollout_id) <= 95 and rollout_id.isprintable()):
            rollout_id = None
        if latest_map is None or not _is_step_regression(
            latest_map["body"].get("rollout"), latest_map["body"].get("step"), rollout_id, event_step
        ):
            latest_map = event
        for key in (
            body.get("trial"),
            body.get("candidate"),
            body.get("rollout"),
            event.get("subject") if event.get("subject") != projection["run_id"] else None,
        ):
            if not (isinstance(key, str) and 1 <= len(key) <= 95 and key.isprintable()):
                continue
            existing = trial_maps.get(key)
            if existing is not None and _is_step_regression(
                existing.get("rollout"), existing.get("step"), rollout_id, event_step
            ):
                continue
            if len(trial_maps) >= 32 and key not in trial_maps:
                del trial_maps[next(iter(trial_maps))]
            entry = {"rows": event_rows, "step": event_step}
            if rollout_id is not None:
                entry["rollout"] = rollout_id
            trial_maps[key] = entry
    # Always fail closed if the latest recorded map event is malformed.
    _check_map_body(map_events[-1]["body"])
    rows, step = _check_map_body(latest_map["body"])
    map_rollout = (
        latest_map["body"].get("trial")
        or latest_map["body"].get("candidate")
        or latest_map["body"].get("rollout")
    )
    if not (isinstance(map_rollout, str) and 1 <= len(map_rollout) <= 95 and map_rollout.isprintable()):
        map_rollout = None
    return metrics, rows, step, map_rollout, trial_maps


class WorkloadMismatch(ValueError):
    """A Glyph journal does not declare the workload required by its consumer."""


def _authoritative_snapshot_event(projection, kind: str, label: str):
    """Fold run-scoped authoritative snapshots by the originating monotonic cursor."""
    latest = None
    for event in projection["extensions"]:
        if (
            event["kind"] != kind
            or event["delivery"] != "authoritative"
            or event["subject"] != projection["run_id"]
        ):
            continue
        body = event["body"]
        cursor = body.get("cursor")
        if type(cursor) is not int or cursor < 0:
            raise ValueError(f"Invalid {label} cursor")
        if latest is None or cursor > latest["body"]["cursor"]:
            latest = event
        elif cursor == latest["body"]["cursor"]:
            if event["producer_id"] != latest["producer_id"] and body != latest["body"]:
                raise ValueError(f"Conflicting {label} producers at cursor {cursor}")
            if event["seq"] > latest["seq"]:
                latest = event
    return latest


def _authoritative_snapshot(projection, kind: str, label: str):
    latest = _authoritative_snapshot_event(projection, kind, label)
    return latest["body"] if latest is not None else None


def _hillclimb_progress(projection):
    """Fold run-scoped authoritative snapshots by the originating Hillclimb cursor."""
    return _authoritative_snapshot(projection, "hillclimb:progress", "Hillclimb progress")


_MAX_EVAL_LANES = 32
_MAX_EVAL_EVENT_BYTES = 16_384
_MAX_REWARD_HISTORY = 16
_MAX_UNLOCK_HISTORY = 12
_MAX_EPISODE_STEPS = 512
_MAX_STEP_UNLOCKS = 32
_TERMINAL_EVAL_STATES = frozenset({"completed", "error", "cancelled", "in_doubt", "lost"})
_STEP_INT_FIELDS = (
    "max_steps", "calls", "prompt_tokens", "completion_tokens",
    "cached_tokens", "level", "observed_at_ms",
)
_RESULT_INT_FIELDS = (
    "steps", "max_steps", "calls", "prompt_tokens",
    "completion_tokens", "cached_tokens", "observed_at_ms",
)


def _finite_number(value: object) -> float | None:
    return float(value) if type(value) in (int, float) and math.isfinite(float(value)) else None


def _nonneg_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _opt_checked(body: dict, key: str, label: str, parse):
    raw = body.get(key)
    if raw is None:
        return None
    parsed = parse(raw)
    if parsed is None:
        raise ValueError(f"Malformed {label}.{key}")
    return parsed


def _bounded_str(value: object, limit: int) -> str | None:
    if isinstance(value, str) and value:
        cleaned = value.replace("\r", " ").replace("\n", " ").strip()
        return cleaned[:limit] if cleaned else None
    return None


def _parse_step_position(body: dict, kind: str) -> list[int] | None:
    raw = body.get("position")
    if raw is None:
        return None
    if (
        type(raw) is not list
        or len(raw) != 2
        or type(raw[0]) is not int
        or type(raw[1]) is not int
        or raw[0] < 0
        or raw[1] < 0
    ):
        raise ValueError(f"Malformed {kind}.position")
    return [raw[0], raw[1]]


def _parse_step_available(body: dict, kind: str) -> bool:
    raw = body.get("available")
    if raw is None:
        return True
    if type(raw) is not bool:
        raise ValueError(f"Malformed {kind}.available")
    return raw


def _build_episode_step_wire(
    run_id: str,
    arm: str,
    seed_label: str,
    step_num: int,
    body: dict,
    step_unlocked: list[str],
    *,
    has_achievements: bool,
    available: bool,
) -> dict:
    reason = _bounded_str(body.get("unavailable_reason"), 95)
    if not available:
        reason = reason or "step_not_recorded"
    elif not has_achievements:
        reason = reason or "achievements_unavailable"
    return {
        "run": run_id[:128],
        "arm": arm[:80],
        "seed": seed_label[:95],
        "step": step_num,
        "action": _bounded_str(body.get("action"), 48),
        "unlocked": step_unlocked[:_MAX_STEP_UNLOCKS],
        "position": _parse_step_position(body, "eval:episode_step"),
        "available": available,
        "unavailable_reason": reason,
    }


def _collect_capture_steps(projection: dict) -> tuple[dict[str, dict[int, tuple[int, str, dict]]], dict[str, str]]:
    """Collect bounded per-attempt ``craftax:episode_step`` streams and capture warnings."""
    steps_by_att: dict[str, dict[int, tuple[int, str, dict]]] = {}
    warnings_by_att: dict[str, str] = {}
    records = projection.get("records") or {}
    for rec in records.values():
        if rec.get("kind") != "problem":
            continue
        body = rec.get("body") or {}
        if body.get("stage") == "step_capture" and isinstance(body.get("attempt"), str):
            warnings_by_att[body["attempt"]] = _bounded_str(body.get("code"), 95) or "capture_unavailable"
    extensions = sorted(projection.get("extensions") or (), key=lambda e: (e["seq"], e["event_id"]))
    for event in extensions:
        if event["kind"] != "craftax:episode_step":
            continue
        body = _validate_eval_body("craftax:episode_step", event["body"], ("step",))
        step = _nonneg_int(body.get("step"))
        if step is None:
            raise ValueError("Malformed craftax:episode_step.step")
        raw_action = body.get("action")
        if raw_action is not None and type(raw_action) is not str:
            raise ValueError("Malformed craftax:episode_step.action")
        invalid = body.get("invalid")
        if invalid is not None and type(invalid) is not bool:
            raise ValueError("Malformed craftax:episode_step.invalid")
        _parse_step_position(body, "craftax:episode_step")
        _parse_step_available(body, "craftax:episode_step")
        att_id = body.get("attempt") if isinstance(body.get("attempt"), str) and body.get("attempt") else event["subject"]
        per_att = steps_by_att.setdefault(att_id, {})
        if step not in per_att and len(per_att) < _MAX_EPISODE_STEPS:
            per_att[step] = (event["seq"], event["event_id"], body)
    return steps_by_att, warnings_by_att


def extract_episode_steps(projection: dict, *, arm: str | None = None) -> dict[str, list[dict]]:
    """Extract bounded per-seed ``EpisodeStep`` wire records from a folded Glyph projection."""
    run_id = _bounded_str(projection.get("run_id"), 128) or "unknown-run"
    records = projection.get("records") or {}
    run_body = (records.get(projection.get("run_id"), {})).get("body") or {}
    default_arm = _bounded_str(arm or run_body.get("policy_label") or run_id, 80) or "default"
    extensions = sorted(projection.get("extensions") or (), key=lambda e: (e["seq"], e["event_id"]))
    steps_by_att, warnings_by_att = _collect_capture_steps(projection)
    for event in extensions:
        if event["kind"] != "eval:episode_step":
            continue
        body = _validate_eval_body("eval:episode_step", event["body"], _STEP_INT_FIELDS)
        step = _nonneg_int(body.get("step"))
        if step is None:
            raise ValueError("Malformed eval:episode_step.step")
        _parse_step_position(body, "eval:episode_step")
        _parse_step_available(body, "eval:episode_step")
        per_att = steps_by_att.setdefault(event["subject"], {})
        if step not in per_att and len(per_att) < _MAX_EPISODE_STEPS:
            per_att[step] = (event["seq"], event["event_id"], body)
    by_seed: dict[str, list[dict]] = {}
    for att_id in sorted(set(steps_by_att) | set(warnings_by_att)):
        att_body = (records.get(att_id, {})).get("body") or {}
        req_body = (records.get(att_body.get("request", ""), {})).get("body") or {}
        seed_raw = att_body.get("seed", req_body.get("seed"))
        seed_label = (
            _bounded_str(att_body.get("lane_id") or req_body.get("lane_id"), 95)
            or (f"seed-{seed_raw:02d}" if type(seed_raw) is int and seed_raw >= 0 else _bounded_str(seed_raw, 95))
            or _bounded_str(att_id, 95)
            or "seed-unknown"
        )
        lane_arm = _bounded_str(arm or att_body.get("policy_label") or req_body.get("policy_label") or att_body.get("policy"), 80) or default_arm
        step_map = steps_by_att.get(att_id, {})
        if not step_map:
            by_seed[seed_label] = [_build_episode_step_wire(run_id, lane_arm, seed_label, 0, {"unavailable_reason": warnings_by_att[att_id]}, [], has_achievements=False, available=False)]
            continue
        seen_ach: set[str] = set()
        entries: list[dict] = []
        for s_num in sorted(step_map)[:_MAX_EPISODE_STEPS]:
            sb = step_map[s_num][2]
            raw_ach = sb.get("achievements")
            has_ach = raw_ach is not None
            delta: list[str] = []
            for raw_a in raw_ach or ():
                a_name = _bounded_str(raw_a, 64)
                if a_name and a_name not in seen_ach:
                    seen_ach.add(a_name)
                    delta.append(a_name)
            entries.append(_build_episode_step_wire(run_id, lane_arm, seed_label, s_num, sb, delta, has_achievements=has_ach, available=_parse_step_available(sb, "eval:episode_step")))
        by_seed[seed_label] = entries
    return by_seed


def project_episode_steps(path: Path, *, arm: str | None = None) -> dict[str, list[dict]]:
    """Fold a Glyph journal path and return bounded per-seed ``EpisodeStep`` wire records."""
    from synth_glyph.cli import project

    return extract_episode_steps(project(Path(path)), arm=arm)


def _validate_eval_body(kind: str, body: object, int_fields: tuple[str, ...]) -> dict:
    if not isinstance(body, dict):
        raise TypeError(f"Malformed {kind} body")
    encoded = json.dumps(body, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > _MAX_EVAL_EVENT_BYTES:
        raise ValueError(f"Oversized {kind} body ({len(encoded)} > {_MAX_EVAL_EVENT_BYTES} bytes)")
    for key in int_fields:
        _opt_checked(body, key, kind, _nonneg_int)
    for key in ("reward", "reward_delta", "estimated_usd"):
        if key in body:
            _opt_checked(body, key, kind, _finite_number)
    ach = body.get("achievements")
    if ach is not None and (not isinstance(ach, list) or any(not isinstance(item, str) for item in ach)):
        raise ValueError(f"Malformed {kind}.achievements")
    return body


def _compress_reward_history(values: list[float], limit: int = _MAX_REWARD_HISTORY) -> list[float]:
    if len(values) <= limit:
        return [round(v, 4) for v in values]
    pivots: list[float] = [values[0]]
    for idx in range(1, len(values) - 1):
        if values[idx] != values[idx - 1]:
            pivots.append(values[idx])
    pivots.append(values[-1])
    if len(pivots) <= limit:
        return [round(v, 4) for v in pivots]
    return [round(pivots[i * (len(pivots) - 1) // (limit - 1)], 4) for i in range(limit)]


def _coalesce_int(primary: dict, secondary: dict, key: str) -> int | None:
    val = _nonneg_int(primary.get(key))
    return val if val is not None else _nonneg_int(secondary.get(key))


def _eval_lane_reward(
    judg_rec: dict | None, status: str, latest_step_body: dict, raw_rewards: list[float]
) -> tuple[float | None, str, str | None, str | None]:
    if judg_rec is not None:
        jval = (judg_rec.get("body") or {}).get("value")
        if not isinstance(jval, dict):
            raise ValueError("Malformed eval judgment value")
        if jval.get("kind") == "measured":
            measured = _finite_number(jval.get("value"))
            if measured is None:
                raise ValueError("Malformed measured eval judgment")
            if not raw_rewards or raw_rewards[-1] != measured:
                raw_rewards.append(measured)
            return measured, "measured", None, None
        return (
            None,
            "unavailable",
            _bounded_str(jval.get("reason"), 95) or "unavailable",
            _bounded_str(jval.get("blame"), 48) or "unknown",
        )
    if status in {"running", "waiting"}:
        prov_r = _finite_number(latest_step_body.get("reward"))
        if prov_r is not None:
            return prov_r, "provisional", None, None
        return None, "unavailable", "pending_first_step", "runner"
    return None, "unavailable", f"no_judgment:{status}", ("producer" if status == "lost" else "runner")


def _queued_eval_lane(
    lid: str, seed: int, policy_label: str | None, req_id: str,
    run_max_steps: int | None, run_cost_basis: str | None,
) -> dict:
    return {
        "id": lid, "seed": seed, "policy_label": policy_label,
        "request_id": req_id, "attempt_id": None, "attempt_count": 0, "prior_attempt": None,
        "status": "queued", "waiting_on": None, "finality": None,
        "step": 0, "max_steps": run_max_steps,
        "reward": None, "reward_state": "unavailable",
        "unavailable_reason": "not_started", "unavailable_blame": "runner",
        "reward_delta": None, "reward_history": [],
        "achievement_count": 0, "achievements": [], "latest_unlock": None, "unlock_history": [],
        "episode_steps": [],
        "level": None, "action": None, "stop_reason": None, "error_summary": None,
        "benchmark_eligible": None,
        "calls": None, "prompt_tokens": None, "completion_tokens": None, "cached_tokens": None,
        "estimated_usd": None, "cost_basis": run_cost_basis,
        "checkpoint_rel": None, "checkpoint_sha256": None, "frame_rel": None,
        "result_rel": None, "result_sha256": None, "last_event_ms": None, "model_returned": None,
    }


def _eval_projection(projection: dict) -> dict:
    """Deterministically fold canonical Glyph records + eval extensions into per-seed lanes."""
    records = projection["records"]
    extensions = sorted(projection["extensions"], key=lambda e: (e["seq"], e["event_id"]))
    run_body = records.get(projection["run_id"], {}).get("body", {})
    world_levels = _opt_checked(run_body, "world_levels", "run", _nonneg_int)

    steps_by_att, capture_warnings = _collect_capture_steps(projection)
    results_by_att: dict[str, tuple[int, str, dict]] = {}
    for event in extensions:
        kind, att_id, raw_body = event["kind"], event["subject"], event["body"]
        if kind == "eval:world_readback" and event["delivery"] == "authoritative":
            body = _validate_eval_body(kind, raw_body, ("world_levels",))
            wl = _nonneg_int(body.get("world_levels"))
            if wl is not None:
                world_levels = wl
        elif kind == "eval:episode_step":
            body = _validate_eval_body(kind, raw_body, _STEP_INT_FIELDS)
            step = _nonneg_int(body.get("step"))
            if step is None:
                raise ValueError("Malformed eval:episode_step.step")
            _parse_step_position(body, kind)
            _parse_step_available(body, kind)
            per_att = steps_by_att.setdefault(att_id, {})
            if step not in per_att and len(per_att) < _MAX_EPISODE_STEPS:
                per_att[step] = (event["seq"], event["event_id"], body)
        elif kind == "eval:episode_result" and event["delivery"] == "authoritative":
            body = _validate_eval_body(kind, raw_body, _RESULT_INT_FIELDS)
            elig = body.get("benchmark_eligible")
            if elig is not None and type(elig) is not bool:
                raise ValueError("Malformed eval:episode_result.benchmark_eligible")
            results_by_att[att_id] = (event["seq"], event["event_id"], body)

    states = {k: v for k, v in records.items() if v["kind"] == "state"}
    requests = {k: v for k, v in records.items() if v["kind"] == "request"}
    attempts_by_req: dict[str, list[tuple[int, str, dict]]] = {}
    judgments_by_att: dict[str, dict] = {}
    problems_by_att: dict[str, dict] = {}
    for rec_id, rec in records.items():
        body = rec.get("body") or {}
        if rec["kind"] == "attempt" and isinstance(body.get("request"), str):
            att_idx = _nonneg_int(body.get("attempt_index")) or 1
            attempts_by_req.setdefault(body["request"], []).append((att_idx, rec_id, rec))
        elif rec["kind"] == "judgment" and isinstance(body.get("attempt"), str):
            judgments_by_att[body["attempt"]] = rec
        elif rec["kind"] == "problem" and isinstance(body.get("attempt"), str):
            problems_by_att[body["attempt"]] = rec

    run_max_steps = _opt_checked(run_body, "max_steps", "run", _nonneg_int)
    run_cost_basis = _bounded_str(run_body.get("cost_basis"), 48)
    request_items: list[tuple[int, str, str, dict]] = []
    for req_id, req_rec in requests.items():
        req_body = req_rec.get("body") or {}
        st_body = (states.get(req_body.get("state", ""), {})).get("body") or {}
        seed = _opt_checked(req_body, "seed", "request", _nonneg_int)
        if seed is None:
            seed = _opt_checked(st_body, "seed", "state", _nonneg_int)
        if seed is None:
            seed = 0
        lid = (
            _bounded_str(req_body.get("lane_id"), 95)
            or _bounded_str(st_body.get("task"), 95)
            or f"seed-{seed:02d}"
        )
        request_items.append((seed, lid, req_id, req_rec))
    if len(request_items) > _MAX_EVAL_LANES:
        raise ValueError(f"Eval lane count exceeds limit ({_MAX_EVAL_LANES})")
    request_items.sort(key=lambda item: (item[0], item[1], item[2]))

    lanes: list[dict] = []
    cohort_ach: Counter[str] = Counter()
    stop_counts: Counter[str] = Counter()
    model_returned: str | None = None
    last_event_ms: int | None = None

    for seed, lid, req_id, req_rec in request_items:
        req_body = req_rec.get("body") or {}
        policy_label = _bounded_str(req_body.get("policy_label"), 80)
        attempts = sorted(attempts_by_req.get(req_id, ()), key=lambda item: (item[0], item[1]))
        if not attempts:
            lanes.append(_queued_eval_lane(lid, seed, policy_label, req_id, run_max_steps, run_cost_basis))
            continue

        retried = {
            (rec.get("body") or {}).get("retry_of")
            for _, _, rec in attempts
            if isinstance((rec.get("body") or {}).get("retry_of"), str)
        }
        tips = [item for item in attempts if item[1] not in retried]
        _, att_id, att_rec = tips[-1] if tips else attempts[-1]
        att_body = att_rec.get("body") or {}
        prior_attempt = _bounded_str(att_body.get("retry_of") or att_body.get("prior_attempt"), 64)
        if prior_attempt is None and len(attempts) >= 2:
            prior_attempt = attempts[-2][1]
        termination = att_rec.get("termination")
        status = (
            termination if termination in _TERMINAL_EVAL_STATES
            else "waiting" if att_rec.get("execution") == "waiting"
            else "running"
        )

        step_map = steps_by_att.get(att_id, {})
        seen_ach: set[str] = set()
        unlock_history: list[dict] = []
        episode_steps: list[dict] = []
        raw_rewards: list[float] = []
        latest_step: dict = {}
        lane_model_ret: str | None = None
        lane_last_ms: int | None = None
        lane_arm = policy_label or _bounded_str(run_body.get("policy_label"), 80) or _bounded_str(projection["run_id"], 80) or "default"

        for s_num in sorted(step_map)[:_MAX_EPISODE_STEPS]:
            sb = step_map[s_num][2]
            latest_step = sb
            rew = _finite_number(sb.get("reward"))
            if rew is not None:
                raw_rewards.append(rew)
            s_sha = _bounded_str(sb.get("checkpoint_sha256"), 64)
            raw_ach = sb.get("achievements")
            step_delta: list[str] = []
            for raw_a in raw_ach or ():
                a_name = _bounded_str(raw_a, 64)
                if a_name and a_name not in seen_ach:
                    seen_ach.add(a_name)
                    step_delta.append(a_name)
                    entry: dict = {"step": s_num, "name": a_name}
                    if s_sha:
                        entry["checkpoint_sha256"] = s_sha[:12]
                    unlock_history.append(entry)
            episode_steps.append(
                _build_episode_step_wire(
                    projection["run_id"],
                    lane_arm,
                    lid,
                    s_num,
                    sb,
                    step_delta,
                    has_achievements=(raw_ach is not None),
                    available=_parse_step_available(sb, "eval:episode_step"),
                )
            )
            if mr := _bounded_str(sb.get("model_returned"), 128):
                lane_model_ret = mr
            ts = _nonneg_int(sb.get("observed_at_ms"))
            if ts is not None and (lane_last_ms is None or ts > lane_last_ms):
                lane_last_ms = ts
        if not episode_steps and att_id in capture_warnings:
            episode_steps.append(
                _build_episode_step_wire(
                    projection["run_id"],
                    lane_arm,
                    lid,
                    0,
                    {"unavailable_reason": capture_warnings[att_id]},
                    [],
                    has_achievements=False,
                    available=False,
                )
            )

        res_body = results_by_att[att_id][2] if att_id in results_by_att else {}
        if res_body:
            if mr := _bounded_str(res_body.get("model_returned"), 128):
                lane_model_ret = mr
            ts = _nonneg_int(res_body.get("observed_at_ms"))
            if ts is not None and (lane_last_ms is None or ts > lane_last_ms):
                lane_last_ms = ts
            res_step = _coalesce_int(res_body, latest_step, "steps")
            if res_step is None:
                res_step = _nonneg_int(latest_step.get("step")) or 0
            for raw_a in res_body.get("achievements") or ():
                a_name = _bounded_str(raw_a, 64)
                if a_name and a_name not in seen_ach:
                    seen_ach.add(a_name)
                    unlock_history.append({"step": res_step, "name": a_name})

        if lane_model_ret and model_returned is None:
            model_returned = lane_model_ret
        if lane_last_ms is not None and (last_event_ms is None or lane_last_ms > last_event_ms):
            last_event_ms = lane_last_ms

        step = _nonneg_int(res_body.get("steps"))
        if step is None:
            step = _nonneg_int(latest_step.get("step")) or 0
        max_steps = _coalesce_int(res_body, latest_step, "max_steps") or run_max_steps
        achievements = sorted(seen_ach)[:32]
        latest_unlock = unlock_history[-1]["name"] if unlock_history else (achievements[-1] if achievements else None)
        reward, reward_state, unavail_reason, unavail_blame = _eval_lane_reward(
            judgments_by_att.get(att_id), status, latest_step, raw_rewards
        )

        prob_rec = problems_by_att.get(att_id)
        prob_code = _bounded_str((prob_rec.get("body") or {}).get("code"), 95) if prob_rec else None
        stop_reason = (
            _bounded_str(res_body.get("stop_reason"), 95)
            or prob_code
            or ("producer_disconnected" if status == "lost" else status if status in _TERMINAL_EVAL_STATES else None)
        )
        error_summary = _bounded_str(res_body.get("error_summary"), 160) or (
            _bounded_str((prob_rec.get("body") or {}).get("code"), 160) if prob_rec else None
        )
        bench_elig = res_body.get("benchmark_eligible")
        if type(bench_elig) is not bool:
            bench_elig = True if (status == "completed" and reward_state == "measured") else None
        est_usd = _finite_number(res_body.get("estimated_usd"))
        if est_usd is None:
            est_usd = _finite_number(latest_step.get("estimated_usd"))

        for a_name in achievements:
            cohort_ach[a_name] += 1
        if status in _TERMINAL_EVAL_STATES and stop_reason:
            stop_counts[stop_reason] += 1

        lanes.append({
            "id": lid, "seed": seed, "policy_label": policy_label,
            "request_id": req_id, "attempt_id": att_id, "attempt_count": len(attempts),
            "prior_attempt": prior_attempt, "status": status,
            "waiting_on": _bounded_str(att_rec.get("waiting_on"), 64),
            "finality": _bounded_str(att_rec.get("finality"), 32),
            "step": step, "max_steps": max_steps,
            "reward": reward, "reward_state": reward_state,
            "unavailable_reason": unavail_reason, "unavailable_blame": unavail_blame,
            "reward_delta": _finite_number(latest_step.get("reward_delta")),
            "reward_history": _compress_reward_history(raw_rewards),
            "achievement_count": len(seen_ach), "achievements": achievements,
            "latest_unlock": latest_unlock, "unlock_history": unlock_history[-_MAX_UNLOCK_HISTORY:],
            "episode_steps": episode_steps,
            "level": _nonneg_int(latest_step.get("level")),
            "action": _bounded_str(latest_step.get("action"), 48),
            "stop_reason": stop_reason, "error_summary": error_summary, "benchmark_eligible": bench_elig,
            "calls": _coalesce_int(res_body, latest_step, "calls"),
            "prompt_tokens": _coalesce_int(res_body, latest_step, "prompt_tokens"),
            "completion_tokens": _coalesce_int(res_body, latest_step, "completion_tokens"),
            "cached_tokens": _coalesce_int(res_body, latest_step, "cached_tokens"),
            "estimated_usd": est_usd,
            "cost_basis": _bounded_str(res_body.get("cost_basis") or latest_step.get("cost_basis"), 48) or run_cost_basis,
            "checkpoint_rel": _bounded_str(res_body.get("checkpoint_rel") or latest_step.get("checkpoint_rel"), 160),
            "checkpoint_sha256": _bounded_str(res_body.get("checkpoint_sha256") or latest_step.get("checkpoint_sha256"), 64),
            "frame_rel": _bounded_str(res_body.get("frame_rel") or latest_step.get("frame_rel"), 160),
            "result_rel": _bounded_str(res_body.get("result_rel"), 160),
            "result_sha256": _bounded_str(res_body.get("result_sha256"), 64),
            "last_event_ms": lane_last_ms, "model_returned": lane_model_ret,
        })

    planned = len(lanes)
    running = sum(1 for ln in lanes if ln["status"] == "running")
    waiting = sum(1 for ln in lanes if ln["status"] == "waiting")
    queued = sum(1 for ln in lanes if ln["status"] == "queued")
    ended = sum(1 for ln in lanes if ln["status"] in _TERMINAL_EVAL_STATES)
    lost = sum(1 for ln in lanes if ln["status"] == "lost")
    phase = (
        "running" if running > 0
        else "waiting" if waiting > 0
        else "queued" if ended == 0 and queued > 0
        else "incomplete" if queued > 0 or lost > 0 or any(ln["status"] == "in_doubt" for ln in lanes)
        else "settled"
    )
    judged_lanes = [ln for ln in lanes if ln["reward_state"] == "measured" and ln["reward"] is not None]
    judged_rewards = [float(ln["reward"]) for ln in judged_lanes]
    prov_rewards = [float(ln["reward"]) for ln in lanes if ln["reward_state"] == "provisional" and ln["reward"] is not None]
    settled_measured = [ln for ln in judged_lanes if ln["status"] == "completed"]
    leading = (
        max(settled_measured, key=lambda ln: (float(ln["reward"]), ln["achievement_count"], -ln["seed"]))["id"]
        if settled_measured else None
    )

    def _sum_opt(key: str) -> int | None:
        vals = [ln[key] for ln in lanes if ln[key] is not None]
        return sum(vals) if vals else None

    usd_vals = [ln["estimated_usd"] for ln in lanes if ln["estimated_usd"] is not None]
    return {
        "target": _bounded_str(run_body.get("target"), 64),
        "protocol": _bounded_str(run_body.get("protocol"), 64),
        "world": _bounded_str(run_body.get("world"), 64),
        "world_levels": world_levels,
        "policy_label": _bounded_str(run_body.get("policy_label"), 80),
        "model": _bounded_str(run_body.get("model"), 128),
        "model_returned": model_returned,
        "provider": _bounded_str(run_body.get("provider"), 48),
        "effort": _bounded_str(run_body.get("effort"), 32),
        "max_steps": run_max_steps,
        "max_calls": _opt_checked(run_body, "max_calls", "run", _nonneg_int),
        "max_seconds": _opt_checked(run_body, "max_seconds", "run", _nonneg_int),
        "max_usd": _opt_checked(run_body, "max_usd", "run", _finite_number),
        "aggregate_max_usd": _opt_checked(run_body, "aggregate_max_usd", "run", _finite_number),
        "parallelism": _opt_checked(run_body, "parallelism", "run", _nonneg_int),
        "engine_sha256": _bounded_str(run_body.get("engine_sha256"), 64),
        "native_source_sha256": _bounded_str(run_body.get("native_source_sha256"), 64),
        "phase": phase,
        "counts": {
            "planned": planned,
            "launched": sum(1 for ln in lanes if ln["attempt_count"] > 0),
            "running": running, "waiting": waiting, "queued": queued, "ended": ended,
            "eligible": sum(1 for ln in lanes if ln["status"] == "completed" and ln["benchmark_eligible"] is True),
            "judged": len(judged_lanes),
            "unmeasured": sum(1 for ln in lanes if ln["status"] in _TERMINAL_EVAL_STATES and ln["reward_state"] != "measured"),
            "failed": sum(1 for ln in lanes if ln["status"] in {"error", "lost", "in_doubt"}),
            "lost": lost,
        },
        "cohort_mean_reward": round(mean(judged_rewards), 6) if judged_rewards else None,
        "cohort_min_reward": round(min(judged_rewards), 6) if judged_rewards else None,
        "cohort_median_reward": round(median(judged_rewards), 6) if judged_rewards else None,
        "cohort_max_reward": round(max(judged_rewards), 6) if judged_rewards else None,
        "provisional_mean_reward": round(mean(prov_rewards), 6) if prov_rewards else None,
        "leading_settled_lane": leading,
        "total_calls": _sum_opt("calls"),
        "total_prompt_tokens": _sum_opt("prompt_tokens"),
        "total_completion_tokens": _sum_opt("completion_tokens"),
        "total_cached_tokens": _sum_opt("cached_tokens"),
        "total_estimated_usd": round(sum(usd_vals), 6) if usd_vals else None,
        "cost_basis": run_cost_basis,
        "achievement_definition": (
            _bounded_str(run_body.get("achievement_definition"), 128)
            or "unique engine achievements unlocked per episode"
        ),
        "achievement_totals": [
            {"name": name, "count": count}
            for name, count in sorted(cohort_ach.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
        ],
        "stop_reasons": [
            {"name": name, "count": count}
            for name, count in sorted(stop_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
        ],
        "last_event_ms": last_event_ms,
        "lanes": lanes,
    }


def project_board(
    path: Path, *, required_workload: str | None = None, include_resource_receipt: bool = False
) -> tuple[str, dict]:
    from synth_glyph.cli import project

    projection = project(path)
    board = projection["board"]
    run = projection["records"].get(projection["run_id"], {}).get("body", {})
    if required_workload is not None and run.get("workload") != required_workload:
        raise WorkloadMismatch(f"Glyph journal does not declare workload {required_workload!r}")
    profile = run.get("workload", run.get("imported", run.get("operation", "job")))
    if profile not in ("gelo", "ohco", "mapo", "gepa", "mipro", "gepa-ai", "ar-single", "ar-swarm", "eval"):
        if "containers_target" in run:
            profile = "containers"
        elif profile == "react":
            profile = "harbor"
        elif any(
            event["kind"] in {"eval:episode_step", "eval:episode_result"}
            for event in projection["extensions"]
        ):
            profile = "eval"
    profile = profile.lower() if isinstance(profile, str) else "job"
    hillclimb = _hillclimb_progress(projection) if profile in ("gepa", "gepa-ai") else None
    ar_single = (
        _authoritative_snapshot(projection, "hillclimb:ar-single", "AR-single")
        if profile == "ar-single"
        else None
    )
    ar_swarm = (
        _authoritative_snapshot(projection, "hillclimb:ar-swarm", "AR-swarm")
        if profile == "ar-swarm"
        else None
    )
    resource_receipt = None
    if include_resource_receipt:
        receipt_kind = {
            "gepa": "hillclimb:progress",
            "gepa-ai": "hillclimb:progress",
            "ar-single": "hillclimb:ar-single",
            "ar-swarm": "hillclimb:ar-swarm",
        }.get(profile)
        if receipt_kind is not None:
            event = _authoritative_snapshot_event(projection, receipt_kind, "Optimizer resource")
            run_record = projection["records"].get(projection["run_id"])
            if event is not None and run_record is not None and event["producer_id"] == run_record["owner"]:
                resource_receipt = {
                    "event_id": event["event_id"],
                    "producer_id": event["producer_id"],
                    "workload": profile,
                    "source": receipt_kind,
                }
    eval_board = _eval_projection(projection) if profile == "eval" else None
    if profile == "gepa" and (
        hillclimb is not None
        or run.get("target")
        in {
            "craftax",
            "craftax-classic",
            "craftax-full",
        }
    ):
        profile = "craftax-gepa"
    extra_metrics, map_rows, map_step, map_rollout, trial_maps = _extra_projection(projection)
    if profile == "craftax-gepa" and map_step is not None:
        extra_metrics.insert(0, {"name": "craftax map step", "value": map_step})
    metrics = [
        {"name": f"{group} {name}", "value": value}
        for group in ("unavailable", "means", "termination")
        for name, value in sorted(board[group].items())
    ]
    eval_trial_maps = (
        {ln["id"]: trial_maps[ln["id"]] for ln in eval_board["lanes"] if ln["id"] in trial_maps}
        if profile == "eval" and eval_board is not None
        else trial_maps
    )
    has_capture = any(e["kind"] == "craftax:episode_step" for e in projection["extensions"]) or any(
        rec.get("kind") == "problem" and (rec.get("body") or {}).get("stage") == "step_capture"
        for rec in projection["records"].values()
    )
    capture_steps = extract_episode_steps(projection) if profile != "eval" and has_capture else None
    return profile, {
        "run": projection["run_id"],
        **({"resource_receipt": resource_receipt} if resource_receipt is not None else {}),
        **{key: board[key] for key in COUNTS},
        "metrics": [*extra_metrics, *metrics][:64],
        "map": map_rows,
        **({"map_rollout": map_rollout} if profile in ("craftax-gepa", "eval") and map_rollout is not None else {}),
        **({"trial_maps": eval_trial_maps} if profile in ("craftax-gepa", "eval") and eval_trial_maps else {}),
        **({"hillclimb": hillclimb} if hillclimb is not None else {}),
        **({"ar_single": ar_single} if ar_single is not None else {}),
        **({"ar_swarm": ar_swarm} if ar_swarm is not None else {}),
        **({"eval": eval_board} if eval_board is not None else {}),
        **({"episode_steps": capture_steps} if capture_steps else {}),
        "trials": list(
            islice(
                (
                    {
                        "id": key,
                        "status": item["termination"] or item["execution"] or "unknown",
                    }
                    for key, item in projection["records"].items()
                    if item["kind"] == "attempt"
                ),
                64,
            )
        ),
        "status": "working" if board["running"] or board["queued"] else "idle",
    }


def _source_path(root: Path, name: str) -> Path:
    if not root.is_absolute():
        raise BackendError("glyph_invalid_context", "scope", "state_dir must be absolute")
    source = root / name

    def inspect(path: Path) -> os.stat_result:
        info = path.lstat()
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise BackendError("glyph_source_refused", "scope", "non-regular source entry")
        return info

    try:
        if not stat.S_ISDIR(inspect(root).st_mode):
            raise BackendError("glyph_invalid_context", "scope", "state_dir is not a directory")
        contents = [source]
        entries = 0
        size = 0
        while contents:
            path = contents.pop()
            entries += 1
            info = inspect(path)
            if stat.S_ISDIR(info.st_mode):
                with os.scandir(path) as children:
                    for child in children:
                        if entries + len(contents) >= MAX_SOURCE_ENTRIES:
                            raise BackendError("glyph_source_limit", "scope", "too many source entries")
                        contents.append(Path(child.path))
            else:
                size += info.st_size
                if size > MAX_SOURCE_BYTES:
                    raise BackendError("glyph_source_limit", "scope", "source exceeds byte limit")
    except FileNotFoundError:
        raise BackendError("glyph_source_missing", "scope", "source is absent from state_dir") from None
    except OSError as error:
        raise BackendError("glyph_source_unavailable", "scope", type(error).__name__) from None
    return source


def handle(request: object) -> dict:
    if (
        not isinstance(request, dict)
        or set(request) != {"version", "pack", "verb", "arguments", "context"}
        or type(request["version"]) is not int
        or request["version"] != 1
        or request["pack"] != "glyph"
    ):
        raise BackendError("glyph_invalid_request", "decode", "expected a version-one Glyph request")
    if request["verb"] != "status":
        raise BackendError("glyph_unknown_verb", "dispatch", "status is the only Glyph backend verb")
    arguments, context = request["arguments"], request["context"]
    if (
        not isinstance(arguments, dict)
        or set(arguments) != {"source"}
        or not isinstance(arguments["source"], str)
        or not _SOURCE.fullmatch(arguments["source"])
    ):
        raise BackendError("glyph_invalid_source", "decode", "source must be one relative name")
    if (
        not isinstance(context, dict)
        or set(context) != {"state_dir", "effect_id"}
        or not isinstance(context["state_dir"], str)
        or not context["state_dir"]
        or "\x00" in context["state_dir"]
        or not (context["effect_id"] is None or isinstance(context["effect_id"], str))
    ):
        raise BackendError("glyph_invalid_context", "decode", "expected state_dir and effect_id")
    source = arguments["source"]
    path = _source_path(Path(context["state_dir"]), source)
    try:
        _, board = project_board(path)
    except ImportError as error:
        raise BackendError("glyph_backend_unavailable", "fold", type(error).__name__) from None
    except TimeoutExpired:
        raise BackendError("glyph_fold_timed_out", "fold", "native fold exceeded its deadline") from None
    except (KeyError, ValueError, TypeError, OSError) as error:
        raise BackendError("glyph_fold_failed", "fold", type(error).__name__) from None
    if not board["run"]:
        raise BackendError("glyph_fold_failed", "fold", "source has no run identity")
    return {"source": source, "state": "connected", "data": board}


def main() -> None:
    # The imported SDK also supports a developer override. Isolated tools use
    # the locked wheel's own executable and its embedded digest.
    os.environ.pop("GLYPH_FOLD", None)
    try:
        data = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
        if len(data) > MAX_REQUEST_BYTES:
            raise BackendError("glyph_request_limit", "decode", "request exceeds byte limit")
        try:
            request = json.loads(data)
        except (ValueError, RecursionError):
            raise BackendError("glyph_invalid_request", "decode", "expected one JSON object") from None
        response = {"version": 1, "result": handle(request)}
        try:
            wire = json.dumps(response, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError):
            raise BackendError("glyph_invalid_projection", "encode", "projection is not JSON") from None
        if len(wire) + 1 > MAX_REPLY_BYTES:
            raise BackendError("glyph_reply_limit", "encode", "fold projection exceeds byte limit")
    except BackendError as error:
        wire = json.dumps({"version": 1, "error": error.detail})
    sys.stdout.write(wire + "\n")


if __name__ == "__main__":
    main()
