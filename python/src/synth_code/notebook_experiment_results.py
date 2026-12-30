"""Several results beside one baseline: which can be compared, the change of each, and where they disagree."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any, Final

from .limits import LIMITS
from .notebook_experiment_widgets import declared_seed
from .notebook_paired import paired_change, paired_delta

__all__ = (
    "FINISHED", "HeldOut", "Refusal", "Refused", "Result", "ResultError", "held_out", "refusal", "run_result",
    "saved_result", "saved_trial", "side_by_side",
)

FINISHED: Final = "succeeded"
_UNMATCHED: Final = "unmatched_sides"
_SCORED: Final = "ok"
_NAME_CHARS_MAX = LIMITS.notebook_experiment_result_name_chars_max
_SPLIT_PARAMETERS: Final = ("slice", "split")
_HELD_OUT_NAMES: Final = frozenset({"held-out", "heldout", "holdout", "hold-out"})


class ResultError(ValueError):
    """A result says something about itself that cannot be read."""


class HeldOut(StrEnum):
    YES = "held_out"
    NO = "not_held_out"
    NOT_DECLARED = "not_declared"


class Refusal(StrEnum):
    """Why a result has no change against the baseline."""

    BASELINE_NOT_FINISHED = "baseline_not_finished"
    NOT_FINISHED = "not_finished"
    UNMATCHED_SIDES = "unmatched_sides"
    NO_SCORES = "no_scores"
    OTHER_METRIC = "other_metric"
    OTHER_SPLIT = "other_split"
    OTHER_DATA = "other_data"
    OTHER_WORLDS = "other_worlds"
    OTHER_SEED = "other_seed"
    OTHER_BASELINE = "other_baseline"
    MISSING_SCORES = "missing_scores"


@dataclass(frozen=True, slots=True)
class Refused:
    code: Refusal
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {"code": str(self.code), "detail": self.detail}


@dataclass(frozen=True, slots=True)
class Result:
    """The scores of one result, one for each world, and what they are scores of."""

    result_id: str
    status: str
    statuses: Mapping[str, str]
    scores: Mapping[str, float]
    metric: str
    # What must be equal for two scores to measure the same thing.
    metric_identity: tuple[str, ...]
    split: str | None
    data: Mapping[str, str]
    seeds: Mapping[str, Any]
    # A saved comparison brings the baseline it was measured against.
    reference: Mapping[str, float] | None = field(default=None)
    reference_policy: str | None = None


def held_out(split: str | None) -> HeldOut:
    if split is None:
        return HeldOut.NOT_DECLARED
    return HeldOut.YES if split.strip().lower().replace("_", "-") in _HELD_OUT_NAMES else HeldOut.NO


def _name(value: object, what: str, result_id: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > _NAME_CHARS_MAX:
        raise ResultError(f"{result_id}: {what} must be a name of 1 to {_NAME_CHARS_MAX} characters")
    return value.strip()


def run_result(report: Mapping[str, Any]) -> Result:
    """Read a cell run. Its printed result may name `metric` and `slice`; else its code is its metric."""
    result_id, request, rows = report["action_id"], report["request"], report["rows"]
    # Rows were read from this same output, so it is an object when there are any.
    printed = json.loads(report["stdout"]) if rows else {}
    parameters = request.get("parameters") or {}
    metric = _name(printed.get("metric"), "metric", result_id)
    split = _name(printed.get("slice"), "slice", result_id)
    for key in _SPLIT_PARAMETERS:
        if split is None and isinstance(parameters.get(key), str):
            split = _name(parameters[key], key, result_id)
    pins = {pin["relative_path"]: pin["sha256"] for pin in request["inputs"]
            if pin["relative_path"] != request.get("parameters_path")}
    code = {path: digest for path, digest in pins.items() if PurePosixPath(path).suffix == ".py"}
    code_digest = hashlib.sha256(json.dumps(code, sort_keys=True).encode()).hexdigest()
    return Result(
        result_id=result_id, status=report["status"],
        statuses={row["id"]: _SCORED for row in rows}, scores={row["id"]: row["y"] for row in rows},
        metric=metric or "Not named", metric_identity=("named", metric) if metric else ("code", code_digest),
        split=split, data={path: digest for path, digest in pins.items() if path not in code},
        seeds=declared_seed(parameters).values,
    )


def saved_trial(row: Mapping[str, Any]) -> str:
    """The name of a pair in a saved comparison: its world, or its seed where no world is named."""
    world = row.get("world")
    return world if isinstance(world, str) and world else f"seed-{row['seed']}"


def _arm(rows: Sequence[Mapping[str, Any]], side: str) -> tuple[dict[str, str], dict[str, float]]:
    statuses, scores = {}, {}
    for row in rows:
        arm, world = row[side], saved_trial(row)
        if arm is None:
            continue
        statuses[world] = arm["status"]
        if arm["status"] == _SCORED:
            scores[world] = arm["score"]
    return statuses, scores


def saved_result(comparison: Mapping[str, Any], baseline_id: str, candidate_id: str) -> tuple[Result, Result]:
    """Read the baseline and the candidate of one saved comparison."""
    objective = comparison["objective"] or "Not named"
    identity = ("evaluator", str(comparison["objective"]), str(comparison["evaluator_revision"]), comparison["protocol"])

    target = comparison.get("target_digest")
    # The reader names no slice when the two sides of the file have another slice, protocol or set of seeds.
    status = _UNMATCHED if comparison["slice"] is None else FINISHED

    def side(name: str, result_id: str, reference: Mapping[str, float] | None) -> Result:
        statuses, scores = _arm(comparison["rows"], name)
        return Result(
            result_id=result_id, status=status,
            statuses=statuses, scores=scores, metric=objective, metric_identity=identity,
            split=comparison["slice"], data={} if target is None else {"target": str(target)},
            seeds={saved_trial(row): row["seed"] for row in comparison["rows"]}, reference=reference,
            reference_policy=comparison.get("baseline_policy_revision"),
        )

    baseline = side("baseline", baseline_id, None)
    return baseline, side("candidate", candidate_id, baseline.scores)


def refusal(baseline: Result, result: Result) -> Refused | None:
    """The first reason why `result` cannot be compared with `baseline`, or None."""
    if _UNMATCHED in {baseline.status, result.status}:
        whose = "Baseline" if baseline.status == _UNMATCHED else "Saved"
        return Refused(Refusal.UNMATCHED_SIDES, f"{whose} comparison has unmatched sides")
    if baseline.status != FINISHED:
        return Refused(Refusal.BASELINE_NOT_FINISHED, f"Baseline {baseline.status.replace('_', ' ')}")
    if result.status != FINISHED:
        return Refused(Refusal.NOT_FINISHED, f"Run {result.status.replace('_', ' ')}")
    if not baseline.statuses or not result.statuses:
        return Refused(Refusal.NO_SCORES, "Baseline has no scores" if not baseline.statuses else "No scores")
    if result.metric_identity != baseline.metric_identity:
        return Refused(Refusal.OTHER_METRIC, _other_metric(baseline, result))
    if result.split != baseline.split:
        return Refused(Refusal.OTHER_SPLIT, f"Other split: {result.split or 'not declared'}, "
                                            f"baseline {baseline.split or 'not declared'}")
    changed = sorted(path for path in {*result.data, *baseline.data} if result.data.get(path) != baseline.data.get(path))
    if changed:
        return Refused(Refusal.OTHER_DATA, "Other data: " + ", ".join(changed))
    extra, absent = set(result.statuses) - set(baseline.statuses), set(baseline.statuses) - set(result.statuses)
    if extra or absent:
        return Refused(Refusal.OTHER_WORLDS, f"Other worlds: {len(extra)} not in the baseline, {len(absent)} missing")
    if result.seeds != baseline.seeds:
        return Refused(Refusal.OTHER_SEED, "Other seed")
    if result.reference_policy != baseline.reference_policy:
        return Refused(Refusal.OTHER_BASELINE, "Baseline policy revisions do not match")
    if result.reference is not None and result.reference != baseline.scores:
        return Refused(Refusal.OTHER_BASELINE, "Measured against another baseline")
    unscored = sum(world not in result.scores or world not in baseline.scores for world in baseline.statuses)
    if unscored:
        return Refused(Refusal.MISSING_SCORES, f"{unscored} of {len(baseline.statuses)} pairs without a score")
    return None


def _other_metric(baseline: Result, result: Result) -> str:
    if result.metric != baseline.metric:
        return f"Other metric: {result.metric}, baseline {baseline.metric}"
    return "Other code, no metric named" if result.metric_identity[0] == "code" else "Other evaluator or protocol"


def _deltas(baseline: Result, result: Result) -> dict[str, float]:
    return {world: paired_delta(result.scores[world], score) for world, score in baseline.scores.items()}


def _sign(value: float) -> int:
    return (value > 0) - (value < 0)


def side_by_side(baseline: Result, results: Sequence[Result]) -> dict[str, Any]:
    """The change of each result against the baseline, and the worlds where the results go different ways.

    A result that cannot be compared has its reason and no number.
    """
    shown, deltas = [], {}
    for result in results:
        refused = refusal(baseline, result)
        entry: dict[str, Any] = {
            "action_id": result.result_id, "refusal": None if refused is None else refused.to_dict(),
            "metric": result.metric, "split": result.split, "held_out": str(held_out(result.split)),
            "pairs": None, "mean_delta": None, "standard_error": None, "interval": None,
            "gains": None, "losses": None, "ties": None,
        }
        if refused is None:
            changes = deltas[result.result_id] = _deltas(baseline, result)
            found = paired_change(list(changes.values()))
            assert found is not None, "a comparable result has pairs"
            signs = [_sign(change) for change in changes.values()]
            entry |= {
                "pairs": found.pairs, "mean_delta": found.mean, "standard_error": found.standard_error,
                "interval": found.interval(),
                "gains": signs.count(1), "losses": signs.count(-1), "ties": signs.count(0),
            }
        shown.append(entry)
    disagreements = []
    for world, score in baseline.scores.items() if len(deltas) > 1 else ():
        row = {result_id: changes[world] for result_id, changes in deltas.items()}
        if len({_sign(change) for change in row.values()}) > 1:
            disagreements.append({"trial_id": world, "baseline_score": score, "deltas": row,
                                  "spread": max(row.values()) - min(row.values())})
    disagreements.sort(key=lambda row: (-row["spread"], row["trial_id"]))
    return {"results": shown, "comparable_results": len(deltas), "disagreements": disagreements}
