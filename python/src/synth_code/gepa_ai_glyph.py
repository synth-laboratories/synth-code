"""Project upstream gepa-ai callback receipts into Glyph (SYN-6482, SYN-6630).

``GepaAiFold`` is the shared, Hillclimb-free fold. Two writers read it:
``synth_code.gepa_ai_trace.OptimizationTrace`` (workload ``gepa-ai``, the gepa-ai pack, Temper
monitors) and the legacy :class:`GepaAiGlyph` below, kept only because the public v0.0.3
Banking77 journey in the Glyph pack's ``glyph-job`` view and its installed proofs
(``tests/installed_gepa_ai_banking77.py``, ``tests/installed_optimizer_panels_proof.py``) read
its ``hillclimb:progress`` board.

Each receipt is committed as one ``gepa-ai:callback`` record (the callback
receipt, verbatim). The fold below turns the receipts so far into the same
``hillclimb:progress`` snapshot the v0.0.3 Glyph GEPA views already render, with
``cursor`` = the receipt ordinal. No new view is involved.

Mapping (upstream -> view):
- ``on_valset_evaluated`` -> a frontier candidate ``c<idx>`` with its validation
  mean, per-case validation scores and lineage row ``c<parent> -> c<idx>``
  (``accepted``), including the prompt diff against its parent.
- ``on_candidate_rejected`` -> lineage row ``c<parent> -> it<iteration>``
  (``rejected``) with upstream's minibatch sums and reason. Upstream assigns a
  rejected proposal no candidate index, so it is named by its iteration.
- ``on_error`` -> lineage row (``invalid``) and a failed-attempt receipt.
- the runner's held-out pass (never an upstream callback) -> ``held_out`` and
  per-case ``paired_worlds`` on the ``final_test`` split.
- spend never crosses a callback: ``spend_state = unavailable``, never ``$0``.
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from statistics import mean
from typing import Any, Self
from uuid import UUID

from .gepa_ai_receipts import Callback, Receipt, UpstreamIdentity
from .limits import LIMITS

__all__ = ("CALLBACK_KIND", "HELD_OUT_KIND", "GepaAiFold", "GepaAiGlyph", "HeldOut", "read_journal", "read_receipts")

CALLBACK_KIND = "gepa-ai:callback"
HELD_OUT_KIND = "gepa-ai:held-out"
PROGRESS_KIND = "hillclimb:progress"
_LINEAGE_ROWS = LIMITS.gepa_ai_glyph_lineage_rows
_CURVE_POINTS = LIMITS.gepa_ai_glyph_curve_points
_DIFF_LINES = LIMITS.gepa_ai_glyph_diff_lines
_DIFF_LINE_CHARS = LIMITS.gepa_ai_glyph_diff_line_chars
_REASON_CHARS = LIMITS.gepa_ai_glyph_reason_chars
_FRONTIER_ROWS = LIMITS.gepa_ai_glyph_frontier_rows
_EXAMPLE_DELTAS_MAX = LIMITS.gepa_ai_glyph_example_deltas_max
_FEEDBACK_ROWS = LIMITS.gepa_ai_glyph_feedback_rows
_FEEDBACK_CHARS = LIMITS.gepa_ai_glyph_feedback_chars
VIEW_SPEC_NAME = "synth-code-view.toml"
VIEW_SPEC = """\
name = "gepa-ai GEPA"
overview = true
inspect_hint = true
focus = "best-vs-seed"
icon = "◇"
role = "brand"
pill = ["ended", "planned"]
[tiers]
48 = ["held-out"]
80 = ["rollouts completed", "evaluations", "active candidates", "splits", "failures", "spend", "held-out"]
96 = ["rollouts completed", "evaluations", "active candidates", "splits", "failures", "spend", "held-out"]
[widgets]
48 = []
80 = ["score-curve", "lineage", "frontier"]
96 = ["score-curve", "lineage", "frontier"]
"""


class SplitName:
    TRAIN_MINIBATCH = "train_minibatch"
    VALSET = "valset"
    HELD_OUT = "final_test"


class Verdict:
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    INVALID = "invalid"


def candidate_key(index: int) -> str:
    return f"c{index}"


def proposal_key(iteration: int) -> str:
    return f"it{iteration}"


def _accept_reason(event: dict[str, Any], split: str) -> str:
    """Why upstream accepted a candidate: its split mean and, for 0/1 scores, how many cases were
    correct, so "7 of 7 evaluated" never reads as a perfect score."""
    evaluated, total = event["num_examples_evaluated"], event["total_valset_size"]
    cases = f"{evaluated} cases" if evaluated == total else f"{evaluated} of {total} cases"
    mean = f"accepted at iteration {event['iteration']}; {split} mean {event['average_score']:.3f}"
    scores = list(event["scores_by_val_id"].values())
    if scores and all(score in (0, 1) for score in scores):
        correct = sum(1 for score in scores if score == 1)
        return f"{mean} · {correct}/{len(scores)} correct over {cases}"
    return f"{mean} over {cases}"


def _prompt_diff(parent: str | None, child: str | None) -> list[str]:
    if parent is None or child is None:
        return []
    lines = [
        line[:_DIFF_LINE_CHARS]
        for line in difflib.unified_diff(parent.splitlines(), child.splitlines(), lineterm="", n=0)
        if not line.startswith(("---", "+++", "@@"))
    ]
    return lines[:_DIFF_LINES]


def _example_deltas(parent: _Candidate | None, child: _Candidate) -> list[dict[str, Any]]:
    if parent is None:
        return []
    shared = sorted(parent.val_scores.keys() & child.val_scores.keys())
    rows = [
        {
            "example": example_id,
            "parent": parent.val_scores[example_id],
            "candidate": child.val_scores[example_id],
            "delta": child.val_scores[example_id] - parent.val_scores[example_id],
        }
        for example_id in shared
    ]
    rows.sort(key=lambda item: (-abs(item["delta"]), item["example"]))
    return rows[:_EXAMPLE_DELTAS_MAX]


def _extract_feedback(raw_rows: object) -> list[str]:
    if not isinstance(raw_rows, list):
        return []
    entries: list[str] = []
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        feedback = row.get("Feedback")
        if not isinstance(feedback, str):
            continue
        cleaned = " ".join(feedback.split())
        if not cleaned:
            continue
        output = row.get("Generated Outputs")
        if isinstance(output, str):
            out_clean = " ".join(output.split())
            if out_clean:
                cleaned = f"{cleaned} (got: {out_clean})"
        entries.append(cleaned[:_FEEDBACK_CHARS])
        if len(entries) >= _FEEDBACK_ROWS:
            break
    return entries


@dataclass(frozen=True, slots=True)
class HeldOut:
    """The runner's paired held-out pass; upstream gepa-ai has no such callback."""

    best_candidate_idx: int
    seed_scores: dict[str, float]
    best_scores: dict[str, float]
    split: str = SplitName.HELD_OUT

    @classmethod
    def from_json(cls, raw: dict[str, Any], *, split: str = SplitName.HELD_OUT) -> HeldOut:
        if raw.get("split") != split or raw.get("origin") != "runner":
            raise ValueError(f"held-out pass must be the runner's {split} evaluation")
        if raw["seed_scores"].keys() != raw["best_scores"].keys():
            raise ValueError("held-out pass must pair the same cases")
        return cls(raw["best_candidate_idx"], dict(raw["seed_scores"]), dict(raw["best_scores"]), split)

    def mean_delta(self) -> float:
        return mean(self.best_scores[key] - self.seed_scores[key] for key in self.seed_scores)

    def as_json(self) -> dict[str, Any]:
        return {
            "split": self.split,
            "origin": "runner",
            "best_candidate_idx": self.best_candidate_idx,
            "seed_scores": self.seed_scores,
            "best_scores": self.best_scores,
        }


@dataclass
class _Candidate:
    index: int
    prompt: str
    parents: tuple[int, ...]
    val_mean: float
    val_scores: dict[str, float]


@dataclass
class GepaAiFold:
    """Pure fold of upstream receipts: candidates, lineage, frontier, budget, splits, held-out.

    ``synth_code.gepa_ai_state.project_state`` reads it for the gepa-ai pack;
    :func:`v003_board` reads it for the legacy v0.0.3 Glyph-pack route."""

    valset_ids: tuple[str, ...]
    lever: str
    objective_name: str = "valset_mean"
    train_split: str = SplitName.TRAIN_MINIBATCH
    val_split: str = SplitName.VALSET
    held_out_split: str = SplitName.HELD_OUT
    cursor: int = -1
    # ``running`` -> ``evaluating`` (upstream ended, held-out pending) -> ``completed``.
    phase: str = "running"
    candidates: dict[int, _Candidate] = field(default_factory=dict)
    lineage: list[dict[str, Any]] = field(default_factory=list)
    failed: list[dict[str, Any]] = field(default_factory=list)
    curve: list[dict[str, Any]] = field(default_factory=list)
    selected_parent: dict[int, int] = field(default_factory=dict)
    proposals: dict[int, str] = field(default_factory=dict)
    feedback_by_iteration: dict[int, list[str]] = field(default_factory=dict)
    pareto_front: tuple[int, ...] = ()
    metric_calls: int | None = None
    metric_calls_budget: int | None = None
    iteration: int | None = None
    seen_train: bool = False
    seen_val: bool = False
    held_out: HeldOut | None = None
    open_evaluations: dict[int, int] = field(default_factory=dict)

    def _val_id(self, key: str) -> str:
        # Upstream keys validation scores by valset position.
        position = int(key)
        return self.valset_ids[position] if 0 <= position < len(self.valset_ids) else key

    def apply(self, receipt: Receipt) -> None:
        if receipt.cursor != self.cursor + 1:
            raise ValueError(f"gepa-ai receipt cursor gap: {self.cursor} -> {receipt.cursor}")
        self.cursor = receipt.cursor
        event = receipt.event
        match receipt.callback:
            case Callback.ITERATION_START:
                iteration = event.get("iteration")
                if type(iteration) is int and iteration >= 0:
                    self.iteration = iteration
            case Callback.MINIBATCH_SAMPLED:
                self.seen_train = True
            case Callback.CANDIDATE_SELECTED:
                self.selected_parent[event["iteration"]] = event["candidate_idx"]
            case Callback.REFLECTIVE_DATASET_BUILT:
                dataset = event.get("dataset")
                raw = dataset.get(self.lever) if isinstance(dataset, dict) else None
                extracted = _extract_feedback(raw)
                if extracted:
                    self.feedback_by_iteration[event["iteration"]] = extracted
            case Callback.PROPOSAL_END:
                prompt = event["new_instructions"].get(self.lever)
                if prompt is not None:
                    self.proposals[event["iteration"]] = prompt
            case Callback.PARETO_FRONT_UPDATED:
                front = event.get("new_front")
                if isinstance(front, list):
                    self.pareto_front = tuple(idx for idx in front if type(idx) is int and idx >= 0)
            case Callback.VALSET_EVALUATED:
                self.seen_val = True
                self._valset(event)
            case Callback.CANDIDATE_REJECTED:
                self.seen_train = True
                self._unaccepted(event["iteration"], Verdict.REJECTED, event["reason"],
                                 event["old_score"], event["new_score"])
            case Callback.EVALUATION_START:
                iteration = event["iteration"]
                self.open_evaluations[iteration] = self.open_evaluations.get(iteration, 0) + 1
                if not event.get("is_seed_candidate", False):
                    self.seen_train = True
            case Callback.EVALUATION_END:
                iteration = event["iteration"]
                self.open_evaluations[iteration] = self.open_evaluations.get(iteration, 0) - 1
            case Callback.ERROR:
                exception = event["exception"]
                # Upstream raises on_error for any iteration exception; only an
                # evaluation that started and never ended is an invalid evaluation.
                kind = (
                    "invalid evaluation"
                    if self.open_evaluations.get(event["iteration"], 0) > 0
                    else "upstream error"
                )
                reason = f"{kind}: {exception['type']}: {exception['message']}"
                self._unaccepted(event["iteration"], Verdict.INVALID, reason, None, None)
                self.failed.append({
                    "reason": reason[:_REASON_CHARS],
                    "candidate": proposal_key(event["iteration"]),
                })
            case Callback.BUDGET_UPDATED:
                used = event.get("metric_calls_used")
                remaining = event.get("metric_calls_remaining")
                if type(used) is int and used >= 0:
                    self.metric_calls = used
                    if type(remaining) is int and remaining >= 0:
                        self.metric_calls_budget = used + remaining
            case Callback.OPTIMIZATION_END:
                total_iterations = event.get("total_iterations")
                if type(total_iterations) is int and total_iterations >= 0:
                    self.iteration = total_iterations
                self.phase = "evaluating" if self.held_out is None else "completed"
            case _:
                pass

    def apply_held_out(self, held_out: HeldOut, cursor: int) -> None:
        """The runner's pass is committed after the last receipt, at the next cursor."""
        if self.held_out is not None or cursor != self.cursor + 1:
            raise ValueError(f"gepa-ai held-out cursor gap: {self.cursor} -> {cursor}")
        if held_out.split != self.held_out_split:
            raise ValueError(f"gepa-ai held-out pass is on {held_out.split}, not {self.held_out_split}")
        self.cursor = cursor
        self.held_out = held_out
        self.phase = "completed"

    def _valset(self, event: dict[str, Any]) -> None:
        index = event["candidate_idx"]
        parents = tuple(event["parent_ids"])
        prompt = event["candidate"][self.lever]
        scores = {self._val_id(key): value for key, value in event["scores_by_val_id"].items()}
        candidate = _Candidate(index, prompt, parents, event["average_score"], scores)
        self.candidates[index] = candidate
        if parents:
            parent = self.candidates.get(parents[0])
            row: dict[str, Any] = {
                "parent": candidate_key(parents[0]),
                "candidate": candidate_key(index),
                "disposition": Verdict.ACCEPTED,
                "reason": _accept_reason(event, self.val_split)[:_REASON_CHARS],
                "parent_score": parent.val_mean if parent else None,
                "candidate_score": event["average_score"],
                "diff": _prompt_diff(parent.prompt if parent else None, prompt),
            }
            deltas = _example_deltas(parent, candidate)
            if deltas:
                row["example_deltas"] = deltas
            if parent is None:
                row["lineage_status"] = "parent_unavailable"
            feedback = self.feedback_by_iteration.get(event["iteration"])
            if feedback:
                row["feedback"] = feedback
            self.lineage.append(row)
        best = max(item.val_mean for item in self.candidates.values())
        self.curve.append({"seq": self.cursor, "score": best})

    def _unaccepted(
        self, iteration: int, verdict: str, reason: str,
        parent_minibatch: float | None, child_minibatch: float | None,
    ) -> None:
        parent_index = self.selected_parent.get(iteration)
        parent = self.candidates.get(parent_index) if parent_index is not None else None
        detail = reason
        if parent_minibatch is not None:
            detail = f"{reason} (train minibatch sums)"
        row: dict[str, Any] = {
            "parent": candidate_key(parent_index) if parent_index is not None else None,
            "candidate": proposal_key(iteration),
            "disposition": verdict,
            "reason": detail[:_REASON_CHARS],
            "parent_score": parent_minibatch,
            "candidate_score": child_minibatch,
            "diff": _prompt_diff(parent.prompt if parent else None, self.proposals.get(iteration)),
        }
        if parent_index is None or parent is None:
            row["lineage_status"] = "parent_unavailable"
        feedback = self.feedback_by_iteration.get(iteration)
        if feedback:
            row["feedback"] = feedback
        self.lineage.append(row)

    def _frontier_rows(self) -> list[dict[str, Any]]:
        if self.pareto_front:
            source = "pareto_front"
            indices = list(self.pareto_front)
        else:
            source = "evaluated"
            indices = list(self.candidates)
        rows: list[dict[str, Any]] = []
        for idx in indices:
            cand = self.candidates.get(idx)
            rows.append({
                "id": candidate_key(idx),
                "score": cand.val_mean if cand is not None else None,
                "parent": candidate_key(cand.parents[0]) if cand is not None and cand.parents else None,
                "source": source,
            })
        rows.sort(
            key=lambda item: (
                item["score"] is None,
                -(item["score"] if item["score"] is not None else 0.0),
                item["id"],
            )
        )
        return rows[:_FRONTIER_ROWS]


def v003_board(fold: GepaAiFold) -> dict[str, Any]:
    """The v0.0.3 Glyph pack's ``hillclimb:progress`` board for this fold (legacy route).

    Only :class:`GepaAiGlyph` writes it: the public v0.0.3 Banking77 journey in ``glyph-job``
    and its installed proofs read this shape. The gepa-ai pack reads ``gepa_ai_state`` instead.
    """
    seed = fold.candidates.get(0)
    best = max(fold.candidates.values(), key=lambda item: (item.val_mean, -item.index), default=None)
    present_splits = [
        name
        for name, present in (
            (fold.train_split, fold.seen_train),
            (fold.val_split, fold.seen_val),
            (fold.held_out_split, fold.held_out is not None),
        )
        if present
    ]
    missing_splits = [
        name
        for name, present in (
            (fold.train_split, fold.seen_train),
            (fold.val_split, fold.seen_val),
            (fold.held_out_split, fold.held_out is not None),
        )
        if not present
    ]
    body: dict[str, Any] = {
        "cursor": fold.cursor,
        "lifecycle": fold.phase,
        "seed_score": seed.val_mean if seed else None,
        "best_score": best.val_mean if best else None,
        "score_curve_kind": "completed_validation",
        "score_curve": fold.curve[-_CURVE_POINTS:],
        "lineage": fold.lineage[-_LINEAGE_ROWS:],
        "spend_micros": None,
        "spend_state": "unavailable",
        "subscription_window": None,
        "held_out": None,
        "failures": len(fold.failed),
        "rollouts_completed": fold.metric_calls,
        "objective_name": fold.objective_name,
        "active_candidates": len(fold.candidates),
        "eval_budget": {
            "used": fold.metric_calls,
            "total": fold.metric_calls_budget,
        },
        "splits": {
            "train": fold.train_split,
            "validation": fold.val_split,
            "held_out": fold.held_out_split,
            "present": present_splits,
            "missing": missing_splits,
        },
        "frontier": fold._frontier_rows(),
    }
    if fold.iteration is not None:
        body["iteration"] = fold.iteration
    if best is not None:
        body["incumbent"] = {"id": candidate_key(best.index), "score": best.val_mean}
        latest = fold.candidates[max(fold.candidates)]
        if latest.index != best.index:
            body["challenger"] = {"id": candidate_key(latest.index), "score": latest.val_mean}
    if fold.failed:
        body["failed_attempts"] = fold.failed[-_LINEAGE_ROWS:]
    if fold.held_out is not None:
        pairs = sorted(fold.held_out.seed_scores)
        deltas = [fold.held_out.best_scores[key] - fold.held_out.seed_scores[key] for key in pairs]
        body["held_out"] = {
            "mean_delta": mean(deltas),
            "pairs": len(pairs),
            # No paired-t interval is claimed for this pass.
            "ci_low": None,
            "ci_high": None,
        }
        body["paired_worlds"] = [
            {
                "world": key,
                "delta": delta,
                "champion": fold.held_out.best_scores[key],
                "seed": fold.held_out.seed_scores[key],
            }
            for key, delta in zip(pairs, deltas, strict=True)
        ][:_LINEAGE_ROWS]
        body["paired_policies"] = {
            "selected": candidate_key(fold.held_out.best_candidate_idx),
            "seed": candidate_key(0),
        }
        selected = fold.candidates.get(fold.held_out.best_candidate_idx)
        if selected is not None:
            body["selected_dev"] = selected.val_mean
    return body


class GepaAiGlyph:
    """Upstream ``GEPACallback`` sink that commits receipts and folded progress to Glyph.

    Use as ``ReceiptRecorder(sink=adapter.accept)`` live, or feed recorded
    receipts to ``accept`` for a replay. ``resume`` re-folds the receipts already
    committed to the Glyph directory and continues after the last cursor.
    """

    def __init__(
        self, output: Path, run_id: UUID, upstream: UpstreamIdentity, *,
        valset_ids: Iterable[str], lever: str, target: str, resume: bool = False,
        objective_name: str = "valset_mean",
        train_split: str = SplitName.TRAIN_MINIBATCH,
        val_split: str = SplitName.VALSET,
        held_out_split: str = SplitName.HELD_OUT,
    ) -> None:
        from synth_glyph import Writer

        self.run_id = run_id
        self.fold = GepaAiFold(
            tuple(valset_ids),
            lever,
            objective_name=objective_name,
            train_split=train_split,
            val_split=val_split,
            held_out_split=held_out_split,
        )
        self._previous: dict[str, Any] | None = None
        if resume:
            receipts, held_out = read_journal(output, run_id)
            for receipt in receipts:
                self.fold.apply(receipt)
            if held_out is not None:
                self.fold.apply_held_out(*held_out)
            self._previous = v003_board(self.fold) if self.fold.cursor >= 0 else None
        else:
            output.mkdir(parents=True, exist_ok=False)
            # The existing per-source view-spec sidecar: same GEPA panel, upstream
            # naming, and no Craftax map widget for a text-classification target.
            (output / VIEW_SPEC_NAME).write_text(VIEW_SPEC, encoding="utf-8")
        self._writer = Writer(output, run_id)
        if not resume:
            self._writer.run(run_id, {
                "workload": "gepa",
                "target": target,
                "optimizer": "gepa-ai",
                "upstream": upstream.as_json(),
            })

    def accept(self, receipt: Receipt) -> None:
        if receipt.cursor <= self.fold.cursor:
            return
        self.fold.apply(receipt)
        self._writer.emit(self.run_id, CALLBACK_KIND, receipt.as_json())
        self._publish()

    def held_out(self, held_out: HeldOut) -> None:
        if self.fold.held_out is not None:
            if self.fold.held_out != held_out:
                raise ValueError("gepa-ai run already holds a different held-out pass")
            return
        self.fold.apply_held_out(held_out, self.fold.cursor + 1)
        self._writer.emit(self.run_id, HELD_OUT_KIND, {"cursor": self.fold.cursor, **held_out.as_json()})
        self._publish()

    def _publish(self) -> None:
        progress = v003_board(self.fold)
        if progress != self._previous:
            self._writer.emit(self.run_id, PROGRESS_KIND, progress)
            self._previous = progress

    def close(self) -> None:
        self._writer.__exit__(None, None, None)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def read_journal(output: Path, run_id: UUID) -> tuple[list[Receipt], tuple[HeldOut, int] | None]:
    """The committed receipts (cursor order, no gaps) and held-out pass of one run."""
    from synth_glyph.cli import project

    projection = project(output)
    if projection["run_id"] != str(run_id):
        raise ValueError("Glyph journal belongs to another gepa-ai run")
    receipts: dict[int, Receipt] = {}
    held_out: tuple[HeldOut, int] | None = None
    for event in projection["extensions"]:
        if event["subject"] != str(run_id):
            continue
        if event["kind"] == HELD_OUT_KIND:
            body = dict(event["body"])
            entry = (HeldOut.from_json(body), body.pop("cursor"))
            if held_out is not None and held_out != entry:
                raise ValueError("conflicting gepa-ai held-out passes")
            held_out = entry
        elif event["kind"] == CALLBACK_KIND:
            receipt = Receipt.from_json(event["body"])
            if receipts.setdefault(receipt.cursor, receipt) != receipt:
                raise ValueError(f"conflicting gepa-ai receipts at cursor {receipt.cursor}")
    ordered = [receipts[key] for key in sorted(receipts)]
    if [receipt.cursor for receipt in ordered] != list(range(len(ordered))):
        raise ValueError("gepa-ai receipts have a cursor gap")
    return ordered, held_out


def read_receipts(output: Path, run_id: UUID) -> list[Receipt]:
    return read_journal(output, run_id)[0]
