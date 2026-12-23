"""Did the session help? One local record per owner decision (SUB-303).

With measurement on, each keep, reject or retest the owner makes is recorded with what the session
itself saw: the goal, the evidence, how it was shown, what was asked and how long it took. The
result starts `unresolved`. Only later evidence can call it held or reversed; the decision alone
never does. No prompt, answer, reason or screen content is kept. The records and the opening times
live in the file that holds the owner's consent, `study`, and go when it is withdrawn.
"""
from __future__ import annotations

from collections import Counter
from enum import StrEnum
from statistics import median

from pydantic import Field

from ..limits import LIMITS
from . import study
from .storage import Closed, Local, key

_SHA = r"^[0-9a-f]{64}$"
_STORE = "decision_outcomes"
_DROPPED = "decision_outcomes_dropped"
_OPENED = "opened"
# What a session cannot see for itself; the matched trials of `study` hold these.
NOT_MEASURED = ("active_seconds", "rework", "repeated_explanations", "correct")


class Verdict(StrEnum):
    KEEP = "keep"
    REJECT = "reject"
    RETEST = "retest"


class Help(StrEnum):
    """What the session did before the owner decided."""

    ASKED = "asked"
    # The owner chose quiet timing: a waiting question was held back on purpose.
    SILENT = "silent"
    NOTHING_TO_ASK = "nothing_to_ask"


class Result(StrEnum):
    UNRESOLVED = "unresolved"
    HELD = "held"
    REVERSED = "reversed"
    ABANDONED = "abandoned"


_VERIFIED = frozenset({Result.HELD, Result.REVERSED})


class Outcome(Closed):
    decision: str = Field(pattern=_SHA)
    goal: str = Field(pattern=_SHA)
    evaluator: str = Field(pattern=_SHA)
    evidence: str = Field(pattern=_SHA)
    epoch: str
    verdict: Verdict
    help: Help
    questions: int = Field(ge=0)
    format: str
    timing: str
    # From opening the evidence to deciding; None when measurement was off at the opening.
    elapsed_seconds: int | None = Field(ge=0)
    result: Result = Result.UNRESOLVED
    verified_by: str | None = Field(default=None, pattern=_SHA)
    corrections: int = Field(default=0, ge=0)


class Opening(Closed):
    """When the owner first opened this evidence at this revision of the session."""

    evidence: str = Field(pattern=_SHA)
    epoch: str
    at: int


class Settle(Closed):
    """The owner's statement of how a decision turned out."""

    decision: str = Field(pattern=_SHA)
    result: Result
    ref: dict | None = None


def _openings(store: dict) -> tuple[Opening, ...]:
    return tuple(Opening.model_validate(row) for row in store.get(_OPENED, []))


def openings(local: Local) -> tuple[Opening, ...]:
    return _openings(local.get(study.STORE))


def opened(local: Local, epoch: str, ref: dict, now: int) -> None:
    """Note when the owner first opened REF at this revision. The oldest notes go first."""
    mark = Opening(evidence=key(ref), epoch=epoch, at=now)
    with local.edit(study.STORE) as store:
        rows = _openings(store)
        if not study.consented(store) or any((row.evidence, row.epoch) == (mark.evidence, epoch) for row in rows):
            return
        kept = (*rows, mark)[-LIMITS.companion_decision_outcomes_max:]
        store[_OPENED] = [row.model_dump(mode="json") for row in kept]


def _elapsed(seen: tuple[Opening, ...], epoch: str, ref: dict, now: int) -> int | None:
    evidence = key(ref)
    at = next((row.at for row in seen if (row.evidence, row.epoch) == (evidence, epoch)), None)
    return None if at is None else max(now - at, 0)


def observe(
    data: dict, epoch: str, now: int, content: dict, decision: dict, shown: dict, seen: tuple[Opening, ...],
) -> Outcome:
    """What the session knows at the moment of DECISION on the comparison in CONTENT, SHOWN this way."""
    ref, comparison = content["ref"], content["comparison"]
    questions = sum(1 for row in data.get("questions", {}).values() if row["ref"] == ref)
    quiet = shown["timing"] == "quiet"
    return Outcome(
        decision=decision["id"], goal=comparison["request_sha256"], evaluator=comparison["evaluator"],
        evidence=key(ref), epoch=epoch, verdict=Verdict(decision["decision"]),
        help=Help.SILENT if quiet else Help.ASKED if questions else Help.NOTHING_TO_ASK,
        questions=questions, format=shown["format"], timing=shown["timing"],
        elapsed_seconds=_elapsed(seen, epoch, ref, now),
    )


def _read(store: dict) -> list[Outcome]:
    return [Outcome.model_validate(row, strict=False) for row in store.get(_STORE, [])]


def _write(store: dict, rows: list[Outcome]) -> None:
    store[_STORE] = [row.model_dump(mode="json") for row in rows]


def record(local: Local, outcome: Outcome) -> None:
    """Keep OUTCOME once; a retried decision keeps its first record and its result."""
    with local.edit(study.STORE) as store:
        rows = _read(store)
        if not study.consented(store) or any(row.decision == outcome.decision for row in rows):
            return
        rows.append(outcome)
        extra = max(len(rows) - LIMITS.companion_decision_outcomes_max, 0)
        if extra:
            store[_DROPPED] = store.get(_DROPPED, 0) + extra
        _write(store, rows[extra:])


def settle(local: Local, request: Settle, content: dict | None) -> dict:
    """Record how a decision turned out. CONTENT is the opened REF of REQUEST.

    Held or reversed needs newer evidence from the decision's own evaluator; abandoned takes none.
    """
    if request.result in _VERIFIED and content is None:
        raise ValueError("outcome_evidence_required")
    if request.result not in _VERIFIED and (content is not None or request.result is Result.UNRESOLVED):
        raise ValueError("outcome_invalid")
    verified_by, evaluator = None, None
    if content is not None:
        if "comparison" not in content:
            raise ValueError("comparison_required")
        verified_by, evaluator = key(content["ref"]), content["comparison"]["evaluator"]
    with local.edit(study.STORE) as store:
        if not study.consented(store):
            raise ValueError("measurement_disabled")
        rows = _read(store)
        index = next((i for i, row in enumerate(rows) if row.decision == request.decision), None)
        if index is None:
            raise ValueError("decision_not_recorded")
        row = rows[index]
        if verified_by is not None and verified_by == row.evidence:
            raise ValueError("newer_evidence_required")
        if evaluator is not None and evaluator != row.evaluator:
            raise ValueError("evaluator_mismatch")
        if (row.result, row.verified_by) != (request.result, verified_by):
            corrected = row.corrections + (row.result is not Result.UNRESOLVED)
            rows[index] = row = row.model_copy(
                update={"result": request.result, "verified_by": verified_by, "corrections": corrected}
            )
            _write(store, rows)
        return row.model_dump(mode="json")


def _summary(rows: list[Outcome]) -> dict:
    results = Counter(row.result for row in rows)
    timed = [row.elapsed_seconds for row in rows if row.elapsed_seconds is not None]
    return {
        "decisions": len(rows),
        "results": {result.value: results[result] for result in Result},
        "help": {name.value: sum(row.help is name for row in rows) for name in Help},
        "questions": sum(row.questions for row in rows),
        "corrections": sum(row.corrections for row in rows),
        "elapsed_seconds": {"measured": len(timed), "not_measured": len(rows) - len(timed),
                            "median": median(timed) if timed else None},
    }


def report(local: Local) -> dict:
    """Counts by result, view and timing. It describes decisions; it cannot show that a view helped."""
    store = local.get(study.STORE)
    rows = _read(store)
    return _summary(rows) | {
        "measurement": study.consented(store),
        "by_format": {name: _summary([r for r in rows if r.format == name]) for name in sorted({r.format for r in rows})},
        "by_timing": {name: _summary([r for r in rows if r.timing == name]) for name in sorted({r.timing for r in rows})},
        "dropped": store.get(_DROPPED, 0), "not_measured": list(NOT_MEASURED),
        "benefit": "not_established", "scope": "local_descriptive_only", "reporting": False,
    }
