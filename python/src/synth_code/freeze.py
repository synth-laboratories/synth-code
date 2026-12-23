"""Policy freeze and paired scoring. Trusted verifier outputs enter only after freeze."""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from enum import Enum
from pathlib import Path

from .limits import LIMITS


class FreezeRefusalCode(str, Enum):
    """Why a freeze, dispatch or paired comparison was refused (closed set)."""

    INPUT_CONFLICT = "frozen_input_conflict"
    ARMS_REQUIRED = "freeze_arms_required"
    ARMS_WRONG = "freeze_arms_wrong"
    BUDGET_INVALID = "freeze_budget_invalid"
    MANIFEST_MISSING = "freeze_manifest_missing"
    MANIFEST_NONCANONICAL = "freeze_manifest_noncanonical"
    INPUT_DIGEST_MISMATCH = "frozen_input_digest_mismatch"
    UNKNOWN_ARM_OR_VERIFIER = "verifier_arm_unknown"
    CASE_ROSTER_INVALID = "freeze_case_roster_invalid"
    DIGEST_INVALID = "compare_digest_invalid"
    RESULT_MISSING = "compare_result_missing"
    VERDICT_MISMATCH = "verdict_binding_mismatch"
    VERDICT_CASE_INVALID = "verdict_case_invalid"
    VERDICT_SCORE_INVALID = "verdict_score_invalid"
    VERDICT_EMPTY = "verdict_empty"
    COHORTS_DIFFER = "compare_cohorts_differ"


class FreezeRefused(ValueError):
    """Typed fail-closed refusal: the caller's input is wrong or untrusted, never an internal error."""

    def __init__(self, code: FreezeRefusalCode, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail

    def payload(self) -> dict[str, str]:
        return {"code": self.code.value, "service": "synth-code-cli", "stage": "freeze", "detail": self.detail}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def fixed_file(path, data):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        try:
            os.link(tmp.name, path)
        except FileExistsError:
            if path.read_bytes() != data:
                raise FreezeRefused(FreezeRefusalCode.INPUT_CONFLICT, "Frozen input conflicts with existing bytes") from None
    finally:
        os.unlink(tmp.name)


def freeze(directory, game, incumbent, policies, wheel, profile, budget, traces):
    if (
        game not in ("nethack", "craftax_classic", "craftax_full")
        or set(policies) != set(traces)
        or len(policies) != 2
    ):
        raise FreezeRefused(FreezeRefusalCode.ARMS_REQUIRED, "Two named and traced policy arms are required")
    allowed = {"tui", "harbor"} if game == "nethack" else {"core", "pair"}
    if set(policies) != allowed:
        raise FreezeRefused(FreezeRefusalCode.ARMS_WRONG, "Wrong arms for the comparison")
    if not isinstance(budget, dict) or any(
        type(budget.get(k)) is not int or budget[k] <= 0
        for k in ("rounds", "turns", "wall_seconds", "inputs_per_seed")
    ):
        raise FreezeRefused(FreezeRefusalCode.BUDGET_INVALID, "Positive common budgets are required")
    folder = Path(directory)

    def retain(path):
        raw = Path(path).read_bytes()
        key = digest(raw)
        fixed_file(folder / "blobs" / key, raw)
        return key

    metadata = {
        "version": 1,
        "game": game,
        "baseline": retain(incumbent),
        "policies": {k: retain(v) for k, v in policies.items()},
        "traces": {k: retain(v) for k, v in traces.items()},
        "wheel": retain(wheel),
        "profile": retain(profile),
        "budget": budget,
    }
    raw = canonical(metadata)
    fixed_file(folder / "freeze.json", raw)
    return {"freeze_sha256": digest(raw), **metadata}


def load_manifest(directory):
    folder = Path(directory)
    try:
        raw = (folder / "freeze.json").read_bytes()
    except FileNotFoundError:
        raise FreezeRefused(FreezeRefusalCode.MANIFEST_MISSING, f"No freeze manifest at {folder}") from None
    manifest = json.loads(raw)
    if raw != canonical(manifest):
        raise FreezeRefused(FreezeRefusalCode.MANIFEST_NONCANONICAL, "Noncanonical freeze")
    for key in [
        manifest["baseline"],
        manifest["wheel"],
        manifest["profile"],
        *manifest["policies"].values(),
        *manifest["traces"].values(),
    ]:
        if (
            len(key) != 64
            or not all(c in "0123456789abcdef" for c in key)
            or digest((folder / "blobs" / key).read_bytes()) != key
        ):
            raise FreezeRefused(FreezeRefusalCode.INPUT_DIGEST_MISMATCH, "Frozen input digest mismatch")
    return digest(raw), manifest


def read_verdict(path, freeze_hash, policy, cohort, evaluator):
    # The verifier owns this envelope. Each opaque case ID must occur exactly once.
    raw = Path(path).read_bytes()
    data = json.loads(raw)
    expected = {
        "freeze_sha256": freeze_hash,
        "policy_sha256": policy,
        "cohort_sha256": cohort,
        "evaluator_sha256": evaluator,
        "split": "held_out",
    }
    if any(data.get(k) != v for k, v in expected.items()):
        raise FreezeRefused(
            FreezeRefusalCode.VERDICT_MISMATCH, "Verdict differs from frozen inputs or sealed cohort"
        )
    rows = {}
    for entry in data["cases"]:
        case = entry["id"]
        state = entry["outcome"]
        score = entry.get("value")
        if (
            not isinstance(case, str)
            or not case
            or case in rows
            or state
            not in ("scored", "compile_failed", "refused", "not_scored", "driver_error")
        ):
            raise FreezeRefused(FreezeRefusalCode.VERDICT_CASE_INVALID, "Invalid or duplicate verifier case")
        if state == "scored":
            if type(score) not in (int, float) or not math.isfinite(score):
                raise FreezeRefused(FreezeRefusalCode.VERDICT_SCORE_INVALID, "Invalid measured score")
        elif score is not None:
            raise FreezeRefused(FreezeRefusalCode.VERDICT_SCORE_INVALID, "A failed case cannot carry a score")
        rows[case] = (state, score)
    if not rows:
        raise FreezeRefused(FreezeRefusalCode.VERDICT_EMPTY, "Empty held-out result")
    return rows, digest(raw)


def compare(directory, cohort, evaluator, paths):
    freeze_hash, m = load_manifest(directory)
    if any(
        len(h) != 64 or any(c not in "0123456789abcdef" for c in h)
        for h in (cohort, evaluator)
    ):
        raise FreezeRefused(FreezeRefusalCode.DIGEST_INVALID, "Expected evaluator and cohort SHA-256")
    policies = {"baseline": m["baseline"], **m["policies"]}
    if set(paths) != set(policies):
        raise FreezeRefused(FreezeRefusalCode.RESULT_MISSING, "Each frozen arm requires a verifier result")
    rows = {}
    receipts = {}
    for arm, p in policies.items():
        rows[arm], receipts[arm] = read_verdict(
            paths[arm], freeze_hash, p, cohort, evaluator
        )
    baseline = rows["baseline"]
    if any(set(r) != set(baseline) for r in rows.values()):
        raise FreezeRefused(FreezeRefusalCode.COHORTS_DIFFER, "Held-out cohorts differ")
    comparisons = {}
    for arm in m["policies"]:
        pairs = [
            {
                "case": k,
                "baseline": baseline[k][1],
                "candidate": rows[arm][k][1],
                "outcome": rows[arm][k][0],
                "baseline_outcome": baseline[k][0],
            }
            for k in sorted(baseline)
        ]
        changes = [
            p["candidate"] - p["baseline"]
            for p in pairs
            if p["candidate"] is not None and p["baseline"] is not None
        ]
        comparisons[arm] = {
            "pairs": pairs,
            "measured": len(changes),
            "total": len(pairs),
            "wins": sum(x > 0 for x in changes),
            "ties": changes.count(0),
            "losses": sum(x < 0 for x in changes),
            "mean_change": sum(changes) / len(changes) if changes else None,
        }
    report = {
        "game": m["game"],
        "split": "held_out",
        "freeze": freeze_hash,
        "cohort": cohort,
        "evaluator": evaluator,
        "receipts": receipts,
        "comparisons": comparisons,
    }
    fixed_file(
        Path(directory) / "results" / (digest(canonical(receipts)) + ".json"),
        canonical(report),
    )
    return report


def case_roster_valid(seeds):
    """A freeze case roster: 1..cap distinct non-negative integers."""
    return (
        isinstance(seeds, list)
        and 1 <= len(seeds) <= LIMITS.freeze_case_ids_max
        and all(type(n) is int and n >= 0 for n in seeds)
        and len(set(seeds)) == len(seeds)
    )


def dispatch(directory, arm, cohort_path, evaluator_digest, case_ids, destination):
    """Create a trusted runner's immutable job input after policies have frozen."""
    key, m = load_manifest(directory)
    policies = {"baseline": m["baseline"], **m["policies"]}
    if (
        arm not in policies
        or len(evaluator_digest) != 64
        or any(c not in "0123456789abcdef" for c in evaluator_digest)
    ):
        raise FreezeRefused(FreezeRefusalCode.UNKNOWN_ARM_OR_VERIFIER, "Unknown verifier or arm")
    cohort = digest(Path(cohort_path).read_bytes())
    seeds = json.loads(Path(case_ids).read_bytes())
    if not case_roster_valid(seeds):
        raise FreezeRefused(FreezeRefusalCode.CASE_ROSTER_INVALID, "Expected a distinct integer case roster")
    job = {
        "freeze_sha256": key,
        "policy_sha256": policies[arm],
        "cohort_sha256": cohort,
        "evaluator_sha256": evaluator_digest,
        "split": "held_out",
        "cases": [digest(canonical([cohort, n])) for n in seeds],
    }
    output = Path(destination)
    fixed_file(
        output / "policy.rs", (Path(directory) / "blobs" / policies[arm]).read_bytes()
    )
    fixed_file(output / "dispatch.json", canonical(job))
    return {
        "job": str(output / "dispatch.json"),
        "sha256": digest(canonical(job)),
        "cases": len(seeds),
    }
