"""Multi-run experimental comparison engine, linked filtering, and evidence pinning."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import asdict
from enum import StrEnum
from pathlib import Path
from statistics import mean, median, stdev
from typing import Any
from uuid import uuid4

from . import notebook_review as review
from .limits import LIMITS
from .notebook_bridge_security import contains_host_home_path
from .notebook_evidence import EvidenceStore
from .notebook_experiment_widgets import declared_seed
from .notebook_policy_run import DispatchJournal
from .notebook_project import NotebookProject

__all__ = ("CompareError", "CompareErrorCode", "compare_runs", "handle")

_MAX_RUNS = LIMITS.notebook_experiment_compare_max_runs
_MAX_TRIALS = LIMITS.notebook_experiment_compare_max_trials
_ARTIFACT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,120}\.json")


class CompareErrorCode(StrEnum):
    INVALID = "invalid_comparison"
    FILTER = "invalid_comparison_filter"
    MISSING = "unknown_comparison_target"
    UNAPPROVED = "comparison_approval_required"
    CONFLICT = "comparison_conflict"
    PRIVACY = "comparison_privacy_leak"


class CompareError(ValueError):
    """Typed refusal for multi-run comparison, filtering, or evidence pinning."""

    def __init__(self, code: CompareErrorCode, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _finite(value: Any) -> bool:
    return type(value) in {int, float} and math.isfinite(value) and -1e12 <= value <= 1e12


def _same_value(left: Any, right: Any) -> bool:
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left is right
    return type(left) is type(right) and left == right


def _assert_no_machine_paths(serialized: str) -> None:
    if contains_host_home_path(serialized):
        raise CompareError(
            CompareErrorCode.PRIVACY, "comparison artifact contains local machine path"
        )


def _parse_filters(params: Mapping[str, Any]) -> dict[str, Any]:
    only_reg = params.get("only_regressions", False)
    only_imp = params.get("only_improvements", False)
    only_tie = params.get("only_ties", False)
    for name, flag in (("only_regressions", only_reg), ("only_improvements", only_imp), ("only_ties", only_tie)):
        if type(flag) is not bool:
            raise CompareError(CompareErrorCode.FILTER, f"{name} must be boolean")
    if sum((only_reg, only_imp, only_tie)) > 1:
        raise CompareError(CompareErrorCode.FILTER, "choose at most one direction filter")
    min_abs = params.get("min_abs_delta")
    if min_abs is not None:
        if not _finite(min_abs) or min_abs < 0:
            raise CompareError(CompareErrorCode.FILTER, "min_abs_delta must be non-negative number")
        min_abs = float(min_abs)
    selected = params.get("selected_trial_ids")
    if selected is not None and (
        not isinstance(selected, list)
        or not selected
        or len(selected) > _MAX_TRIALS
        or not all(isinstance(item, str) and item.strip() for item in selected)
        or len(set(selected)) != len(selected)
    ):
        raise CompareError(CompareErrorCode.FILTER, "invalid or duplicate selected_trial_ids")
    return {
        "only_regressions": only_reg,
        "only_improvements": only_imp,
        "only_ties": only_tie,
        "min_abs_delta": min_abs,
        "selected_trial_ids": list(selected) if selected is not None else None,
    }


def _parameter_diff(runs: Sequence[Mapping[str, Any]], seed_sets_mismatch: bool) -> dict[str, Any]:
    param_maps = [r.get("parameters") for r in runs]
    missing_runs = [r["action_id"] for r in runs if not isinstance(r.get("parameters"), Mapping)]
    all_keys = sorted({k for pm in param_maps if isinstance(pm, Mapping) for k in pm})
    changed: list[dict[str, Any]] = []
    common: dict[str, Any] = {}
    seeds_by_run: dict[str, Any] = {}
    seed_param_mismatch = False
    for r in runs:
        pm = r.get("parameters")
        if isinstance(pm, Mapping) and (seeds := declared_seed(pm).values):
            seeds_by_run[r["action_id"]] = next(iter(seeds.values())) if len(seeds) == 1 else dict(seeds)
    for key in all_keys:
        present = [r["action_id"] for r in runs if isinstance(r.get("parameters"), Mapping) and key in r["parameters"]]
        values = {r["action_id"]: r["parameters"][key] for r in runs if isinstance(r.get("parameters"), Mapping) and key in r["parameters"]}
        first = next(iter(values.values()))
        if len(present) != len(runs) or any(not _same_value(v, first) for v in values.values()):
            changed.append({"key": key, "values": values, "present_in": present})
            if any(declared_seed({key: value}).values for value in values.values()):
                seed_param_mismatch = True
        else:
            common[key] = first
    reasons = [*(["parameter:seed"] if seed_param_mismatch else []), *(["unmatched_trial_seeds"] if seed_sets_mismatch else [])]
    return {
        "changed_params": changed,
        "common_params": common,
        "missing_params_runs": missing_runs,
        "seeds_by_run": seeds_by_run,
        "seed_mismatch": bool(reasons),
        "seed_mismatch_reasons": reasons,
    }


def _direction(delta: float | None) -> str:
    if delta is None:
        return "incomplete"
    return "improvement" if delta > 0 else ("regression" if delta < 0 else "tie")


def _compute_outliers(trials: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    numeric = [t for t in trials if t["delta"] is not None]
    if not numeric:
        return []
    deltas = sorted(t["delta"] for t in numeric)
    n = len(deltas)
    q1, q3 = deltas[n // 4], deltas[(3 * n) // 4]
    iqr, med, avg = q3 - q1, median(deltas), mean(deltas)
    sd = stdev(deltas) if n > 1 else 0.0
    flagged: list[dict[str, Any]] = []
    for t in numeric:
        d = t["delta"]
        is_reg = d < 0
        iqr_out = iqr > 0 and (d < q1 - 1.5 * iqr or d > q3 + 1.5 * iqr)
        sd_out = iqr == 0 and sd > 0 and abs(d - avg) >= 1.5 * sd
        if is_reg or iqr_out or sd_out:
            flagged.append({
                "trial_id": t["trial_id"], "world": t["world"], "seed": t["seed"],
                "delta": d, "direction": t["direction"],
                "baseline_score": t["baseline_score"], "candidate_score": t["candidate_score"],
                "reason": "regression" if is_reg else ("iqr_outlier" if iqr_out else "stdev_outlier"),
                "distance_from_median": d - med,
            })
    flagged.sort(key=lambda item: (item["direction"] != "regression", -abs(item["delta"]), item["trial_id"]))
    return flagged


def _trial_brief(t: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if t is None:
        return None
    return {k: t[k] for k in ("trial_id", "world", "seed", "delta", "baseline_score", "candidate_score")}


def _summarize_trials(trials: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    deltas = [t["delta"] for t in trials if t["delta"] is not None]
    regs = [t for t in trials if t["direction"] == "regression"]
    imps = [t for t in trials if t["direction"] == "improvement"]
    worst = min(regs, key=lambda t: (t["delta"], t["trial_id"])) if regs else None
    best = max(imps, key=lambda t: (t["delta"], t["trial_id"])) if imps else None
    return {
        "total_trials": len(trials),
        "comparable_trials": len(deltas),
        "wins": len(imps),
        "ties": sum(1 for t in trials if t["direction"] == "tie"),
        "losses": len(regs),
        "null_or_failed": sum(1 for t in trials if t["direction"] == "incomplete"),
        "mean_delta": mean(deltas) if deltas else None,
        "median_delta": median(deltas) if deltas else None,
        "worst_regression": _trial_brief(worst),
        "best_improvement": _trial_brief(best),
        "outliers": _compute_outliers(trials),
    }


def _apply_filters(trials: Sequence[dict[str, Any]], filters: Mapping[str, Any]) -> list[dict[str, Any]]:
    by_id = {t["trial_id"]: t for t in trials}
    selected = filters["selected_trial_ids"]
    if selected is not None:
        if missing := [tid for tid in selected if tid not in by_id]:
            raise CompareError(CompareErrorCode.FILTER, f"unknown trial_id in selection: {missing[0]}")
        selected_set = set(selected)
    else:
        selected_set = None
    out: list[dict[str, Any]] = []
    min_abs = filters["min_abs_delta"]
    for t in trials:
        if selected_set is not None and t["trial_id"] not in selected_set:
            continue
        if filters["only_regressions"] and t["direction"] != "regression":
            continue
        if filters["only_improvements"] and t["direction"] != "improvement":
            continue
        if filters["only_ties"] and t["direction"] != "tie":
            continue
        if min_abs is not None and (t["delta"] is None or abs(t["delta"]) < min_abs):
            continue
        out.append(t)
    return out


def _finalize_comparison(
    *,
    project_id: str,
    mode: str,
    baseline_id: str,
    candidate_id: str,
    action_ids: list[str],
    runs: list[dict[str, Any]],
    trial_matrix: list[dict[str, Any]],
    seed_sets_mismatch: bool,
    comparison_digest: str,
    params: Mapping[str, Any],
    extra: Mapping[str, Any] = (),
) -> dict[str, Any]:
    filters = _parse_filters(params)
    param_diff = _parameter_diff(runs, seed_sets_mismatch)
    summary = _summarize_trials(trial_matrix)
    filtered = _apply_filters(trial_matrix, filters)
    selection_digest = _sha256(
        _json_bytes({
            "comparison_digest": comparison_digest,
            "candidate_action_id": candidate_id,
            "filters": filters,
            "trial_ids": [t["trial_id"] for t in filtered],
        })
    )
    ask_payload = {
        "baseline_action_id": baseline_id,
        "candidate_action_id": candidate_id,
        "run_ids": [r["action_id"] for r in runs],
        "comparison_digest": comparison_digest,
        "selection_digest": selection_digest,
        "seed_mismatch": param_diff["seed_mismatch"],
        "changed_params": param_diff["changed_params"],
        "summary": {k: summary[k] for k in ("wins", "ties", "losses", "null_or_failed", "mean_delta", "median_delta", "worst_regression")},
        "selected_trial_ids": [t["trial_id"] for t in filtered],
        "digests": {
            r["action_id"]: {k: r.get(k) for k in ("inputs_digest", "parameters_digest", "output_digest", "execution_digest")}
            for r in runs
        },
    }
    return {
        "project_id": project_id,
        "mode": mode,
        **dict(extra),
        "baseline_action_id": baseline_id,
        "candidate_action_id": candidate_id,
        "action_ids": action_ids,
        "comparison_digest": comparison_digest,
        "selection_digest": selection_digest,
        "runs": runs,
        "parameter_diff": param_diff,
        "trial_matrix": trial_matrix,
        "summary": summary,
        "filters_applied": filters,
        "filtered_trials": filtered,
        "filtered_count": len(filtered),
        "ask_payload": ask_payload,
    }


def _compare_journal_runs(project: NotebookProject, owner: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    from . import notebook_experiment as exp

    project_id = project.read().project_id
    raw_ids = params.get("action_ids")
    if not isinstance(raw_ids, list) or not 2 <= len(raw_ids) <= _MAX_RUNS:
        raise exp.ExperimentError(f"compare_runs requires 2 to {_MAX_RUNS} action IDs")
    action_ids = [exp._action(item) for item in raw_ids]
    if len(set(action_ids)) != len(action_ids):
        raise exp.ExperimentError("duplicate action ID in run comparison")

    journal = DispatchJournal(owner, project_root=project.root)
    runs: list[dict[str, Any]] = []
    row_maps: list[dict[str, dict[str, Any]]] = []
    with closing(exp._connect(owner)) as conn:
        for action_id in action_ids:
            outcome = journal.inspect(project_id, action_id)
            if outcome is None:
                raise exp.ExperimentError(f"unknown cell action: {action_id}")
            report = exp._report(project, conn, outcome)
            req, rows = report["request"], report["rows"]
            inputs, p_path = req["inputs"], req.get("parameters_path")
            p_digest = next((p["sha256"] for p in inputs if p["relative_path"] == p_path), None) if p_path else None
            ys = [row["y"] for row in rows]
            row_maps.append({row["id"]: row for row in rows})
            runs.append({
                "action_id": action_id, "status": report["status"], "stale": report["stale"],
                "code_path": req["code_path"], "parameters_path": p_path, "parameters": req.get("parameters"),
                "parameters_digest": p_digest,
                "inputs_digest": _sha256(_json_bytes([[p["relative_path"], p["sha256"]] for p in inputs])),
                "execution_digest": req["execution_digest"], "output_digest": report["output_digest"],
                "elapsed_seconds": report["elapsed_seconds"],
                "row_count": len(rows) if report["status"] == "succeeded" else None,
                "y_mean": mean(ys) if ys else None, "y_min": min(ys) if ys else None, "y_max": max(ys) if ys else None,
            })

    base, base_rows = runs[0], row_maps[0]
    for entry, rmap in zip(runs, row_maps, strict=True):
        for f in ("elapsed_seconds", "row_count", "y_mean", "y_min", "y_max"):
            entry[f"delta_{f}"] = None if entry[f] is None or base[f] is None else entry[f] - base[f]
        shared = [k for k in base_rows if k in rmap]
        entry["shared_rows"] = len(shared) if base["row_count"] is not None and entry["row_count"] is not None else None
        entry["matched_mean_y_delta"] = mean(rmap[k]["y"] - base_rows[k]["y"] for k in shared) if shared else None
        bp, ep = base["parameters"], entry["parameters"]
        entry["parameter_diffs"] = (
            [{"key": k, "baseline": bp.get(k), "value": ep.get(k)} for k in sorted(set(bp) | set(ep))
             if (k in bp) != (k in ep) or not _same_value(bp.get(k), ep.get(k))]
            if isinstance(bp, dict) and isinstance(ep, dict) else None
        )

    candidate_id = params.get("candidate_action_id") or action_ids[-1]
    if candidate_id not in action_ids or candidate_id == action_ids[0]:
        raise CompareError(CompareErrorCode.INVALID, f"invalid candidate_action_id: {candidate_id}")
    cand_idx = action_ids.index(candidate_id)

    ordered_tids: list[str] = list(dict.fromkeys(tid for rmap in row_maps for tid in rmap))
    base_keys = set(base_rows)
    seed_sets_mismatch = base["status"] == "succeeded" and any(
        runs[i]["status"] == "succeeded" and set(row_maps[i]) != base_keys for i in range(1, len(runs))
    )
    trial_matrix: list[dict[str, Any]] = []
    for tid in ordered_tids[:_MAX_TRIALS]:
        b_row, c_row = base_rows.get(tid), row_maps[cand_idx].get(tid)
        b_score = b_row["y"] if b_row is not None else None
        c_score = c_row["y"] if c_row is not None else None
        b_stat = "ok" if b_row is not None else (base["status"] if base["status"] != "succeeded" else "missing")
        c_stat = "ok" if c_row is not None else (runs[cand_idx]["status"] if runs[cand_idx]["status"] != "succeeded" else "missing")
        delta = (c_score - b_score) if (b_score is not None and c_score is not None) else None
        scores_by_run, deltas_by_run, statuses_by_run = {}, {}, {}
        for r, rmap in zip(runs, row_maps, strict=True):
            row = rmap.get(tid)
            sc = row["y"] if row is not None else None
            scores_by_run[r["action_id"]] = sc
            deltas_by_run[r["action_id"]] = (sc - b_score) if (sc is not None and b_score is not None) else None
            statuses_by_run[r["action_id"]] = "ok" if row is not None else (r["status"] if r["status"] != "succeeded" else "missing")
        trial_matrix.append({
            "trial_id": tid, "world": tid,
            "seed": b_row["x"] if b_row is not None else (c_row["x"] if c_row is not None else None),
            "baseline_score": b_score, "candidate_score": c_score,
            "baseline_status": b_stat, "candidate_status": c_stat,
            "delta": delta, "direction": _direction(delta),
            "scores_by_run": scores_by_run, "deltas_by_run": deltas_by_run, "statuses_by_run": statuses_by_run,
        })

    comparison_digest = _sha256(_json_bytes({"project_id": project_id, "baseline_action_id": action_ids[0], "runs": runs}))
    return _finalize_comparison(
        project_id=project_id, mode="journal_runs", baseline_id=action_ids[0], candidate_id=candidate_id,
        action_ids=action_ids, runs=runs, trial_matrix=trial_matrix, seed_sets_mismatch=seed_sets_mismatch,
        comparison_digest=comparison_digest, params=params,
    )


def _compare_artifact(project: NotebookProject, params: Mapping[str, Any]) -> dict[str, Any]:
    from . import notebook_experiment as exp

    store = EvidenceStore(project)
    source_path = params.get("source_path")
    if not isinstance(source_path, str) or not source_path:
        raise CompareError(CompareErrorCode.INVALID, "source_path is required")
    comp = exp._compare(store, source_path)
    base_id, cand_id = f"{comp['run_id']}:baseline", f"{comp['run_id']}:candidate"
    rows = comp.get("rows") or []
    seed_sets_mismatch = comp.get("comparison_status") != "paired" and any(
        r.get("baseline") is None or r.get("candidate") is None for r in rows
    )
    b_scores = [
        r["baseline"]["score"]
        for r in rows
        if r.get("baseline") and r["baseline"].get("status") == "ok" and r["baseline"].get("score") is not None
    ]
    c_scores = [
        r["candidate"]["score"]
        for r in rows
        if r.get("candidate") and r["candidate"].get("status") == "ok" and r["candidate"].get("score") is not None
    ]
    shared_meta = {
        "stale": False, "code_path": source_path, "parameters_path": source_path,
        "parameters_digest": comp["source_digest"], "inputs_digest": comp["source_digest"],
        "execution_digest": comp["source_digest"], "output_digest": comp["source_digest"],
        "elapsed_seconds": comp.get("elapsed_seconds"),
    }
    runs = [
        {
            **shared_meta, "action_id": base_id, "status": "succeeded" if b_scores else "incomplete",
            "parameters": {"policy": comp.get("baseline_policy_revision") or "baseline", "protocol": comp.get("protocol"), "slice": comp.get("slice")},
            "row_count": len(b_scores), "y_mean": mean(b_scores) if b_scores else None,
            "y_min": min(b_scores) if b_scores else None, "y_max": max(b_scores) if b_scores else None,
            "delta_y_mean": 0.0 if b_scores else None,
        },
        {
            **shared_meta, "action_id": cand_id, "status": "succeeded" if c_scores else "incomplete",
            "parameters": {"policy": comp.get("policy_revision") or comp.get("trial_id"), "protocol": comp.get("protocol"), "slice": comp.get("slice")},
            "row_count": len(c_scores), "y_mean": mean(c_scores) if c_scores else None,
            "y_min": min(c_scores) if c_scores else None, "y_max": max(c_scores) if c_scores else None,
            "delta_y_mean": (mean(c_scores) - mean(b_scores)) if (b_scores and c_scores) else None,
        },
    ]
    trial_matrix: list[dict[str, Any]] = []
    for row in rows[:_MAX_TRIALS]:
        world = row.get("world")
        tid = world if isinstance(world, str) and world else f"seed-{row['seed']}"
        b_arm, c_arm = row.get("baseline"), row.get("candidate")
        b_stat = b_arm.get("status", "missing") if isinstance(b_arm, Mapping) else "missing"
        c_stat = c_arm.get("status", "missing") if isinstance(c_arm, Mapping) else "missing"
        b_score = b_arm["score"] if isinstance(b_arm, Mapping) and b_stat == "ok" and b_arm.get("score") is not None else None
        c_score = c_arm["score"] if isinstance(c_arm, Mapping) and c_stat == "ok" and c_arm.get("score") is not None else None
        if isinstance(b_arm, Mapping) and isinstance(c_arm, Mapping) and b_arm.get("seed") != c_arm.get("seed"):
            seed_sets_mismatch = True
        delta = row.get("delta")
        if delta is None and b_stat == "ok" and c_stat == "ok" and b_score is not None and c_score is not None and not seed_sets_mismatch:
            delta = c_score - b_score
        trial_matrix.append({
            "trial_id": tid, "world": world, "seed": row.get("seed"),
            "baseline_score": b_score, "candidate_score": c_score,
            "baseline_status": b_stat, "candidate_status": c_stat,
            "delta": delta, "raw_delta": row.get("raw_delta", delta), "direction": _direction(delta),
            "scores_by_run": {base_id: b_score, cand_id: c_score},
            "deltas_by_run": {base_id: 0.0 if b_score is not None else None, cand_id: delta},
            "statuses_by_run": {base_id: b_stat, cand_id: c_stat},
        })
    comparison_digest = _sha256(
        _json_bytes({"project_id": store.project_id, "source_path": source_path, "source_digest": comp["source_digest"]})
    )
    return _finalize_comparison(
        project_id=store.project_id, mode="saved_artifact", baseline_id=base_id, candidate_id=cand_id,
        action_ids=[base_id, cand_id], runs=runs, trial_matrix=trial_matrix, seed_sets_mismatch=seed_sets_mismatch,
        comparison_digest=comparison_digest, params=params,
        extra={"source_path": source_path, "source_digest": comp["source_digest"]},
    )


def compare_runs(project: NotebookProject, owner: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    """Compare 2..N journal runs or a saved paired comparison artifact with filters & deltas."""
    if params.get("source_path") is not None and params.get("action_ids") is not None:
        raise CompareError(CompareErrorCode.INVALID, "specify either action_ids or source_path")
    if params.get("source_path") is not None:
        return _compare_artifact(project, params)
    return _compare_journal_runs(project, owner, params)


def _write_new_artifact(root: Path, filename: str, data: bytes) -> None:
    try:
        with review._directory(root, ()) as directory:
            tmp = f".compare-{uuid4().hex}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.link(tmp, filename, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                except FileExistsError as exc:
                    raise CompareError(
                        CompareErrorCode.CONFLICT, "comparison artifact already exists; choose a new filename"
                    ) from exc
            finally:
                os.unlink(tmp, dir_fd=directory)
                os.fsync(directory)
    except CompareError:
        raise
    except (review.ReviewError, OSError) as exc:
        raise CompareError(CompareErrorCode.INVALID, f"cannot write comparison artifact: {exc}") from exc


def _pin_comparison(project: NotebookProject, owner: Path, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
    from . import notebook_experiment as exp

    comparison = compare_runs(project, owner, params)
    decision = params.get("decision", "inconclusive")
    if decision not in {"keep", "reject", "inconclusive"}:
        raise CompareError(CompareErrorCode.INVALID, f"unknown comparison decision: {decision}")
    if decision == "keep" and (
        comparison["parameter_diff"]["seed_mismatch"]
        or comparison["summary"]["mean_delta"] is None
        or comparison["summary"]["mean_delta"] <= 0
    ):
        raise CompareError(CompareErrorCode.INVALID, "cannot keep without matched positive improvement")
    author, rationale = exp._text(params.get("author")), exp._text(params.get("rationale"))
    block_id = params.get("block_id")
    if not isinstance(block_id, str) or not block_id.strip():
        raise CompareError(CompareErrorCode.INVALID, "block_id is required")
    artifact_path = params.get("artifact_path") or f"comparison-{comparison['selection_digest'][:12]}.json"
    if not isinstance(artifact_path, str) or not _ARTIFACT_NAME.fullmatch(artifact_path):
        raise CompareError(CompareErrorCode.INVALID, "artifact_path must be a project-root .json filename")

    snapshot = project.read()
    run_keys = (
        "action_id", "status", "stale", "code_path", "parameters_path", "parameters_digest",
        "inputs_digest", "execution_digest", "output_digest", "elapsed_seconds", "row_count", "y_mean", "delta_y_mean",
    )
    receipt = {
        "schema": "synth.multi-run-comparison.v1",
        "project_id": snapshot.project_id, "project_revision": snapshot.revision,
        "mode": comparison["mode"],
        "baseline_action_id": comparison["baseline_action_id"],
        "candidate_action_id": comparison["candidate_action_id"],
        "action_ids": comparison["action_ids"],
        "comparison_digest": comparison["comparison_digest"],
        "selection_digest": comparison["selection_digest"],
        "parameter_diff": comparison["parameter_diff"],
        "summary": comparison["summary"],
        "filters_applied": comparison["filters_applied"],
        "filtered_trials": comparison["filtered_trials"],
        "runs": [{k: r.get(k) for k in run_keys} for r in comparison["runs"]],
        "decision": decision, "rationale": rationale, "author": author,
    }
    receipt_text = json.dumps(receipt, indent=2, sort_keys=True, allow_nan=False) + "\n"
    _assert_no_machine_paths(receipt_text)
    receipt_bytes = receipt_text.encode("utf-8")
    receipt_sha256 = _sha256(receipt_bytes)
    basis = {
        "project_id": snapshot.project_id, "project_revision": snapshot.revision,
        "block_id": block_id, "artifact_path": artifact_path, "artifact_sha256": receipt_sha256,
        "decision": decision, "rationale": rationale, "author": author,
    }
    approval_digest = _sha256(_json_bytes(basis))
    if action == "compare_pin_preview":
        return {
            "approval_digest": approval_digest, "artifact_path": artifact_path,
            "artifact_sha256": receipt_sha256, "decision": basis, "comparison": comparison,
        }
    if params.get("approval_digest") != approval_digest:
        raise CompareError(CompareErrorCode.UNAPPROVED, "review current comparison approval digest")
    if block_id not in project.rebuild_index():
        raise CompareError(CompareErrorCode.MISSING, f"unknown claim block: {block_id}")
    _write_new_artifact(project.root, artifact_path, receipt_bytes)
    pin = EvidenceStore(project).promote(
        block_id, source_path=artifact_path, locator=f"compare:{comparison['selection_digest'][:16]}",
        author=author, method="multi-run comparison", outcome=rationale, kind="experiment",
        relation="supporting" if decision == "keep" else "contrary",
        run_id=comparison["candidate_action_id"], trial_id=comparison["selection_digest"][:16],
        empirical_grade="untested" if comparison["parameter_diff"]["seed_mismatch"] else "paired",
        decision=decision, expected_source_digest=receipt_sha256, expected_project_revision=snapshot.revision,
    )
    return {
        "evidence": asdict(pin), "artifact_path": artifact_path,
        "artifact_sha256": receipt_sha256, "comparison": comparison,
    }


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    """Handle multi-run comparison, filtering, and two-phase evidence pinning."""
    if action == "compare_runs":
        return compare_runs(project, owner, params)
    if action in {"compare_pin_preview", "compare_pin"}:
        return _pin_comparison(project, owner, action, params)
    raise CompareError(CompareErrorCode.INVALID, f"unknown compare action: {action}")
