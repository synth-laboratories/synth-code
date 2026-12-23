"""Build the evidence documents of a run. This is the only place that turns results into words and numbers."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta

from .definition import STEPS_VIEW, Arm, Metric, Step, StepKind, View
from .document import (
    MISSING,
    STATE_LABEL,
    Binding,
    Column,
    Dropped,
    EvidenceDocument,
    EvidenceState,
    Missing,
    Pill,
    Reading,
    Row,
    aged,
    instant,
    stamp,
)
from .evaluators import Decision, Score
from .state import RunState, StepState
from .trials import Origin, Outcome

__all__ = ("evidence_documents",)

_MISSING_STEP = {
    StepState.WAITING: Missing.NOT_STARTED, StepState.RUNNING: Missing.NOT_STARTED,
    StepState.IN_DOUBT: Missing.NOT_STARTED, StepState.NOT_APPROVED: Missing.NOT_APPROVED,
    StepState.CANCELLED: Missing.CANCELLED,
}
# No later answer will fill these in by itself.
_SETTLED = frozenset({Missing.TRIAL_FAILED, Missing.NOT_MEASURED, Missing.CANCELLED})
_LOST = _SETTLED | {Missing.IN_DOUBT}


def _number(value: float, places: int, *, signed: bool = False) -> str:
    shown = f"{value:+.{places}f}" if signed else f"{value:.{places}f}"
    # A change that rounds to nothing has no sign.
    if signed and float(shown) == 0:
        shown = shown[1:]
    return shown.replace("-", "−")


def _measured(label: str, value: float, metric: Metric, *, signed: bool = False) -> Reading:
    text = _number(value, metric.places, signed=signed)
    return Reading(text, f"{label} {text} {metric.unit}", value)


def _absent(label: str, why: Missing) -> Reading:
    return Reading(MISSING, f"{label}: {why.words}", None, why)


def _reading(state: RunState, step: Step, seed: int, metric: Metric, label: str) -> Reading:
    held = state.calls.get(state.call_for(step, seed).key)
    if held is None:
        return _absent(label, _MISSING_STEP.get(state.step_state(step), Missing.NOT_STARTED))
    if held.late:
        return _absent(label, Missing.CANCELLED)
    if held.result is None:
        if state.cancelled:
            return _absent(label, Missing.CANCELLED)
        return _absent(label, Missing.RUNNING if held.doubt is None else Missing.IN_DOUBT)
    if held.result.outcome is Outcome.FAILED:
        return _absent(label, Missing.TRIAL_FAILED)
    value = held.result.metrics.get(metric.key)
    return _absent(label, Missing.NOT_MEASURED) if value is None else _measured(label, value, metric)


def _change(baseline: Reading, candidate: Reading, metric: Metric) -> Reading:
    for reading in (baseline, candidate):
        if reading.missing is not None:
            return _absent("Change", reading.missing)
    if baseline.value is None or candidate.value is None:
        raise AssertionError("a reading has a value or the reason that it is missing")
    return _measured("Change", candidate.value - baseline.value, metric, signed=True)


def _estimate(score: Score, metric: Metric, confidence: float) -> str:
    if score.mean_change is None:
        return f"{metric.label}: {score.verdict.words}"
    change = _number(score.mean_change, metric.places + 1, signed=True)
    span = ""
    if score.low is not None and score.high is not None:
        low, high = (_number(value, metric.places + 1, signed=True) for value in (score.low, score.high))
        span = f" ({confidence:.0%} {low} to {high})"
    return f"{metric.label} {change} {metric.unit}{span}, {score.verdict.words}"


def _ending(state: RunState, decision: Decision) -> str:
    label = state.workflow.metric(decision.metric).label
    return f"{decision.verdict.words.capitalize()}: {label.lower()} {decision.reason.words}"


def _summary(state: RunState, score: Score | None, metric: Metric, measured: int, wanted: int) -> str:
    decision = state.decision_of(state.decide_step)
    verdict = "" if decision is None else f". {_ending(state, decision)}"
    if score is not None:
        return _estimate(score, metric, state.evaluator.confidence) + verdict
    waits = ", spend not approved" if state.denied is not None and not state.cancelled else ""
    return f"{measured} of {wanted} pairs{waits}"


def _state(state: RunState, readings: list[Reading], scored: bool) -> EvidenceState:
    measured = sum(reading.value is not None for reading in readings)
    settled = all(reading.value is not None or reading.missing in _SETTLED for reading in readings)
    if settled and not measured:
        return EvidenceState.FAILED
    if measured == len(readings) and scored:
        return EvidenceState.FINAL
    doubt = any(reading.missing is Missing.IN_DOUBT for reading in readings)
    if settled and scored or doubt or state.paused or state.cancelled or state.denied is not None:
        return EvidenceState.PARTIAL if measured else EvidenceState.WAITING
    return EvidenceState.LIVE if measured else EvidenceState.WAITING


def _document(
    state: RunState, session: str, run: str, view: str, title: str, columns: tuple[Column, ...], rows: tuple[Row, ...],
    *, found: EvidenceState, measured_at: str | None, summary: str, dropped: Dropped | None, failure: str | None,
) -> EvidenceDocument:
    label = STATE_LABEL[found]
    until = None
    if found is EvidenceState.LIVE:
        until = stamp(instant(state.last_at) + timedelta(seconds=state.workflow.limits.stall_seconds))
    origin = "Recorded trials" if state.origin is Origin.RECORDED else "Fresh trials"
    cohort = state.workflow.cohort
    chosen = state.selected.get(view)
    lost = "" if dropped is None else f". {dropped.words}"
    head = f"{title}. {label}. "
    return EvidenceDocument(
        view=view, title=title,
        binding=Binding(session, run, cohort.digest, cohort.baseline, cohort.candidate, state.evaluator.digest),
        state=found, cursor=state.cursor, measured_at=measured_at, current_until=until, origin=origin, columns=columns,
        rows=rows, summary=summary, spoken=f"{head}{summary}{lost}", selected=chosen, dropped=dropped, failure=failure,
        pill=Pill(label, summary, f"{title}, {label.lower()}: {summary}", f"{session}/{run}/{view}"),
    )


def _failure(state: RunState, step: Step) -> str:
    details = (call.result.detail for seed in state.workflow.cohort.seeds
               if (call := state.calls.get(state.call_for(step, seed).key)) is not None
               and call.result is not None and call.result.detail is not None)
    said = next(details, "No trial was measured")
    return said[:1].upper() + said[1:]


def _metric_view(state: RunState, session: str, run: str, view: View) -> EvidenceDocument:
    metric = state.workflow.metric(view.metric)
    judge = next((step for step in state.workflow.steps if step.metric == view.metric), None)
    trials = judge or next(step for step in state.workflow.steps if step.kind is StepKind.EVALUATE)
    arms = [state.arm_step(trials, arm) for arm in Arm]
    rows: list[Row] = []
    readings: list[Reading] = []
    for seed in state.workflow.cohort.seeds:
        pair = [_reading(state, step, seed, metric, arm.value.capitalize()) for step, arm in zip(arms, Arm, strict=True)]
        change = _change(pair[0], pair[1], metric)
        readings.append(change)
        cells = (*pair, change)
        rows.append(Row(f"seed-{seed}", str(seed), cells, f"Seed {seed}: " + ", ".join(cell.spoken for cell in cells)))
    score = None if judge is None else state.score_of(judge)
    measured = sum(reading.value is not None for reading in readings)
    found = _state(state, readings, score is not None or judge is None)
    lost = sum(reading.missing in _LOST for reading in readings)
    used = [call.at for call in state.calls.values() if call.result is not None and not call.late]
    return _document(
        state, session, run, view.id, view.title,
        tuple(Column(key, label, metric.unit) for key, label in
              (("baseline", "Baseline"), ("candidate", "Candidate"), ("change", "Change"))),
        tuple(rows), found=found,
        measured_at=max(used) if measured else None,
        summary=_summary(state, score, metric, measured, len(readings)),
        dropped=Dropped(lost, "no result for both trials") if lost else None,
        failure=_failure(state, arms[1]) if found is EvidenceState.FAILED else None,
    )


def _progress(state: RunState, step: Step) -> tuple[int, int]:
    if step.kind is not StepKind.TRIALS:
        return int(state.step_state(step) is StepState.DONE), 1
    seeds = state.workflow.cohort.seeds
    held = [state.calls.get(state.call_for(step, seed).key) for seed in seeds]
    done = sum(call is not None and call.result is not None and not call.late
               and call.result.outcome is Outcome.COMPLETED for call in held)
    return done, len(seeds)


def _steps_view(state: RunState, session: str, run: str) -> EvidenceDocument:
    rows, steps = [], [state.workflow.step(name) for name in state.workflow.order]
    for step in steps:
        done, wanted = _progress(state, step)
        word = state.step_state(step).value
        cells = (Reading(str(done), f"done {done}", done), Reading(str(wanted), f"of {wanted}", wanted))
        needs = f", after {', '.join(step.needs)}" if step.needs else ""
        rows.append(Row(step.id, f"{step.label}, {word}", cells, f"{step.label}: {word}, {done} of {wanted}{needs}"))
    states = [state.step_state(step) for step in steps]
    finished = sum(item is StepState.DONE for item in states)
    decision = state.decision_of(state.decide_step)
    if decision is not None:
        found = EvidenceState.FINAL if StepState.FAILED not in states else EvidenceState.PARTIAL
    elif state.paused or state.cancelled or state.denied is not None or StepState.IN_DOUBT in states:
        found = EvidenceState.PARTIAL if state.calls else EvidenceState.WAITING
    else:
        found = EvidenceState.LIVE if state.calls else EvidenceState.WAITING
    ending = f"{finished} of {len(steps)} steps" if decision is None else (
        _ending(state, decision))
    charged = f"{_number(state.committed_microusd / 1_000_000, 2)} US dollars"
    return _document(
        state, session, run, STEPS_VIEW, state.workflow.title,
        (Column("done", "Done", "items"), Column("planned", "Planned", "items")), tuple(rows), found=found,
        measured_at=None if found is EvidenceState.WAITING else state.last_at,
        summary=f"{ending}, {charged}", dropped=None, failure=None,
    )


def _all(state: RunState, session: str, run: str) -> Iterator[EvidenceDocument]:
    yield _steps_view(state, session, run)
    for view in state.workflow.views:
        yield _metric_view(state, session, run, view)


def evidence_documents(state: RunState, session: str, run: str, now: datetime) -> tuple[EvidenceDocument, ...]:
    return tuple(aged(found, now) for found in _all(state, session, run))
