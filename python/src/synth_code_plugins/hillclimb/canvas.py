"""Normalize the Hillclimb-beta Canvas v1 projections consumed by terminal lenses.

The fields follow protocols/schemas/visual_bundle.v1.json, the Canvas bindings
in hillclimb-cli/src/hillclimb/visuals.py, and lenses/panels.py in hillclimb-beta.
"""

from __future__ import annotations

import math
from itertools import islice

from synth_code_plugins._sdk.contracts import JsonObject

_ROWS_MAX = 24
_INSPECT_MAX = 256
_TARGET_SPLITS = frozenset({"train_reflect", "val_pareto"})
_CLINICAL_AXES = frozenset({"emergency_referrals", "context_seeking"})


def canvas(status: dict, bundle: dict, *, dialect_version: int = 2) -> JsonObject:
    core = _object(bundle.get("core"))
    metrics = _object(core.get("summary_metrics"))
    target = _object(bundle.get("target"))
    target_id = _text(target.get("target_id") or status.get("target_id"), 64)
    run_id = _text(status.get("run_id"), 128)
    if run_id is None or (
        metrics.get("run_id") is not None and metrics["run_id"] != run_id
    ):
        raise ValueError("Hillclimb Canvas does not belong to the requested run")
    state = _text(
        _object(core.get("state_rail")).get("current") or status.get("status"), 64
    )
    if state is None:
        raise ValueError("Hillclimb run has no observable lifecycle state")
    score = _number(metrics.get("dev"))
    if score is None:
        score = _number(metrics.get("best_score"))
    cost = _usd(metrics, "spent")
    craftax = _craftax(target) if target_id == "craftax" else {}
    data = {
        "run": run_id,
        "status": state,
        "target": target_id or "unknown",
        "completed": _count(metrics.get("rollouts_completed")),
        "score": score,
        "cost_usd": cost,
        "trials": _candidates(_object(bundle.get("candidates")).get("rows")),
        "viewport": _viewport(craftax),
        "clinical_points": _clinical(_object(bundle.get("joint")))
        if target_id == "healthbench2"
        else [],
    }

    if dialect_version == 2:
        data.update(
            campaign={
                "heldout": _number(metrics.get("heldout"))
                if state == "completed"
                else None,
                "reserved_usd": _usd(metrics, "reserved"),
                "cap_usd": _usd(metrics, "cap"),
                "in_doubt_usd": _usd(metrics, "in_doubt"),
                "cache_hits": _count(metrics.get("cache_hits")),
                "active_rollouts": _count(metrics.get("active_rollouts")),
                "rollouts_per_second": _number(metrics.get("rollouts_per_second")),
            },
            cost_series=[
                _usd(_object(row), "spent")
                for row in _last_rows(core.get("cost_series"), 64)
            ],
            command_rows=_commands(_object(bundle.get("edits"))),
            inventory=[
                {"item": key[:64], "count": _count(value)}
                for key, value in islice(_object(craftax.get("inventory")).items(), 16)
            ],
        )
    return data


def _usd(metrics: dict, field: str) -> int | float | None:
    usd = _number(metrics.get(f"{field}_usd"))
    if usd is None:
        micros = _count(metrics.get(f"{field}_micros"))
        usd = micros / 1_000_000 if micros is not None else None
    return usd if usd is None or usd >= 0 else None


def _commands(edits: dict) -> list[JsonObject]:
    rows: dict[str, JsonObject] = {}
    for source, state in (("inbox", "queued"), ("commands", "applied")):
        for raw in _last_rows(edits.get(source), _INSPECT_MAX):
            row = _object(raw)
            identity = _text(row.get("op_id"), 80)
            if identity is None:
                continue
            command = row.get("command")
            if isinstance(command, dict):
                label = next(iter(_object(command.get("algo", command))), "")
            else:
                label = command
            rows[identity] = {
                "id": identity,
                "state": state,
                "label": _text(label, 96) or "",
            }
    return list(rows.values())[-16:]


def _candidates(rows: object) -> list[JsonObject]:
    candidates: dict[str, JsonObject] = {}
    for raw in _rows(rows):
        row = _object(raw)
        identity = _text(row.get("candidate_id"), 95)
        if identity is None:
            continue
        candidates[identity] = {
            "id": identity,
            "status": _text(row.get("status"), 64) or "observed",
            "score": _number(row.get("score")),
        }
        if len(candidates) == _ROWS_MAX:
            break
    return list(candidates.values())


def _craftax(target: dict) -> dict:
    rows = target.get("rows")
    if not isinstance(rows, list):
        return {}
    for raw in islice(reversed(rows), _INSPECT_MAX):
        row = _object(raw)
        if row.get("target_id") == "craftax" and row.get("split") in _TARGET_SPLITS:
            metrics = _object(row.get("metrics"))
            if metrics:
                return metrics
    return {}


def _viewport(metrics: dict) -> list[str]:
    local_map = metrics.get("local_map")
    if not isinstance(local_map, list):
        return []
    return [_text(line, 120) or "" for line in local_map[:9] if isinstance(line, str)]


def _clinical(joint: dict) -> list[JsonObject]:
    if joint.get("lens") != "gepa__healthbench2":
        return []
    axes: dict[str, dict[str, int | float | None]] = {}
    for raw in _rows(joint.get("summary")):
        row = _object(raw)
        policy, axis = _text(row.get("policy"), 64), row.get("metric")
        if policy is None or axis not in _CLINICAL_AXES or "task" in row:
            continue
        if len(axes) == _ROWS_MAX and policy not in axes:
            continue
        axes.setdefault(policy, {})[axis] = _number(row.get("value"))
    return [
        {
            "policy": policy,
            "referral": row.get("emergency_referrals"),
            "context": row.get("context_seeking"),
        }
        for policy, row in axes.items()
    ]


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _rows(value: object) -> list:
    return value[:_INSPECT_MAX] if isinstance(value, list) else []


def _last_rows(value: object, maximum: int) -> list:
    return value[-maximum:] if isinstance(value, list) else []


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def _number(value: object) -> int | float | None:
    if type(value) is int and abs(value) <= 2**53 - 1:
        return value
    return value if type(value) is float and math.isfinite(value) else None


def _text(value: object, limit: int) -> str | None:
    return (
        value.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
        if isinstance(value, str) and value
        else None
    )
