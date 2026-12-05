"""Policy freeze and paired scoring. Trusted verifier outputs enter only after freeze."""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from pathlib import Path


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
                raise ValueError("Frozen input conflicts with existing bytes") from None
    finally:
        os.unlink(tmp.name)


def freeze(directory, game, incumbent, policies, wheel, profile, budget, traces):
    if (
        game not in ("nethack", "craftax_classic", "craftax_full")
        or set(policies) != set(traces)
        or len(policies) != 2
    ):
        raise ValueError("Two named and traced policy arms are required")
    allowed = {"tui", "harbor"} if game == "nethack" else {"core", "pair"}
    if set(policies) != allowed:
        raise ValueError("Wrong arms for the comparison")
    if not isinstance(budget, dict) or any(
        type(budget.get(k)) is not int or budget[k] <= 0
        for k in ("rounds", "turns", "wall_seconds", "inputs_per_seed")
    ):
        raise ValueError("Positive common budgets are required")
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
    raw = (folder / "freeze.json").read_bytes()
    manifest = json.loads(raw)
    if raw != canonical(manifest):
        raise ValueError("Noncanonical freeze")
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
            raise ValueError("Frozen input digest mismatch")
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
        raise ValueError("Verdict differs from frozen inputs or sealed cohort")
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
            raise ValueError("Invalid or duplicate verifier case")
        if state == "scored":
            if type(score) not in (int, float) or not math.isfinite(score):
                raise ValueError("Invalid measured score")
        elif score is not None:
            raise ValueError("A failed case cannot carry a score")
        rows[case] = (state, score)
    if not rows:
        raise ValueError("Empty held-out result")
    return rows, digest(raw)


def compare(directory, cohort, evaluator, paths):
    freeze_hash, m = load_manifest(directory)
    if any(
        len(h) != 64 or any(c not in "0123456789abcdef" for c in h)
        for h in (cohort, evaluator)
    ):
        raise ValueError("Expected evaluator and cohort SHA-256")
    policies = {"baseline": m["baseline"], **m["policies"]}
    if set(paths) != set(policies):
        raise ValueError("Each frozen arm requires a verifier result")
    rows = {}
    receipts = {}
    for arm, p in policies.items():
        rows[arm], receipts[arm] = read_verdict(
            paths[arm], freeze_hash, p, cohort, evaluator
        )
    baseline = rows["baseline"]
    if any(set(r) != set(baseline) for r in rows.values()):
        raise ValueError("Held-out cohorts differ")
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


def dispatch(directory, arm, cohort_path, evaluator_digest, case_ids, destination):
    """Create a trusted runner's immutable job input after policies have frozen."""
    key, m = load_manifest(directory)
    policies = {"baseline": m["baseline"], **m["policies"]}
    if (
        arm not in policies
        or len(evaluator_digest) != 64
        or any(c not in "0123456789abcdef" for c in evaluator_digest)
    ):
        raise ValueError("Unknown verifier or arm")
    cohort = digest(Path(cohort_path).read_bytes())
    seeds = json.loads(Path(case_ids).read_bytes())
    if (
        not isinstance(seeds, list)
        or not 1 <= len(seeds) <= 50000
        or any(type(n) is not int or n < 0 for n in seeds)
        or len(set(seeds)) != len(seeds)
    ):
        raise ValueError("Expected a distinct integer case roster")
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
