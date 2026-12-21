"""Validated exploratory Craftax comparisons for the local research client.

The caller supplies the pinned evaluator and policy identities, independently of
the two receipts. Public seeds are development evidence, never a holdout.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from statistics import fmean, stdev

from .glyph_registration import Registered, register_glyph_source
from .workspace_evaluation_glyph import Split, write_evaluation

PUBLIC = tuple(range(7_000_000, 7_000_012))
LIMIT = 1_200


def _checked(receipt, *, image, policy):
    if (not re.fullmatch(r"sha256:[0-9a-f]{64}", image) or receipt["image"] != image
            or not re.fullmatch("[0-9a-f]{64}", policy) or receipt["policy_sha256"] != policy):
        raise ValueError("public_pair_identity")
    rows = receipt["episodes"]
    if (receipt.get("split", "public") != "public" or tuple(receipt["seeds"]) != PUBLIC
            or receipt["max_steps"] != LIMIT or tuple(row["seed"] for row in rows) != PUBLIC):
        raise ValueError("public_pair_suite")
    for row in rows:
        if (type(row["steps"]) is not int or not 0 < row["steps"] <= LIMIT
                or type(row["achievements"]) is not int or not 0 <= row["achievements"] <= 22
                or type(row["score"]) not in (float, int) or not 0 <= row["score"] <= 1
                or type(row["died"]) is not bool or not row["died"] and row["steps"] != LIMIT
                or row["policy_error"] is not False or row["invalid_actions"] != 0 or row.get("error")):
            raise ValueError("public_pair_invalid_episode")
    score = fmean(row["score"] for row in rows)
    deaths = sum(row["died"] for row in rows)
    if (not math.isclose(receipt["score"], score, abs_tol=1e-9) or receipt["deaths"] != deaths
            or receipt["policy_errors"] != 0):
        raise ValueError("public_pair_summary")
    return {"steps": fmean(row["steps"] for row in rows), "score": score,
            "achievements": fmean(row["achievements"] for row in rows),
            "survivors": len(rows) - deaths}


def compare(baseline, candidate, *, image, parent, policy):
    if parent == policy:
        raise ValueError("public_pair_same_policy")
    first = _checked(baseline, image=image, policy=parent)
    last = _checked(candidate, image=image, policy=policy)
    pairs = []
    fields = ("steps", "score", "achievements", "died", "invalid_actions", "policy_error")
    for left, right in zip(baseline["episodes"], candidate["episodes"], strict=True):
        pairs.append({"seed": left["seed"], "baseline": {k: left[k] for k in fields},
                      "candidate": {k: right[k] for k in fields}, "delta": right["steps"] - left["steps"]})
    deltas = [pair["delta"] for pair in pairs]
    delta = fmean(deltas)
    # Two-sided paired t interval for this fixed 12-seed suite (11 degrees of freedom).
    margin = 2.20098516 * stdev(deltas) / math.sqrt(len(deltas))
    advance = delta > 0 and all(last[k] >= first[k] for k in ("score", "achievements"))
    return {"split": "public", "evaluator": image, "limit": LIMIT, "parent": parent, "policy": policy,
            "baseline": first, "candidate": last, "pairs": pairs, "mean_step_delta": delta,
            "exploratory_paired_t95": [delta - margin, delta + margin],
            "losses": sum(d < 0 for d in deltas), "ties": deltas.count(0), "gains": sum(d > 0 for d in deltas),
            "decision": "test_again" if advance else "reject"}


def _panel_state(comparison):
    metrics = [{"name": "Mean step change", "value": comparison["mean_step_delta"]}]
    for key in ("steps", "score", "achievements", "survivors"):
        for arm in ("baseline", "candidate"):
            metrics.append({"name": f"{arm.title()} {key}", "value": comparison[arm][key]})
    return {"run": comparison["policy"], "status": "ended", "planned": len(PUBLIC),
            "ended": len(PUBLIC), "judged": len(PUBLIC), "queued": 0, "running": 0, "metrics": metrics}


def _published(client, prefix, operation, payload):
    from .client import Rejected

    try:
        snapshot = client.send("source.snapshot", source=prefix)
    except Rejected as error:
        if (error.refusal or {}).get("code") == "unknown_source":
            return False
        raise
    registration = snapshot["registration"]
    fact = snapshot.get("facts", {}).get("state", {}).get("fact")
    if registration["plugin"] != "glyph" or registration["schema_ref"] != "glyph-state-v2":
        raise ValueError("public_pair_source_conflict")
    if fact is None:
        return False
    if fact["id"] != operation or fact["payload"] != payload:
        raise ValueError("public_pair_source_conflict")
    return True


def publish(client, state, comparison):
    """Publish one immutable set of public measurements and its inspectable Glyph view."""
    from synth_code_plugins._sdk.contracts import Health
    from synth_code_plugins._sdk.pack import SourcePublisher
    from synth_code_plugins._sdk.tools import packs

    from .pack_source import _feed_claim

    if (client.viewer is not None or state != client.state or comparison["split"] != "public"
            or tuple(pair["seed"] for pair in comparison["pairs"]) != PUBLIC
            or not re.fullmatch("[0-9a-f]{64}", comparison["policy"])):
        raise ValueError("public_pair_public_source_required")
    prefix = "public-" + comparison["policy"][:16]
    operation = hashlib.sha256(json.dumps(comparison, sort_keys=True, allow_nan=False).encode()).hexdigest()
    payload = _panel_state(comparison)
    # Only the fixed public summary fields enter the twelve-name development stream.
    values = {f"{arm}.{key}": comparison[arm][key] for arm in ("baseline", "candidate")
              for key in ("steps", "score", "achievements", "survivors")}
    values.update({"paired.steps_delta": comparison["mean_step_delta"], "candidate.completed": len(PUBLIC),
                   "candidate.finished": 1, "candidate.errors": 0})
    pack = packs(include={"glyph"}).get("glyph")
    if pack is None:
        raise ValueError("public_pair_glyph_unavailable")
    source = SourcePublisher(client, pack, "glyph", identity=prefix)
    source.validate(payload)
    with _feed_claim(client, prefix):
        published = _published(client, prefix, operation, payload)
        root = write_evaluation(state / "paired" / prefix, client.run, prefix, {Split.TRAIN: values}, immutable=True)
        outcome = register_glyph_source(client, prefix, root)
        if not published:
            source.register()
            try:
                source.fact(operation, payload)
                # Backfill is a historical snapshot, never a new live sample.
                source.health(Health.STALE if outcome is Registered.ALREADY else Health.CONNECTED)
            finally:
                source.unmount()
        return outcome


def grade(client, comparison):
    """Use the runtime's idempotent public-grade operation and existing attention budget."""
    constraint = client.send("record", id="craftax-public-12", kind="tanha.constraint", cause=1,
                             summary="Compare survival steps on 12 public seeds without reducing mean score "
                                     "or achievements. Review public-pair.json. No promotion on public data.")
    identity = comparison["policy"][:16]
    grades = []
    for row in comparison["pairs"]:
        pair = {"metric": "craftax_classic", "seed": row["seed"], "split": "public", "disposition": "scored",
                "baseline_hash": comparison["parent"], "candidate_hash": comparison["policy"],
                "baseline": row["baseline"]["score"], "candidate": row["candidate"]["score"]}
        receipt = client.send("assess", id=f"pair-{identity}-{row['seed']}", constraint=constraint["seq"], pair=pair)
        grades.append(receipt["grade"])
    return grades
