"""What a run is now: a fold of its entries. Nothing about a run is kept anywhere else."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from .definition import (
    Arm,
    EvaluatorChoice,
    Step,
    StepKind,
    Workflow,
    decode_workflow,
    evaluator_choice,
)
from .errors import ResearchCode, ResearchRefused, Stage
from .evaluators import Decision, Reason, Score, Verdicts, decode_score
from .fields import Fields, digest
from .journal import Entry, EntryKind
from .trials import Origin, Outcome, TrialCall, TrialResult, decode_result, trial_call

__all__ = ("Call", "Control", "Denied", "RunState", "StepState", "fold")


class Control(StrEnum):
    PAUSE = "pause"
    RESUME = "resume"
    CANCEL = "cancel"
    RETRY = "retry"
    APPROVE = "approve"
    EVALUATOR = "evaluator"
    SELECT = "select"


class StepState(StrEnum):
    WAITING = "waiting"
    RUNNING = "running"
    IN_DOUBT = "in doubt"
    NOT_APPROVED = "spend not approved"
    CANCELLED = "cancelled"
    FAILED = "failed"
    DONE = "done"

    @property
    def settled(self) -> bool:
        return self in (StepState.FAILED, StepState.DONE)


@dataclass(frozen=True, slots=True)
class Call:
    key: str
    owner: str
    at: str
    doubt: str | None = None
    result: TrialResult | None = None
    late: bool = False


@dataclass(frozen=True, slots=True)
class Denied:
    code: ResearchCode
    needed_microusd: int
    allowed_microusd: int
    controls: int


@dataclass(slots=True)
class RunState:
    workflow: Workflow
    provider: str
    origin: Origin
    price_microusd: int
    evaluator: EvaluatorChoice
    calls: dict[str, Call] = field(default_factory=dict)
    scores: dict[tuple[str, str], Score] = field(default_factory=dict)
    decisions: dict[str, Decision] = field(default_factory=dict)
    denied: Denied | None = None
    approved_microusd: int = 0
    paused: bool = False
    cancelled: bool = False
    attempts: dict[str, int] = field(default_factory=dict)
    selected: dict[str, str | None] = field(default_factory=dict)
    controls: int = 0
    cursor: int = 0
    last_at: str = ""

    def call_for(self, step: Step, seed: int) -> TrialCall:
        """A trial that completed is kept. Only a failed one moves to the step's newest attempt."""
        if step.arm is None:
            raise ResearchRefused(ResearchCode.STEP_TYPE, Stage.TRIAL, f"{step.id} has no trials")
        last = self.attempts.get(step.id, 1)
        for attempt in range(1, last + 1):
            asked = trial_call(self.provider, self.workflow.cohort, step.arm, seed, attempt)
            held = self.calls.get(asked.key)
            if attempt == last or (held is not None and held.result is not None
                                   and held.result.outcome is Outcome.COMPLETED):
                return asked
        raise AssertionError("an attempt is always found")

    def arm_step(self, evaluate: Step, arm: Arm) -> Step:
        return next(step for step in map(self.workflow.step, evaluate.needs) if step.arm is arm)

    def receipts(self, evaluate: Step) -> str:
        """The digest of exactly the results one score rests on."""
        rows = []
        for arm in Arm:
            step = self.arm_step(evaluate, arm)
            for seed in self.workflow.cohort.seeds:
                call = self.calls.get(self.call_for(step, seed).key)
                rows.append([arm.value, seed, None if call is None or call.result is None or call.late
                             else call.result.digest])
        return digest(rows)

    def score_of(self, evaluate: Step) -> Score | None:
        """The score by the evaluator in use now, of the results there are now."""
        found = self.scores.get((evaluate.id, self.evaluator.digest))
        return found if found is not None and found.receipts == self.receipts(evaluate) else None

    def decision_of(self, step: Step) -> Decision | None:
        scores = [self.score_of(self.workflow.step(need)) for need in step.needs]
        found = self.decisions.get(self.evaluator.digest)
        if found is None or any(item is None for item in scores):
            return None
        return found if found.receipts == tuple(item.receipts for item in scores if item is not None) else None

    def step_state(self, step: Step) -> StepState:
        if step.kind is StepKind.TRIALS:
            return self._trials_state(step)
        done = self.score_of(step) if step.kind is StepKind.EVALUATE else self.decision_of(step)
        if done is not None:
            return StepState.DONE
        return StepState.CANCELLED if self.cancelled else StepState.WAITING

    def _trials_state(self, step: Step) -> StepState:
        held = [self.calls.get(self.call_for(step, seed).key) for seed in self.workflow.cohort.seeds]
        results = [call.result for call in held if call is not None and call.result is not None and not call.late]
        if len(results) == len(held):
            failed = any(result.outcome is Outcome.FAILED for result in results)
            return StepState.FAILED if failed else StepState.DONE
        if self.cancelled:
            return StepState.CANCELLED
        if any(call is not None and call.doubt is not None and call.result is None for call in held):
            return StepState.IN_DOUBT
        if self.denied is not None:
            return StepState.NOT_APPROVED
        return StepState.RUNNING if any(held) else StepState.WAITING

    @property
    def decide_step(self) -> Step:
        return next(step for step in self.workflow.steps if step.kind is StepKind.DECIDE)

    @property
    def finished(self) -> bool:
        return self.cancelled or self.step_state(self.decide_step) is StepState.DONE

    @property
    def committed_microusd(self) -> int:
        """What was charged, and the full price of each call whose charge is not known."""
        total = 0
        for call in self.calls.values():
            charge = None if call.result is None else call.result.charge_microusd
            total += self.price_microusd if charge is None else charge
        return total


def _opened(body: Mapping[str, object]) -> RunState:
    fields = Fields(body, "opened")
    source = fields.value("workflow")
    if type(source) is not str:
        raise ResearchRefused(ResearchCode.JOURNAL_CORRUPT, Stage.JOURNAL, "the run has no workflow")
    workflow = decode_workflow(source.encode())
    found = RunState(workflow, fields.text("provider"), fields.choice("origin", Origin),
                     fields.whole("price_microusd", 0, 10**9), workflow.evaluator)
    fields.done()
    return found


def _control(state: RunState, entry: Entry) -> None:
    fields = Fields(entry.body, "control")
    state.controls = fields.whole("number", state.controls + 1, state.controls + 1)
    match fields.choice("action", Control):
        case Control.PAUSE:
            state.paused = True
        case Control.RESUME:
            state.paused = False
        case Control.CANCEL:
            state.cancelled = True
        case Control.RETRY:
            step = fields.name("step")
            state.attempts[step] = state.attempts.get(step, 1) + 1
        case Control.APPROVE:
            state.approved_microusd = fields.whole("microusd", 0, 10**10)
            state.denied = None
        case Control.EVALUATOR:
            state.evaluator = evaluator_choice(fields.value("evaluator"))
        case Control.SELECT:
            state.selected[fields.name("view")] = fields.optional("row", fields.text)
    fields.done()


def _decided(body: Mapping[str, object]) -> Decision:
    fields = Fields(body, "decision")
    found = Decision(fields.choice("verdict", Verdicts), fields.name("metric"), fields.choice("reason", Reason),
                     fields.digest("evaluator"), fields.digest("cohort"), fields.rows("receipts", _receipt, low=1, high=24))
    fields.done()
    return found


def _receipt(raw: object, where: str) -> str:
    return Fields({"receipt": raw}, where).digest("receipt")


def _held(state: RunState, key: str) -> Call:
    if key not in state.calls:
        raise ResearchRefused(ResearchCode.JOURNAL_CORRUPT, Stage.JOURNAL, "a result has no call before it")
    return state.calls[key]


def fold(entries: tuple[Entry, ...]) -> RunState:
    if not entries:
        raise ResearchRefused(ResearchCode.RUN_MISSING, Stage.JOURNAL, "there is no such run in this session")
    if entries[0].kind is not EntryKind.OPENED:
        raise ResearchRefused(ResearchCode.JOURNAL_CORRUPT, Stage.JOURNAL, "the run does not start with its workflow")
    state = _opened(entries[0].body)
    for entry in entries[1:]:
        body = Fields(entry.body, entry.kind.value)
        match entry.kind:
            case EntryKind.OPENED:
                raise ResearchRefused(ResearchCode.JOURNAL_CORRUPT, Stage.JOURNAL, "the run was opened twice")
            case EntryKind.CALL_INTENDED:
                key = body.digest("key")
                state.calls[key] = Call(key, body.text("owner"), entry.at)
            case EntryKind.CALL_IN_DOUBT:
                held = _held(state, body.digest("key"))
                state.calls[held.key] = Call(held.key, held.owner, entry.at, body.text("detail"), held.result, held.late)
            case EntryKind.CALL_SETTLED:
                held = _held(state, body.digest("key"))
                state.calls[held.key] = Call(held.key, held.owner, entry.at, None, decode_result(body.value("result")),
                                             state.cancelled)
            case EntryKind.SPEND_DENIED:
                state.denied = Denied(body.choice("code", ResearchCode), body.whole("needed_microusd", 0, 10**12),
                                      body.whole("allowed_microusd", 0, 10**12), body.whole("controls", 0, 10**6))
            case EntryKind.SCORED:
                found = decode_score(entry.body)
                state.scores[(found.step, found.evaluator)] = found
            case EntryKind.DECIDED:
                decision = _decided(entry.body)
                state.decisions[decision.evaluator] = decision
            case EntryKind.CONTROL:
                _control(state, entry)
        state.cursor, state.last_at = entry.seq, entry.at
    state.cursor, state.last_at = entries[-1].seq, entries[-1].at
    return state
