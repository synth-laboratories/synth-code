"""Compare one candidate to a baseline without fitting, ranking or launching a job."""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, model_validator
from synth_code.companion.pairing import Id, Sha
from synth_code.companion.storage import Closed, decode, digest, key, read

from synth_code_plugins._sdk.held_out import _paired_result

Score = Annotated[float, Field(allow_inf_nan=False, ge=-1e12, le=1e12)]


class Case(Closed):
    case: Id
    seed: int = Field(ge=0, le=2**63-1)
    score: Score | None

    @property
    def identity(self):
        return self.case, self.seed


class Measurement(Closed):
    candidate: Id
    evaluator_sha256: Sha
    input_sha256: Sha
    policy_sha256: Sha
    split: Id
    rows: list[Case] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def unique(self):
        if len({row.identity for row in self.rows}) != len(self.rows):
            raise ValueError("duplicate_case")
        return self


class Pair(Closed):
    producer: Id
    request_sha256: Sha
    protected: list[Id] = Field(min_length=1, max_length=64)
    baseline: Measurement
    candidate: Measurement

    def compare(self) -> dict:
        a, b = self.baseline, self.candidate
        left, right = ({row.identity: row.score for row in x.rows} for x in (a, b))
        invalid = [field for field in ("evaluator_sha256", "input_sha256", "split")
                   if getattr(a, field) != getattr(b, field)]
        if a.candidate == b.candidate:
            invalid.append("same_candidate")
        if set(left) != set(right):
            invalid.append("cohort")
        if set(self.protected) - {c for c, _ in left}:
            invalid.append("unmeasured_protected_case")
        if any(v is None for v in (*left.values(), *right.values())):
            invalid.append("incomplete")
        identity = {"producer": self.producer, "request_sha256": self.request_sha256,
                    "evaluator": a.evaluator_sha256, "input": a.input_sha256, "split": a.split,
                    "baseline": a.candidate, "candidate": b.candidate,
                    "baseline_sha256": a.policy_sha256, "candidate_sha256": b.policy_sha256,
                    "protected": self.protected, "revision": key(self.model_dump())}
        if invalid:
            return identity | {"state": "unmatched", "reason": invalid, "decision": "retest",
                               "missing": sorted(left.keys() - right.keys()),
                               "extra": sorted(right.keys() - left.keys()),
                               "unscored": {name: sorted(row for row, score in side.items() if score is None)
                                            for name, side in (("baseline", left), ("candidate", right))},
                               "rows": [], "delta": None}
        rows = []
        total = Decimal(0)
        for case, seed in sorted(left):
            before, after = left[case, seed], right[case, seed]
            delta = Decimal(str(after)) - Decimal(str(before))
            total += delta
            rows.append({"id": key([case, seed]), "case": case, "seed": seed,
                         "before": before, "after": after, "delta": float(delta),
                         "protected": case in self.protected, "regression": delta < 0})
        violations = [r["id"] for r in rows if r["protected"] and r["regression"]]
        decision = "reject" if violations or total <= 0 else "keep"
        return identity | {"state": "matched", "violations": violations, "decision": decision,
                           "delta": float(total / len(rows)), "rows": rows}


def from_held_out(result: dict, comparison: Pair) -> dict:
    """Match a pinned run's original held-out export to both measurements.

    Only producer pairs with complete world identity and matching scores can be
    used. External input, evaluator and seed provenance must also be pinned by
    the experiment record. A validation mean cannot stand in for a paired run.
    """
    summary = result.get("termination") or {}
    if summary.get("run_id") != comparison.producer or summary.get("status") != "completed":
        raise ValueError("producer_not_completed")
    if (summary.get("frozen_policy") != comparison.candidate.candidate
            or result.get("algo", {}).get("seed_policy") != comparison.baseline.candidate):
        raise ValueError("policy_changed")
    if _paired_result(result) is None:
        raise ValueError("incomplete_pairs")
    held = result["held_out"]["pairs"]
    if any(not isinstance(r.get("world"), str) for r in held):
        raise ValueError("world_invalid")
    by_world = {r["world"]: r for r in held}
    for name, measurement in (("seed", comparison.baseline), ("champion", comparison.candidate)):
        if len(measurement.rows) != len(held) or {r.case for r in measurement.rows} != set(by_world):
            raise ValueError("producer_cohort_changed")
        for row in measurement.rows:
            actual = by_world[row.case]
            if (type(actual.get(name)) not in (float, int) or actual[name] != row.score
                    or ("world_seed" in actual and actual["world_seed"] != row.seed)):
                raise ValueError("producer_score_changed")
    for actual in held:
        difference = Decimal(str(actual["champion"])) - Decimal(str(actual["seed"]))
        if abs(difference - Decimal(str(actual["delta"]))) > Decimal("1e-12"):
            raise ValueError("producer_delta_changed")
    return comparison.compare()


def approved_launch(client, effect: str, pair: Pair) -> dict:
    """Verify native proposal, owner digest, dispatch operation and retained producer."""
    from synth_code.research_actions import verify_dispatch
    from synth_code.research_receipt import operation_root

    intent, operation = verify_dispatch(client, effect, None)
    args = intent["arguments"]
    if ((intent["pack"], intent["verb"], intent["approval"]) != ("hillclimb", "launch", "paid_spend")
            or args.get("algorithm") != "gepa" or args.get("request_sha256") != pair.request_sha256):
        raise ValueError("launch_unverified")
    root = operation_root(client.state, operation)
    if root.is_symlink() or root.parent.is_symlink():
        raise ValueError("launch_receipt_changed")
    raw = read(root / "result.json")
    if not raw:
        raise ValueError("launch_unsettled")
    result = decode(raw)
    launch = result.get("launch")
    if (result.get("effect") != effect or result.get("run_id") != pair.producer
            or not isinstance(launch, dict) or not launch or launch.get("dry_run") or "preflight" in launch):
        raise ValueError("launch_unverified")
    return {"effect": effect, "operation": operation, "run": pair.producer,
            "request_sha256": pair.request_sha256, "receipt_sha256": digest(raw),
            "cap_usd": args["cost_usd_max"]}


def decide(pair: dict, action: Literal["keep", "reject", "retest"], reason: str) -> dict:
    if action not in {"keep", "reject", "retest"} or not reason.strip() or len(reason.encode()) > 512:
        raise ValueError("decision_invalid")
    if action == "keep" and pair["decision"] != "keep":
        raise ValueError("unsafe_promotion")
    return {"revision": pair["revision"], "decision": action, "reason": reason,
            "id": key([pair["revision"], action, reason])}

def guide(comparison: dict, notes: list[dict]) -> dict:
    """History changes the check to perform. Only current evidence can justify keeping a candidate."""
    if any(entry["evaluator"] != comparison["evaluator"] for entry in notes):
        raise ValueError("evaluator_mismatch")
    failures = [entry["id"] for entry in notes if entry["result"] in {"failed", "rejected"}]
    if comparison["state"] != "matched":
        return {"next": "match_cohort", "decision": "retest", "prior_failures": failures}
    if failures:
        action = "recheck_conflict" if len(failures) < len(notes) else "verify_prior_failure"
        decision = "retest" if comparison["decision"] == "keep" else comparison["decision"]
    else:
        action, decision = "inspect_current_pairs", comparison["decision"]
    return {"next": action, "decision": decision, "prior_failures": failures}

# A confirmed objective can change the next check, never the measured outcome,
# deployment decision, approval, or the right to start a new experiment.
_CHECKS = {
    "reversibility": ("rollback", "Verify a return to the baseline before keeping the change"),
    "speed": ("latency", "Check time to a matched result first"),
    "quality": ("regressions", "Inspect the largest regression first"),
    "effort": ("effort", "Compare the remaining manual review effort"),
    "coverage": ("cohort", "Verify coverage of the protected cases"),
    "clarity": ("summary", "Summarize the paired evidence before the details"),
}


def next_check(pair: dict, priority: str | None = None) -> dict:
    if pair["state"] != "matched":
        action, label = "match_cohort", "Match the evaluation inputs before ranking"
    elif pair["violations"]:
        action, label = "protected", "Resolve the protected regression before considering a change"
    elif priority is None:
        action, label = "pairs", "Inspect the matched pairs"
    else:
        action, label = _CHECKS[priority]
    return {"action": action, "label": label, "decision": pair["decision"], "revision": pair["revision"]}
