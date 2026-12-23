"""Read-only import of retained settled Craftax GEPA result and trial ledger."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path
from statistics import mean, stdev
from typing import Any

from .limits import LIMITS
from .notebook_paired import paired_delta

__all__ = ["CraftaxImportError", "compare_retained", "import_retained"]

_SCHEMA = "synth.craftax-retained-pairs.v1"
_MAX_ROWS = LIMITS.notebook_craftax_max_rows
_MAX_FILE_BYTES = LIMITS.notebook_craftax_max_file_bytes


class CraftaxImportError(ValueError):
    """The retained result does not establish the claimed paired rows."""


def import_retained(
    result_path: Path,
    campaign_path: Path,
    ledger_path: Path,
    *,
    expected_result_digest: str,
) -> dict:
    """Create a selected offline projection after cross-checking original saved files."""
    result_bytes = _read(result_path)
    campaign_bytes = _read(campaign_path)
    if _sha(result_bytes) != expected_result_digest:
        raise CraftaxImportError("result digest differs from recorded provenance")
    ledger_digest = _sha(_read(ledger_path))
    wal = ledger_path.with_name(ledger_path.name + "-wal")
    if wal.exists() and wal.stat().st_size:
        raise CraftaxImportError("ledger has an active WAL; freeze a settled snapshot")
    try:
        result = json.loads(result_bytes)
        campaign = json.loads(campaign_bytes)
        termination = result["termination"]
        if termination["lifecycle_phase"] != "completed" or termination["algorithm_id"] != "gepa":
            raise CraftaxImportError("settled GEPA result required")
        run_id = termination["run_id"]
        if run_id != campaign["run_id"]:
            raise CraftaxImportError("campaign run differs")
        selected = result["algo"]["selected_policy"]
        baseline = result["algo"]["seed_policy"]
        if selected == baseline or selected != termination["frozen_policy"]:
            raise CraftaxImportError("frozen policy mismatch")
        if (
            selected != result["sources"]["champion"]["policy"]
            or baseline != result["sources"]["seed"]["policy"]
        ):
            raise CraftaxImportError("source policy mismatch")
        held_out = result["held_out"]
        pairs = held_out["pairs"]
        worlds = campaign["search"]["final_test"]
        if (
            not isinstance(worlds, list)
            or not 0 < len(worlds) <= _MAX_ROWS
            or len(set(worlds)) != len(worlds)
        ):
            raise CraftaxImportError("invalid final world inventory")
        by_world = {pair["world"]: pair for pair in pairs}
        if len(by_world) != len(pairs) or set(by_world) != set(worlds):
            raise CraftaxImportError("result pairs differ from campaign tasks")
        with closing(
            sqlite3.connect(ledger_path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as connection:
            connection.execute("PRAGMA query_only=ON")
            rows = connection.execute(
                """SELECT t.task_id,t.seed,t.policy_id,t.trial_id,t.trace_cas_sha256,
                   t.origin_kind,t.status,a.primary_score,a.policy_id,a.split,
                   a.verification_outcome_json,a.runtime_rev_sha256
                   FROM trials t LEFT JOIN assessments a ON t.effect_id=a.effect_id
                   WHERE t.split='final_test' LIMIT ?""",
                (2 * _MAX_ROWS + 1,),
            ).fetchall()
        if len(rows) != 2 * len(worlds):
            raise CraftaxImportError("final ledger row count differs")
        verified = {}
        for (
            task,
            seed,
            policy,
            trial,
            trace,
            origin,
            status,
            score,
            assessed,
            split,
            outcome,
            runtime,
        ) in rows:
            key = (task, policy)
            if key in verified or task not in by_world or policy not in {baseline, selected}:
                raise CraftaxImportError("duplicate or unexpected trial")
            verification = json.loads(outcome)
            if (
                status != "settled"
                or origin != "fresh"
                or assessed != policy
                or split != "final_test"
                or verification["kind"] != "quantitative"
                or not _close(verification["metrics"]["score"], score)
            ):
                raise CraftaxImportError("trial assessment differs")
            if not isinstance(seed, str) or not seed or not trial.startswith(run_id + "/"):
                raise CraftaxImportError("invalid trial identity")
            _digest(trace)
            if runtime is not None:
                _digest(runtime)
            verified[key] = {
                "seed": seed,
                "score": score,
                "trial_id": trial,
                "trace_sha256": trace,
                "runtime_revision": runtime,
                "status": "ok",
            }
        projected = []
        for world in sorted(worlds):
            a, b = verified[world, baseline], verified[world, selected]
            pair = by_world[world]
            if a["seed"] != b["seed"] or a["runtime_revision"] != b["runtime_revision"]:
                raise CraftaxImportError("paired seed or runtime differs")
            if not _close(a["score"], pair["seed"]) or not _close(b["score"], pair["champion"]):
                raise CraftaxImportError("result score differs from trial ledger")
            if not _close(b["score"] - a["score"], pair["delta"]):
                raise CraftaxImportError("recorded delta differs")
            projected.append({"world": world, "seed": a["seed"], "baseline": a, "candidate": b})
        if _sha(_read(ledger_path)) != ledger_digest or (wal.exists() and wal.stat().st_size):
            raise CraftaxImportError("ledger changed during import")
        target = campaign["runtime"]["craftax"]["target"]
        image = target["image"]
        _digest(image.removeprefix("sha256:"))
        controller = termination["controller_identity"]
        projection = {
            "schema": _SCHEMA,
            "run_id": run_id,
            "cursor": termination["epoch"],
            "baseline_policy_revision": baseline,
            "policy_revision": selected,
            "evaluator_revision": image,
            "protocol": "final_test fresh, identical world and seed",
            "source_digests": {
                "result": expected_result_digest,
                "ledger": ledger_digest,
                "campaign": _sha(campaign_bytes),
            },
            "controller_revision": controller["source_revision"],
            "target_digest": _sha(_canonical(target)),
            "search_rollouts": result["algo"]["search_rollouts"],
            "rollouts_completed": termination["rollouts_completed"],
            "cap_micros": termination["cap_micros"],
            "charged_micros": termination["charged_micros"],
            "reported_ci": held_out["paired_ci_95"],
            "reported_mean_delta": held_out["mean_delta"],
            "reported_development_score": None,
            "rows": projected,
        }
        # The reported development score belongs to the selected policy, not the first candidate.
        selected_row = next(
            (row for row in result["candidates"]["rows"] if row["candidate_id"] == selected), None
        )
        if selected_row is not None:
            projection["reported_development_score"] = selected_row["score"]
        compare_retained(projection)
        return projection
    except (ValueError, KeyError, TypeError, sqlite3.Error, RecursionError) as exc:
        if isinstance(exc, CraftaxImportError):
            raise
        raise CraftaxImportError("invalid retained result or ledger") from exc


def compare_retained(raw: dict, source: str = "") -> dict:
    """Validate the self-contained projection and recompute paired statistics.

    `source` is the text `raw` was read from: each pair then says on which line it stands.
    """
    if raw["schema"] != _SCHEMA:
        raise CraftaxImportError("unsupported retained pair schema")
    for name in ("result", "ledger", "campaign"):
        _digest(raw["source_digests"][name])
    rows = raw["rows"]
    if not isinstance(rows, list) or not 0 < len(rows) <= _MAX_ROWS:
        raise CraftaxImportError("invalid retained pair count")
    pairs = []
    worlds = set()
    trials = set()
    place = 0
    for row in rows:
        world, seed = row["world"], row["seed"]
        if (
            not isinstance(world, str)
            or not world
            or world in worlds
            or not isinstance(seed, str)
            or not seed
        ):
            raise CraftaxImportError("ambiguous retained world or seed")
        worlds.add(world)
        baseline, candidate = row["baseline"], row["candidate"]
        for arm in (baseline, candidate):
            if arm["seed"] != seed or arm["status"] != "ok" or not _finite(arm["score"]):
                raise CraftaxImportError("invalid retained arm score or seed")
            if arm["trial_id"] in trials or not arm["trial_id"].startswith(raw["run_id"] + "/"):
                raise CraftaxImportError("ambiguous retained trial")
            trials.add(arm["trial_id"])
            _digest(arm["trace_sha256"])
        if baseline["runtime_revision"] != candidate["runtime_revision"]:
            raise CraftaxImportError("incompatible retained runtime")
        # Both values and the raw delta are kept. `delta` is for direction only.
        raw_delta = candidate["score"] - baseline["score"]
        found = source.find(json.dumps(candidate["trial_id"]), place)
        place = max(place, found)
        pairs.append(
            {
                "world": world,
                "line": None if found < 0 else source.count("\n", 0, found) + 1,
                "seed": f"{world} · {seed}",
                "baseline": baseline,
                "candidate": candidate,
                "delta": paired_delta(candidate["score"], baseline["score"]),
                "raw_delta": raw_delta,
            }
        )
    differences = [pair["raw_delta"] for pair in pairs]
    average = mean(differences)
    interval = raw["reported_ci"]
    if not _close(average, raw["reported_mean_delta"]) or interval["n"] != len(pairs):
        raise CraftaxImportError("retained aggregate differs from pairs")
    return {
        "run_id": raw["run_id"],
        "trial_id": raw["policy_revision"],
        "objective": "Craftax final-test primary score",
        "policy_revision": raw["policy_revision"],
        "baseline_policy_revision": raw["baseline_policy_revision"],
        "evaluator_revision": raw["evaluator_revision"],
        "protocol": raw["protocol"],
        "slice": "held-out",
        "budget": {
            "cap_micros": raw["cap_micros"],
            "rollouts_completed": raw["rollouts_completed"],
        },
        "elapsed_seconds": None,
        "cost": {"micros": raw["charged_micros"], "currency": "USD"},
        "comparison_status": "paired",
        "directions": {
            "gains": sum(row["delta"] > 0 for row in pairs),
            "losses": sum(row["delta"] < 0 for row in pairs),
            "ties": sum(row["delta"] == 0 for row in pairs),
            "rounded": sum(row["delta"] != row["raw_delta"] for row in pairs),
        },
        "mean_delta": average,
        "standard_error": stdev(differences) / math.sqrt(len(pairs)) if len(pairs) > 1 else None,
        "denominator": len(pairs),
        "complete_pairs": len(pairs),
        "rows": pairs,
        "reported_ci": interval,
        "reported_development_score": raw["reported_development_score"],
        "source_digests": raw["source_digests"],
        "controller_revision": raw["controller_revision"],
        "target_digest": raw["target_digest"],
        "cursor": raw["cursor"],
    }


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _read(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise CraftaxImportError("retained input must be a regular file")
    with path.open("rb") as stream:
        data = stream.read(_MAX_FILE_BYTES + 1)
    if len(data) > _MAX_FILE_BYTES:
        raise CraftaxImportError("retained input exceeds limit")
    return data


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _digest(value: str) -> None:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(char not in "0123456789abcdef" for char in value)
    ):
        raise CraftaxImportError("invalid digest")


def _finite(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _close(left: Any, right: Any) -> bool:
    return (
        _finite(left) and _finite(right) and math.isclose(left, right, rel_tol=1e-12, abs_tol=1e-12)
    )
