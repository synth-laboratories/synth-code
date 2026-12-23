"""Carry a run forward from its record. Killing it loses nothing, and starting it again repeats nothing.

A call is written down before it is sent. After an interruption each unfinished call is looked up
at the provider: an answer is kept, a call that never arrived is sent under its first key, and a
call that nobody can account for stays in doubt while the other steps go on.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, as_completed

from .definition import Arm, Step, StepKind, Workflow, evaluator_choice
from .errors import ResearchCode, ResearchRefused, Stage
from .evaluators import BUILTIN_EVALUATORS, Evaluator, Pair, decide, score
from .fields import digest
from .journal import EntryKind, RunJournal
from .state import Control, RunState, StepState, fold
from .trials import (
    Found,
    NeverReceived,
    Outcome,
    TrialAnswerLost,
    TrialCall,
    TrialProvider,
    TrialResult,
    Unknown,
)

__all__ = ("ResearchRun",)

_TRIES = 4


class ResearchRun:
    """One run of one workflow. Any number of these can look at the same run."""

    def __init__(
        self, journal: RunJournal, *, evaluators: Mapping[str, Evaluator] = BUILTIN_EVALUATORS,
        changed: Callable[[RunState], None] | None = None,
    ) -> None:
        self._journal, self._evaluators = journal, evaluators
        self._changed = changed or (lambda _state: None)
        self._owner = secrets.token_hex(8)

    def state(self) -> RunState:
        return fold(self._journal.entries())

    def open(self, workflow: Workflow, provider: TrialProvider) -> RunState:
        """Start the run, or find it. A run never changes its workflow or its provider."""
        wanted = {"workflow": workflow.source, "provider": provider.name, "origin": provider.origin.value,
                  "price_microusd": provider.price_microusd}
        entries = self._journal.entries()
        if not entries:
            self._journal.append("opened", EntryKind.OPENED, wanted)
        elif dict(entries[0].body) != wanted:
            raise ResearchRefused(ResearchCode.RUN_CHANGED, Stage.ADMIT,
                                  "this run was started with another workflow or trial provider; use a new run name")
        return self.state()

    # -- control ---------------------------------------------------------------------------

    def _control(self, action: Control, admit: Callable[[RunState], None], **body: object) -> RunState:
        """Check, then write under the next number. Another client's change in between is seen and checked again."""
        for last in reversed(range(_TRIES)):
            state = self.state()
            admit(state)
            number = state.controls + 1
            try:
                self._journal.append(f"control-{number}", EntryKind.CONTROL,
                                     {"number": number, "action": action.value, **body})
            except ResearchRefused as refused:
                if refused.code is not ResearchCode.JOURNAL_CONFLICT or not last:
                    raise
                continue
            state = self.state()
            self._changed(state)
            return state
        raise AssertionError("the last try returns or raises")

    @staticmethod
    def _open_run(state: RunState) -> None:
        if state.cancelled:
            raise ResearchRefused(ResearchCode.RUN_CANCELLED, Stage.ADMIT, "the run was cancelled")

    def pause(self) -> RunState:
        def admit(state: RunState) -> None:
            self._open_run(state)
            if state.paused:
                raise ResearchRefused(ResearchCode.RUN_PAUSED, Stage.ADMIT, "the run is already paused")
            if state.finished:
                raise ResearchRefused(ResearchCode.RUN_FINISHED, Stage.ADMIT, "the run is finished")
        return self._control(Control.PAUSE, admit)

    def resume(self) -> RunState:
        def admit(state: RunState) -> None:
            self._open_run(state)
            if not state.paused:
                raise ResearchRefused(ResearchCode.RUN_NOT_PAUSED, Stage.ADMIT, "the run is not paused")
        return self._control(Control.RESUME, admit)

    def cancel(self) -> RunState:
        def admit(state: RunState) -> None:
            if state.finished:
                raise ResearchRefused(ResearchCode.RUN_FINISHED, Stage.ADMIT, "the run is finished")
        return self._control(Control.CANCEL, admit)

    def retry(self, name: str) -> RunState:
        """Run the failed trials of one step again. The trials that completed are kept."""
        def admit(state: RunState) -> None:
            self._open_run(state)
            step = state.workflow.step(name)
            if step.kind is not StepKind.TRIALS or state.step_state(step) is not StepState.FAILED:
                raise ResearchRefused(ResearchCode.RETRY_NOT_FAILED, Stage.ADMIT, f"{name} has no failed trial")
            if state.attempts.get(name, 1) >= state.workflow.limits.attempts:
                raise ResearchRefused(ResearchCode.LIMIT_EXCEEDED, Stage.ADMIT,
                                      f"{name} had all {state.workflow.limits.attempts} attempts")
        return self._control(Control.RETRY, admit, step=name)

    def approve(self, microusd: int) -> RunState:
        """The owner's total for the whole run. It replaces an earlier total and is never exceeded."""
        def admit(state: RunState) -> None:
            self._open_run(state)
            if microusd > state.workflow.limits.spend_microusd:
                raise ResearchRefused(ResearchCode.SPEND_LIMIT, Stage.ADMIT,
                                      f"the workflow allows {state.workflow.limits.spend_microusd} microdollars")
        return self._control(Control.APPROVE, admit, microusd=microusd)

    def use_evaluator(self, raw: Mapping[str, object]) -> RunState:
        """Judge the same trials another way. The other evaluator's scores stay and are not read."""
        choice = evaluator_choice(raw)
        found = self._evaluators.get(choice.id)
        if found is None or found.version != choice.version:
            raise ResearchRefused(ResearchCode.EVALUATOR_UNKNOWN, Stage.ADMIT,
                                  f"no evaluator {choice.id} version {choice.version} is installed")
        return self._control(Control.EVALUATOR, self._open_run, evaluator=choice.wire())

    def select(self, view: str, row: str | None) -> RunState:
        """The selected evidence belongs to the run, so every client and every reconnect shows the same."""
        def admit(state: RunState) -> None:
            shown = {item.id for item in state.workflow.views}
            if view not in shown:
                raise ResearchRefused(ResearchCode.VIEW_MISSING, Stage.VIEW, f"the run has no view {view}")
            if row is not None and row not in {f"seed-{seed}" for seed in state.workflow.cohort.seeds}:
                raise ResearchRefused(ResearchCode.ROW_MISSING, Stage.VIEW, f"{view} has no row {row}")
        return self._control(Control.SELECT, admit, view=view, row=row)

    # -- work ------------------------------------------------------------------------------

    def advance(self, provider: TrialProvider) -> RunState:
        """Do everything that can be done now, and stop at a pause, a cancel, a refusal or the end."""
        state = self.state()
        if (provider.name, provider.origin) != (state.provider, state.origin):
            raise ResearchRefused(ResearchCode.RUN_CHANGED, Stage.ADMIT, "this run used another trial provider")
        with ThreadPoolExecutor(state.workflow.limits.parallel, thread_name_prefix="research-trial") as pool:
            if not (state.paused or state.cancelled):
                state = self._reconcile(state, provider, pool)
            while not (state.paused or state.cancelled):
                batch = self._batch(state, provider)
                self._send(batch, provider, pool)
                state = self.state()
                if not batch:
                    break
        return state if state.paused or state.cancelled else self._judge(state)

    def _settle(self, key: str, result: TrialResult) -> None:
        try:
            self._journal.append(f"settled-{key[:40]}", EntryKind.CALL_SETTLED, {"key": key, "result": result.wire()})
        except ResearchRefused as refused:
            # Two clients followed one call. The first answer stands, and the score rests on that one.
            if refused.code is not ResearchCode.JOURNAL_CONFLICT:
                raise
        self._changed(self.state())

    def _doubt(self, key: str, detail: str) -> None:
        text = " ".join(detail.split())[:150] or "no answer"
        self._journal.append(f"doubt-{key[:40]}-{digest(text)[:12]}", EntryKind.CALL_IN_DOUBT,
                             {"key": key, "detail": text})
        self._changed(self.state())

    def _send(self, calls: list[TrialCall], provider: TrialProvider, pool: ThreadPoolExecutor) -> None:
        going: dict[Future[TrialResult], TrialCall] = {pool.submit(provider.run, call): call for call in calls}
        refused: ResearchRefused | None = None
        for done in as_completed(going):
            try:
                self._settle(going[done].key, done.result())
            except TrialAnswerLost as lost:
                self._doubt(going[done].key, str(lost))
            except ResearchRefused as error:
                refused = error
        if refused is not None:
            raise refused

    def _asked(self, state: RunState) -> dict[str, TrialCall]:
        """Every trial the workflow wants now, once each, whichever steps want it."""
        steps = [state.workflow.step(name) for name in state.workflow.order]
        return {call.key: call for step in steps if step.kind is StepKind.TRIALS
                for call in (state.call_for(step, seed) for seed in state.workflow.cohort.seeds)}

    def _reconcile(self, state: RunState, provider: TrialProvider, pool: ThreadPoolExecutor) -> RunState:
        asked = self._asked(state)
        again: list[TrialCall] = []
        for key, held in state.calls.items():
            if held.result is not None or key not in asked:
                continue
            match provider.lookup(asked[key]):
                case Found(result):
                    self._settle(key, result)
                case NeverReceived():
                    again.append(asked[key])
                case Unknown(detail):
                    self._doubt(key, detail)
        self._send(again, provider, pool)
        return self.state()

    def _batch(self, state: RunState, provider: TrialProvider) -> list[TrialCall]:
        """Write down the next calls before any of them is sent. Each is paid for from the approved total."""
        batch: list[TrialCall] = []
        committed, price = state.committed_microusd, provider.price_microusd
        for key, call in self._asked(state).items():
            if key in state.calls or len(batch) == state.workflow.limits.parallel:
                continue
            if price and committed + price > state.approved_microusd:
                if not batch:
                    self._deny(state, committed + price)
                break
            try:
                self._journal.append(f"call-{key[:40]}", EntryKind.CALL_INTENDED, {"key": key, "owner": self._owner})
            except ResearchRefused as refused:
                if refused.code is not ResearchCode.JOURNAL_CONFLICT:
                    raise
                continue
            committed += price
            batch.append(call)
        return batch

    def _deny(self, state: RunState, needed: int) -> None:
        code = (ResearchCode.SPEND_LIMIT if needed > state.workflow.limits.spend_microusd
                else ResearchCode.SPEND_NOT_APPROVED)
        self._journal.append(
            f"denied-{state.controls}-{needed}", EntryKind.SPEND_DENIED,
            {"code": code.value, "needed_microusd": needed, "allowed_microusd": state.approved_microusd,
             "controls": state.controls},
        )
        self._changed(self.state())

    def _judge(self, state: RunState) -> RunState:
        workflow = state.workflow
        for step in (workflow.step(name) for name in workflow.order):
            ready = all(state.step_state(workflow.step(need)).settled for need in step.needs)
            if step.kind is StepKind.TRIALS or not ready or state.step_state(step) is StepState.DONE:
                continue
            if step.kind is StepKind.EVALUATE:
                self._score(state, step)
            else:
                self._decide(state, step)
            state = self.state()
            self._changed(state)
        return state

    def _score(self, state: RunState, step: Step) -> None:
        metric = state.workflow.metric(step.metric or "")
        pairs = []
        for seed in state.workflow.cohort.seeds:
            values = [self._value(state, state.arm_step(step, arm), seed, metric.key) for arm in Arm]
            if values[0] is not None and values[1] is not None:
                pairs.append(Pair(seed, values[0], values[1]))
        found = score(
            step.id, metric, state.evaluator, self._evaluators, cohort=state.workflow.cohort.digest,
            receipts=state.receipts(step), pairs=tuple(pairs), missing=len(state.workflow.cohort.seeds) - len(pairs),
        )
        mark = digest([step.id, found.evaluator, found.receipts])[:40]
        self._journal.append(f"scored-{mark}", EntryKind.SCORED, found.wire())

    @staticmethod
    def _value(state: RunState, step: Step, seed: int, metric: str) -> float | None:
        held = state.calls.get(state.call_for(step, seed).key)
        if held is None or held.result is None or held.late or held.result.outcome is not Outcome.COMPLETED:
            return None
        return held.result.metrics.get(metric)

    def _decide(self, state: RunState, step: Step) -> None:
        scores = tuple(found for need in step.needs if (found := state.score_of(state.workflow.step(need))) is not None)
        found = decide(scores, step.target or "")
        mark = digest(found.wire())[:40]
        self._journal.append(f"decided-{mark}", EntryKind.DECIDED, found.wire())
