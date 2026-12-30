"""A Rhodes trial as a row, who answered it, why it stopped, and the words that say so on a screen."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final

__all__ = ["CAUSES", "AnswersFrom", "ExperimentRow", "ExperimentsDisclosureProjection", "cause_line", "model_line"]

# Why a trial stopped, by the code Rhodes stored. The Mac app has the same words for the codes it knows (`TrialCause`).
CAUSES: Final[Mapping[str, str]] = MappingProxyType({
    "provider_unavailable": "Model not available", "provider_refused": "Model refused",
    "provider_timed_out": "Model timed out", "provider_exit": "Model stopped early",
    "unexpected_receipt": "Another model answered", "incomplete_receipt": "Usage not reported",
    "missing_answer": "No answer from the model", "synth_code_unavailable": "Synth Code not found",
    "stand_in_receipt": "A stand-in answered", "provider_receipt_in_stand_in_trial": "A provider answered in a stand-in trial",
    "token_limit_reached": "Token limit reached", "token_usage_missing": "Tokens not counted",
    "runner_error": "Runner failed", "worker_timeout": "Runner stopped answering", "disabled": "Rhodes turned off",
    "orchestra_failed": "Controller failed", "orchestra_cancel_failed": "Controller did not stop",
    "orchestra_refused": "Controller refused", "orchestra_cli_unavailable": "Controller unavailable",
    "orchestra_diverged": "Replay mismatch", "dispatch_denied": "Controller did not approve the next case",
    "invalid_decision": "Controller decision not accepted", "missing_or_duplicate_start": "Controller has another start",
    "journal_conflict": "Journal conflict", "unsafe_journal": "Journal not safe to open",
})


class AnswersFrom(StrEnum):
    """The values Rhodes writes in `answers_from`, and one for a Rhodes that did not write any yet."""

    SYNTH = "synth"
    CODEX = "codex"
    FIXTURE = "fixture"
    STAND_IN = "stand_in"
    NOT_SAID = "not_said"

    @classmethod
    def read(cls, trial: Mapping[str, Any], field: str = "answers_from") -> AnswersFrom:
        """A Rhodes from before this field, or one that writes a value from after this client, is no proof of a real model."""
        try:
            return cls(trial[field])
        except (KeyError, ValueError):
            return cls.NOT_SAID

    @property
    def said(self) -> str:
        """What follows a model or a score on the same row. A real model needs no word."""
        match self:
            case AnswersFrom.STAND_IN:
                return " · Stand-in"
            case AnswersFrom.NOT_SAID:
                return " · Source unknown"
            case AnswersFrom.SYNTH | AnswersFrom.CODEX | AnswersFrom.FIXTURE:
                return ""


def model_line(trial: Mapping[str, Any], trace: Sequence[Mapping[str, Any]]) -> str:
    """`Model · inkling-2-mini`, and who answered where no real model is known to: the same words as the Mac app.

    A Rhodes from before `answers_from` still names a stand-in in its TRACE.
    """
    answers = AnswersFrom.read(trial)
    if answers is AnswersFrom.NOT_SAID and any(step.get("provider") == AnswersFrom.STAND_IN for step in trace):
        answers = AnswersFrom.STAND_IN
    return f"Model · {trial['model']}{answers.said}"


def cause_line(trial: Mapping[str, Any]) -> str | None:
    """`Cause · Controller refused`, or None when Rhodes stored no cause. A code without words here is shown as it is."""
    stored = trial.get("reason")
    if not isinstance(stored, str) or not stored:
        return None
    return f"Cause · {CAUSES.get(stored) or f'Not known ({stored})'}"


@dataclass(frozen=True, slots=True)
class ExperimentRow:
    id: str
    state: str
    state_label: str
    model: str
    finished: int
    total: int
    score: float | None
    active: bool
    answers_from: AnswersFrom

    @classmethod
    def read(cls, row: Mapping[str, Any]) -> ExperimentRow:
        state, score = str(row.get("state", "unknown")), row.get("score")
        return cls(
            id=str(row["id"]), state=state, state_label=state.capitalize(), model=str(row.get("model", "")),
            finished=int(row.get("finished", 0)), total=int(row.get("total", 0)),
            score=float(score) if score is not None else None, active=state == "running", answers_from=AnswersFrom.read(row),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ExperimentsDisclosureProjection:
    enabled: bool
    rows: tuple[ExperimentRow, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "active_count": sum(1 for r in self.rows if r.active), "rows": [asdict(r) for r in self.rows]}
