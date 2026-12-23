"""Build the AR-single and AR-swarm board rows from a Temper run's records and events."""

from __future__ import annotations

import json
import math
from decimal import Decimal
from pathlib import Path

from synth_code.limits import LIMITS

from .temper_checkpoint_outcome import checkpoint_outcomes
from .temper_run_board import RunBoard, SlotFacts, Verdict, policy_diff

__all__ = ["build_snapshot"]

_ITEMS_MAX = LIMITS.glyph_ar_board_items_max
_BOARD_BYTES_MAX = LIMITS.temper_board_bytes_max
_COUNT_BYTES = len(', "rows_not_shown": 10000')


def _score(value: object) -> float | None:
    if type(value) not in (int, float) or not math.isfinite(value):
        return None
    return float(value)


def _reason(text: str) -> str:
    return text[: LIMITS.gepa_ai_glyph_reason_chars]


def _run_event(sequence: int) -> str:
    return f"events.jsonl seq {sequence}"


def _comparison(facts: SlotFacts, split: str | None) -> dict | None:
    """This result against the leader it was compared with, on the run's one evaluator."""
    baseline = facts.baseline
    if facts.candidate is None or facts.score is None or baseline is None or baseline.score is None:
        return None
    return {
        "candidate": facts.candidate,
        "baseline": baseline.candidate,
        "split": split,
        "candidate_score": facts.score,
        "baseline_score": baseline.score,
        "delta": facts.score - baseline.score,
    }


def _add_run_facts(experiment: dict, facts: SlotFacts, board: RunBoard) -> None:
    experiment["evidence_refs"].append(_run_event(facts.seq))
    if facts.change is not None:
        experiment["change"] = _reason(facts.change)
    if facts.failure is not None:
        experiment["rationale"] = _reason(facts.failure)
    review = next((row for row in reversed(board.reviews) if row.slot == facts.slot), None)
    if review is not None:
        experiment["evidence_refs"].append(_run_event(review.seq))
        experiment["rationale"] = _reason(
            f"{review.reason} · {review.reviewer or 'reviewer not recorded'}"
        )
    if (diff := policy_diff(board, facts)) is not None:
        experiment["policy_diff"] = diff
    if (compared := _comparison(facts, board.split)) is not None:
        experiment["parent"] = compared["baseline"]
        experiment["parent_score"] = compared["baseline_score"]
        experiment["evaluator_results"] = [
            {
                "metric": "reward",
                "value": compared["candidate_score"],
                "baseline": compared["baseline_score"],
                "delta": compared["delta"],
                "split": board.split,
            }
        ]


def _lanes(board: RunBoard) -> list[dict]:
    lanes = []
    for worker, slots in board.workers().items():
        now = slots[-1]
        scored = [slot for slot in slots if slot.score is not None]
        best = None
        reported = [slot.cost_usd for slot in slots if slot.cost_usd is not None]
        if scored:
            pick = min if board.minimize else max
            best = pick(scored, key=lambda slot: slot.score)
        lanes.append(
            {
                "worker": worker,
                "state": now.state.value,
                "slot": now.slot,
                "step": now.step,
                "activity": now.activity,
                "model": now.model,
                "best_score": best.score if best else None,
                "best_candidate": best.candidate if best else None,
                "leads": board.leader is not None
                and board.leader.slot in {slot.slot for slot in slots},
                "failure": _reason(now.failure) if now.failure else None,
                "cost_usd": sum(reported) if reported else None,
                "cost_unreported": len(slots) - len(reported),
                "attempts": [
                    {
                        "slot": slot.slot,
                        "state": slot.state.value,
                        "score": slot.score,
                        "change": _reason(slot.change) if slot.change else None,
                        "failure": _reason(slot.failure) if slot.failure else None,
                        "source_event_seq": slot.seq,
                    }
                    for slot in slots[-LIMITS.glyph_ar_meters_max :]
                ],
            }
        )
    return lanes[:_ITEMS_MAX]


def _conflicts(board: RunBoard) -> list[dict]:
    rows = []
    for review in board.disagreements():
        kept = review.leader.candidate if review.leader is not None else None
        found = [
            slot.worker for slot in board.slots.values()
            if slot.candidate == review.candidate and slot.slot != review.slot
        ]
        worker = next(
            (slot.worker for slot in board.slots.values() if slot.slot == review.slot), review.slot
        )
        rows.append(
            {
                "id": f"review-{review.seq}",
                "candidate": review.candidate,
                "workers": sorted({worker, *found}),
                "score": review.score,
                "scores": list(review.scores),
                "leader": kept,
                "leader_score": review.leader.score if review.leader is not None else None,
                "verdict": review.verdict.value,
                "reason": _reason(review.reason),
                "reviewer": review.reviewer,
                "outcome": "promoted" if review.verdict is Verdict.ACCEPT else "not_promoted",
                "source_event_seq": review.seq,
            }
        )
    return rows[-_ITEMS_MAX:]


def _timeline(board: RunBoard) -> list[dict]:
    """The research log: each step's result, then the critic's decision on it."""
    rows = []
    reviews = {review.slot: review for review in board.reviews}
    for (step, tag), slot in sorted(board.slots.items()):
        review = reviews.get(tag)
        status = review.verdict.value if review is not None else slot.state.value
        score = "no score" if slot.score is None else f"{slot.score:.4g}"
        why = slot.failure or slot.change
        rows.append(
            {
                "stage": f"Step {step}" if step else "Baseline",
                "status": status,
                "detail": f"{score} · {why}"[:160] if why else score,
            }
        )
    return rows[-_ITEMS_MAX:]


def _single_facts(board: RunBoard) -> dict:
    facts: dict = {"next_decision": board.next_decision(), "timeline": _timeline(board)}
    stated = [slot for _, slot in sorted(board.slots.items()) if slot.change is not None]
    if stated:
        facts["hypothesis"] = _reason(f"{stated[-1].slot}: {stated[-1].change}")
    if board.reviews:
        last = board.reviews[-1]
        facts["critic_disposition"] = last.verdict.value
        score = "no score" if last.score is None else f"{last.score:.4g}"
        facts["critic_summary"] = _reason(f"{last.candidate[:16]} {score} · {last.reason}")
    return facts


def _experiments(projection: dict, board: RunBoard) -> tuple[list[dict], list[dict]]:
    records = projection["records"]
    judgments = {
        record["body"]["attempt"]: record["body"]["value"]
        for record in records.values()
        if record["kind"] == "judgment"
    }
    critic = {
        (event["body"]["step"], event["body"]["slot_tag"]): event["body"]
        for event in sorted(projection["extensions"], key=lambda event: event["seq"])
        if event["kind"] == "hillclimb:critic_verdict"
        and event["delivery"] == "authoritative"
        and "step" in event["body"]
        and "slot_tag" in event["body"]
    }
    attempts = []
    for attempt_id, attempt in records.items():
        if attempt["kind"] != "attempt":
            continue
        request = records[attempt["body"]["request"]]["body"]
        step, worker = request["step"], request["slot_tag"]
        value = judgments.get(attempt_id, {})
        score = _score(value.get("value")) if value.get("kind") == "measured" else None
        review = critic.get((step, worker), {})
        disposition = (
            review.get("verdict")
            or attempt["termination"]
            or attempt["execution"]
            or "unavailable"
        )
        attempts.append((step, worker, attempt_id, disposition, score, review))
    experiments: list[dict] = []
    workers = []
    for step, worker, attempt_id, disposition, score, review in sorted(attempts)[
        -_ITEMS_MAX:
    ]:
        reason = review.get("reason")
        experiment = {
            "id": attempt_id,
            "disposition": disposition,
            "score": score,
            "evaluation": f"Step {step}",
            "evidence_refs": [attempt_id],
        }
        if score is not None:
            experiment["evaluator_results"] = [
                {"metric": "reward", "value": score, "split": board.split}
            ]
        if isinstance(reason, str):
            experiment["critic_feedback"] = _reason(reason)
        facts = board.slots.get((step, worker))
        if facts is not None:
            _add_run_facts(experiment, facts, board)
        experiments.append(experiment)
        if step == 0:
            continue
        lane = {
            "id": attempt_id,
            "role": "worker",
            "status": disposition,
            "lane": worker,
            "best_score": score,
            "history": [
                {"experiment": attempt_id, "disposition": disposition, "score": score}
            ],
        }
        if facts is not None:
            lane["blocked_reason"] = facts.failure[:160] if facts.failure else None
            lane["hypothesis"] = experiment.get("change")
            lane["matched_comparison"] = _comparison(facts, board.split)
        if review.get("verdict"):
            lane["critic_verdict"] = {
                "verdict": review["verdict"],
                "reason": experiment.get("critic_feedback"),
            }
        workers.append(lane)
    return experiments, workers


def _fit(snapshot: dict) -> dict:
    """Keep a long run's board inside its byte limit by dropping its oldest rows.

    Every worker and current value stays, and ``rows_not_shown`` counts what was dropped.
    """

    def oversized() -> bool:
        return len(json.dumps(snapshot).encode()) > _BOARD_BYTES_MAX - _COUNT_BYTES

    for experiment in snapshot["experiments"] if "experiments" in snapshot else ():
        if not oversized():
            return snapshot
        experiment.pop("policy_diff", None)
    dated = [snapshot[key] for key in ("experiments", "timeline") if key in snapshot]
    dated += [lane["attempts"] for lane in snapshot.get("lanes", ())]
    dated += [snapshot[key] for key in ("workers", "conflicts") if key in snapshot]
    while oversized():
        longest = max(dated, key=lambda rows: len(json.dumps(rows)))
        if len(longest) <= 1:
            raise ValueError("Temper board exceeds its byte limit with one row per list")
        del longest[0]
        snapshot["rows_not_shown"] = snapshot.get("rows_not_shown", 0) + 1
    return snapshot


def build_snapshot(
    receipt: dict, projection: dict, preregistration: dict, cursor: int,
    board: RunBoard, *, events_path: Path | None = None
) -> dict:
    experiments, workers = _experiments(projection, board)
    status = receipt["status"]
    score = _score(receipt.get("best_score"))
    policy = receipt.get("champion_policy_id")
    incumbent = (
        {"id": policy, "score": score, "split": board.split} if policy else None
    )
    leader = board.leader
    if incumbent is not None and leader is not None and leader.candidate == policy:
        finder = next((slot for slot in board.slots.values() if slot.slot == leader.slot), None)
        incumbent["worker"] = finder.worker if finder is not None else "seed"
        if incumbent["score"] is None:
            incumbent["score"] = leader.score
    spend = receipt.get("spent_usd_micros") or {}
    measured = (
        spend.get("state") == "measured"
        and type(spend.get("value")) is int
        and spend["value"] >= 0
    )
    spend_state = (
        spend.get("state")
        if spend.get("state") in {"unknown", "in_doubt"}
        else "unavailable"
    )
    cap = preregistration.get("limits", {}).get("cost_usd_max")
    seed_heldout = _score(receipt.get("seed_heldout_score"))
    champion_heldout = _score(receipt.get("heldout_score"))
    held_out = None
    if seed_heldout is not None and champion_heldout is not None:
        held_out = {
            "mean_delta": champion_heldout - seed_heldout,
            "pairs": None,
            "ci_low": None,
            "ci_high": None,
        }
    common = {"cursor": cursor, "lifecycle": status, "held_out": held_out}
    if board.stale:
        common["heard_at"] = board.heard_at
    if receipt["algorithm"] == "autoresearch":
        return _fit(common | {
            "stage": receipt.get("stop_reason") or receipt.get("stage"),
            "hypothesis": None,
            "incumbent": incumbent,
            "experiments": experiments,
            "meters": [
                {
                    "unit": "USD",
                    "source": "receipt" if measured else spend_state,
                    "value": spend["value"] / 1_000_000 if measured else None,
                    "budget": cap,
                }
            ],
        } | _single_facts(board))
    return _fit(common | checkpoint_outcomes(
        projection["extensions"], projection["records"], receipt, events_path
    ) | {
        "shared_incumbent": incumbent,
        "next_decision": board.next_decision(),
        "controls": {"pack": "hillclimb", "verbs": list(board.controls)}
        if status in {"running", "paused"} and board.controls
        else None,
        "lanes": _lanes(board),
        "conflicts": _conflicts(board),
        "workers": workers,
        "frontier": [
            {
                "id": policy,
                "score": score if policy == receipt.get("champion_policy_id") else None,
            }
            for policy in receipt.get("pareto_frontier", [])[-_ITEMS_MAX:]
        ],
        "spend": {
            "state": "measured" if measured else spend_state,
            "receipt_micros": spend["value"] if measured else None,
            "budget_micros": int(Decimal(str(cap)) * 1_000_000)
            if cap is not None
            else None,
        },
    })
