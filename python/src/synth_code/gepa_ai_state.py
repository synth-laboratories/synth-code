"""The ``gepa-ai-state`` payload: one upstream gepa-ai run, folded, bounded by bytes (SYN-6630).

``project_state`` reads a :class:`~synth_code.gepa_ai_glyph.GepaAiFold` and returns the
snapshot the ``gepa-ai`` pack renders. It names nothing from Hillclimb: no spend, no
subscription window, no rollouts. Metric calls are metric calls; the held-out pass names its
own split. Each row is capped by count and characters, then the oldest lineage rows (then
failed attempts, then curve points) are shed until the encoded snapshot fits
``LIMITS.gepa_ai_state_bytes_max``, the ``gepa-ai`` source's payload bound.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .gepa_ai_glyph import GepaAiFold, candidate_key
from .hillclimb_evidence import evaluate_paired_runs
from .limits import LIMITS
from .paired_comparison import (
    CaseOutcome,
    ComparisonDecision,
    EvaluationRun,
    EvidenceCitation,
    SpendReceipt,
)

__all__ = (
    "PHASES",
    "StateTooLarge",
    "encoded_size",
    "evaluate_held_out_comparison",
    "project_state",
)

# The panel's phase word for each fold phase or terminal run lifecycle.
PHASES = {
    "running": "Optimizing",
    "evaluating": "Evaluating held-out",
    "completed": "Complete",
    "failed": "Failed",
}
_TEXT = LIMITS.gepa_ai_state_text_chars
_DIFF_LINES = LIMITS.gepa_ai_state_diff_lines
_LINEAGE_ROWS = LIMITS.gepa_ai_state_lineage_rows
_FAILED_ROWS = LIMITS.gepa_ai_state_failed_rows
_BYTES_MAX = LIMITS.gepa_ai_state_bytes_max


class StateTooLarge(ValueError):
    """The snapshot still exceeds its byte bound with every sheddable row gone."""


def encoded_size(state: dict[str, Any]) -> int:
    """Bytes as the source publisher encodes the snapshot."""
    return len(json.dumps(state, sort_keys=True, allow_nan=False).encode("utf-8"))


def _lineage_row(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "parent": row["parent"],
        "candidate": row["candidate"],
        "disposition": row["disposition"],
        "reason": row["reason"][:_TEXT],
        "parent_score": row["parent_score"],
        "candidate_score": row["candidate_score"],
        "diff": [line[:_TEXT] for line in row["diff"][:_DIFF_LINES]],
    }
    if "lineage_status" in row:
        out["lineage_status"] = row["lineage_status"]
    if "example_deltas" in row:
        out["example_deltas"] = [
            {**delta, "example": delta["example"][:_TEXT]} for delta in row["example_deltas"]
        ]
    if "feedback" in row:
        out["feedback"] = [item[:_TEXT] for item in row["feedback"]]
    return out


def evaluate_held_out_comparison(
    fold: GepaAiFold,
    *,
    baseline_run_id: str,
    candidate_run_id: str,
    evaluator_digest: str,
    input_digest: str,
    baseline_version_digest: str,
    candidate_version_digest: str,
    seeds: Mapping[str, int] | None = None,
    baseline_spend: SpendReceipt | None = None,
    candidate_spend: SpendReceipt | None = None,
    min_improvement: float = 0.0,
    max_case_regression: float = 0.0,
    approved_root: Path | str | None = None,
    ledger_path: Path | str | None = None,
    extra_citations: Sequence[EvidenceCitation] = (),
) -> ComparisonDecision:
    """Evaluate ``fold.held_out`` through strict paired comparison and optional read-only ledger verification."""
    held = fold.held_out
    if held is None:
        raise ValueError("gepa_ai_state_held_out_missing")

    case_ids = sorted(held.seed_scores)
    if seeds is None:
        case_seeds = {case_id: idx for idx, case_id in enumerate(case_ids)}
    else:
        missing_seeds = [case_id for case_id in case_ids if case_id not in seeds]
        if missing_seeds:
            raise ValueError(f"gepa_ai_state_missing_case_seeds:{','.join(missing_seeds)}")
        case_seeds = {case_id: seeds[case_id] for case_id in case_ids}

    ordered_seeds = tuple(dict.fromkeys(case_seeds[case_id] for case_id in case_ids))
    base_spend = baseline_spend or SpendReceipt(cost_usd=0.0, evaluations=len(case_ids))
    cand_spend = candidate_spend or SpendReceipt(cost_usd=0.0, evaluations=len(case_ids))

    baseline_run = EvaluationRun(
        run_id=baseline_run_id,
        label=candidate_key(0),
        evaluator_digest=evaluator_digest,
        input_digest=input_digest,
        version_digest=baseline_version_digest,
        split=held.split,
        seeds=ordered_seeds,
        cases=tuple(
            CaseOutcome(case_id=case_id, seed=case_seeds[case_id], score=held.seed_scores[case_id])
            for case_id in case_ids
        ),
        spend=base_spend,
    )
    candidate_run = EvaluationRun(
        run_id=candidate_run_id,
        label=candidate_key(held.best_candidate_idx),
        evaluator_digest=evaluator_digest,
        input_digest=input_digest,
        version_digest=candidate_version_digest,
        split=held.split,
        seeds=ordered_seeds,
        cases=tuple(
            CaseOutcome(case_id=case_id, seed=case_seeds[case_id], score=held.best_scores[case_id])
            for case_id in case_ids
        ),
        spend=cand_spend,
    )
    return evaluate_paired_runs(
        baseline_run,
        candidate_run,
        approved_root=approved_root,
        ledger_path=ledger_path,
        min_improvement=min_improvement,
        max_case_regression=max_case_regression,
        extra_citations=extra_citations,
    )


def _comparison_summary(decision: ComparisonDecision) -> dict[str, Any]:
    first = decision.first_failing_case
    return {
        "decision": decision.decision.value,
        "rationale": decision.rationale[:_TEXT],
        "mean_delta": decision.mean_delta,
        "scored_pairs": decision.scored_pairs,
        "improved_count": decision.improved_count,
        "regressed_count": decision.regressed_count,
        "tied_count": decision.tied_count,
        "first_failing_case": (
            None
            if first is None
            else {
                "case_id": first.case_id[:_TEXT],
                "seed": first.seed,
                "baseline_score": first.baseline_score,
                "candidate_score": first.candidate_score,
                "delta": first.delta,
                "failure_reason": (first.failure_reason or "")[:_TEXT],
            }
        ),
        "decision_sha256": decision.decision_sha256,
        "citations": [citation.to_dict() for citation in decision.citations],
    }


def project_state(
    fold: GepaAiFold,
    *,
    run: str,
    target: str,
    lever: str,
    lifecycle: str | None = None,
    paired_decision: ComparisonDecision | None = None,
) -> dict[str, Any]:
    """The bounded ``gepa-ai-state`` snapshot. ``lifecycle`` overrides the fold's phase once the
    producer has closed the run (``completed`` or ``failed``)."""
    phase = lifecycle or fold.phase
    candidates = fold.candidates
    seed = candidates.get(0)
    best = max(candidates.values(), key=lambda item: (item.val_mean, -item.index), default=None)
    latest = candidates[max(candidates)] if candidates else None
    seen = (
        (fold.train_split, fold.seen_train),
        (fold.val_split, fold.seen_val),
        (fold.held_out_split, fold.held_out is not None),
    )
    state: dict[str, Any] = {
        "run": run,
        "target": target[:_TEXT],
        "lever": lever[:_TEXT],
        "status": PHASES[phase],
        "phase": phase,
        "cursor": fold.cursor,
        "iteration": fold.iteration,
        "objective_name": fold.objective_name,
        "seed_score": seed.val_mean if seed else None,
        "valset_best": best.val_mean if best else None,
        "valset_latest": latest.val_mean if latest else None,
        "incumbent": {"id": candidate_key(best.index), "score": best.val_mean} if best else None,
        "active_candidates": len(candidates),
        "eval_budget": {"used": fold.metric_calls, "total": fold.metric_calls_budget},
        "splits": {
            "train": fold.train_split,
            "validation": fold.val_split,
            "held_out": fold.held_out_split,
            "present": [name for name, present in seen if present],
            "missing": [name for name, present in seen if not present],
        },
        "frontier": fold._frontier_rows(),
        "score_curve": fold.curve[-LIMITS.gepa_ai_glyph_curve_points:],
        "lineage": [_lineage_row(row) for row in fold.lineage[-_LINEAGE_ROWS:]],
        "failures": len(fold.failed),
        "failed_attempts": [
            {"candidate": row["candidate"], "reason": row["reason"][:_TEXT]} for row in fold.failed[-_FAILED_ROWS:]
        ],
        "held_out": None,
    }
    if fold.held_out is not None:
        held = fold.held_out
        pairs = sorted(held.seed_scores)
        held_payload: dict[str, Any] = {
            "split": held.split,
            "selected": candidate_key(held.best_candidate_idx),
            "seed": candidate_key(0),
            "mean_delta": held.mean_delta(),
            "pairs": len(pairs),
            # No interval is claimed for this pass.
            "ci_low": None,
            "ci_high": None,
            "examples": [
                {
                    "example": key[:_TEXT],
                    "seed": held.seed_scores[key],
                    "selected": held.best_scores[key],
                    "delta": held.best_scores[key] - held.seed_scores[key],
                }
                for key in pairs[: LIMITS.gepa_ai_glyph_example_deltas_max]
            ],
        }
        if paired_decision is not None:
            held_payload["comparison"] = _comparison_summary(paired_decision)
        state["held_out"] = held_payload
    return _shed(state)


def _shed(state: dict[str, Any]) -> dict[str, Any]:
    for key in ("lineage", "failed_attempts", "score_curve"):
        while encoded_size(state) > _BYTES_MAX and state[key]:
            state[key] = state[key][1:]
    if encoded_size(state) > _BYTES_MAX:
        raise StateTooLarge("gepa_ai_state_bytes_exceeded")
    return state
