"""Exchangeable evaluators. A score names the evaluator, the cohort and the receipts it was made from."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from ..word_enum import WordEnum
from .definition import EvaluatorChoice, Metric
from .errors import ResearchCode, ResearchRefused, Stage
from .fields import Fields
from .statistics import SUPPORTED_CONFIDENCE_LEVELS, paired_t_critical

__all__ = (
    "BUILTIN_EVALUATORS", "Decision", "Estimate", "Evaluator", "Pair", "Reason", "Score", "Verdict", "Verdicts", "decide",
    "decode_score", "score",
)


class Verdict(WordEnum):
    BETTER = "better"
    WORSE = "worse"
    UNCLEAR = "unclear"
    NO_EVIDENCE = "no evidence"


class Verdicts(WordEnum):
    KEEP = "keep"
    REJECT = "reject"
    HOLD = "hold"


@dataclass(frozen=True, slots=True)
class Pair:
    seed: int
    baseline: float
    candidate: float


@dataclass(frozen=True, slots=True)
class Estimate:
    """The mean change with its interval, where a method gives one, and what the change means."""

    mean_change: float
    low: float | None
    high: float | None
    verdict: Verdict


class Evaluator(Protocol):
    """One way to judge matched pairs. `version` goes up when the same pairs could give another answer."""

    @property
    def version(self) -> int: ...

    def estimate(self, pairs: tuple[Pair, ...], confidence: float, *, higher_is_better: bool) -> Estimate: ...


def _read(low: float, high: float, *, higher_is_better: bool) -> Verdict:
    if low <= 0 <= high:
        return Verdict.UNCLEAR
    return Verdict.BETTER if (low > 0) is higher_is_better else Verdict.WORSE


@dataclass(frozen=True, slots=True)
class PairedT:
    """The mean of the paired changes with its Student-t interval."""

    version: int = 1

    def estimate(self, pairs: tuple[Pair, ...], confidence: float, *, higher_is_better: bool) -> Estimate:
        changes = [pair.candidate - pair.baseline for pair in pairs]
        mean = math.fsum(changes) / len(changes)
        spread = math.sqrt(math.fsum((change - mean) ** 2 for change in changes) / (len(changes) - 1))
        reach = paired_t_critical(len(changes) - 1, confidence) * spread / math.sqrt(len(changes))
        low, high = mean - reach, mean + reach
        return Estimate(mean, low, high, _read(low, high, higher_is_better=higher_is_better))


@dataclass(frozen=True, slots=True)
class SignTest:
    """How many pairs went up or down, with no assumption about how much. It gives no interval."""

    version: int = 1

    def estimate(self, pairs: tuple[Pair, ...], confidence: float, *, higher_is_better: bool) -> Estimate:
        ups = sum(pair.candidate > pair.baseline for pair in pairs)
        downs = sum(pair.candidate < pair.baseline for pair in pairs)
        mean = math.fsum(pair.candidate - pair.baseline for pair in pairs) / len(pairs)
        moved = ups + downs
        tail = sum(math.comb(moved, count) for count in range(max(ups, downs), moved + 1)) / 2**moved
        if ups == downs or 2 * tail > 1 - confidence:
            return Estimate(mean, None, None, Verdict.UNCLEAR)
        return Estimate(mean, None, None, Verdict.BETTER if (ups > downs) is higher_is_better else Verdict.WORSE)


BUILTIN_EVALUATORS: Mapping[str, Evaluator] = {"paired-t": PairedT(), "sign-test": SignTest()}


@dataclass(frozen=True, slots=True)
class Score:
    step: str
    metric: str
    evaluator: str
    cohort: str
    receipts: str
    pairs: int
    missing: int
    gains: int
    losses: int
    ties: int
    mean_change: float | None
    low: float | None
    high: float | None
    verdict: Verdict

    def wire(self) -> dict[str, object]:
        return {
            "step": self.step, "metric": self.metric, "evaluator": self.evaluator, "cohort": self.cohort,
            "receipts": self.receipts, "pairs": self.pairs, "missing": self.missing, "gains": self.gains,
            "losses": self.losses, "ties": self.ties, "mean_change": self.mean_change, "low": self.low,
            "high": self.high, "verdict": self.verdict.value,
        }


def decode_score(raw: object) -> Score:
    fields = Fields(raw, "score")

    def count(name: str) -> int:
        return fields.whole(name, 0, 10**6)

    found = Score(
        fields.name("step"), fields.name("metric"), fields.digest("evaluator"), fields.digest("cohort"),
        fields.digest("receipts"), count("pairs"), count("missing"), count("gains"), count("losses"), count("ties"),
        fields.optional("mean_change", fields.number), fields.optional("low", fields.number),
        fields.optional("high", fields.number), fields.choice("verdict", Verdict),
    )
    fields.done()
    return found


def score(
    step: str, metric: Metric, choice: EvaluatorChoice, evaluators: Mapping[str, Evaluator], *,
    cohort: str, receipts: str, pairs: tuple[Pair, ...], missing: int,
) -> Score:
    evaluator = evaluators.get(choice.id)
    if evaluator is None or evaluator.version != choice.version:
        raise ResearchRefused(ResearchCode.EVALUATOR_UNKNOWN, Stage.SCORE,
                              f"no evaluator {choice.id} version {choice.version} is installed")
    if choice.confidence not in SUPPORTED_CONFIDENCE_LEVELS:
        raise ResearchRefused(ResearchCode.EVALUATOR_UNKNOWN, Stage.SCORE,
                              f"confidence {choice.confidence} is not one of {sorted(SUPPORTED_CONFIDENCE_LEVELS)}")
    gains = sum(pair.candidate > pair.baseline for pair in pairs)
    losses = sum(pair.candidate < pair.baseline for pair in pairs)
    # One pair gives a change but no spread, so it is no evidence for any evaluator.
    found = (evaluator.estimate(pairs, choice.confidence, higher_is_better=metric.higher_is_better)
             if len(pairs) > 1 else None)
    return Score(
        step, metric.key, choice.digest, cohort, receipts, len(pairs), missing, gains, losses,
        len(pairs) - gains - losses, None if found is None else found.mean_change,
        None if found is None else found.low, None if found is None else found.high,
        Verdict.NO_EVIDENCE if found is None else found.verdict,
    )


class Reason(WordEnum):
    """Said of one metric."""

    BETTER = "is better and nothing is worse"
    WORSE = "is worse"
    NOT_SHOWN = "is not shown to be better"
    INCOMPLETE = "has missing pairs"


@dataclass(frozen=True, slots=True)
class Decision:
    """Keep or reject, the reason, and the scores that it rests on."""

    verdict: Verdicts
    metric: str
    reason: Reason
    evaluator: str
    cohort: str
    receipts: tuple[str, ...]

    def wire(self) -> dict[str, object]:
        return {"verdict": self.verdict.value, "metric": self.metric, "reason": self.reason.value,
                "evaluator": self.evaluator, "cohort": self.cohort, "receipts": list(self.receipts)}


def decide(scores: tuple[Score, ...], target: str) -> Decision:
    """Keep a candidate that is better on the target and worse on nothing. Missing pairs hold the decision."""
    if len({item.evaluator for item in scores}) != 1:
        raise ResearchRefused(ResearchCode.EVALUATOR_MIXED, Stage.DECIDE,
                              "scores of two evaluators cannot be used in one decision")
    if len({item.cohort for item in scores}) != 1:
        raise ResearchRefused(ResearchCode.COHORT_MISMATCH, Stage.DECIDE,
                              "scores of two cohorts cannot be used in one decision")
    chosen = next((item for item in scores if item.step == target), None)
    if chosen is None:
        raise ResearchRefused(ResearchCode.STEP_UNKNOWN, Stage.DECIDE, f"there is no score of {target}")
    short = [item for item in scores if item.missing or item.verdict is Verdict.NO_EVIDENCE]
    worse = [item for item in scores if item.verdict is Verdict.WORSE]
    if short:
        found = Verdicts.HOLD, short[0].metric, Reason.INCOMPLETE
    elif worse:
        found = Verdicts.REJECT, worse[0].metric, Reason.WORSE
    elif chosen.verdict is Verdict.BETTER:
        found = Verdicts.KEEP, chosen.metric, Reason.BETTER
    else:
        found = Verdicts.REJECT, chosen.metric, Reason.NOT_SHOWN
    return Decision(*found, chosen.evaluator, chosen.cohort, tuple(item.receipts for item in scores))
