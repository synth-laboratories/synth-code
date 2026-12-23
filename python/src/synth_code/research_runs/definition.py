"""`synth.research-workflow.v1`: the file that says which trials to run, how to score them, and what to keep.

It names the metrics, so nothing in this package knows what a trial measures.
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from graphlib import CycleError, TopologicalSorter

from .errors import ResearchCode, ResearchRefused, Stage
from .fields import NAME, Fields, digest

__all__ = (
    "MAX_WORKFLOW_BYTES", "SCHEMA", "STEPS_VIEW", "Arm", "Cohort", "EvaluatorChoice", "Limits", "Metric", "Step", "StepKind", "View",
    "Workflow", "decode_workflow", "evaluator_choice",
)

SCHEMA = "synth.research-workflow.v1"
# Every run has this view of its steps, so a workflow cannot name another view like it.
STEPS_VIEW = "steps"
# One journal fact holds at most 32 KiB, and the run keeps the whole file.
MAX_WORKFLOW_BYTES = 16 * 1024
_MAX_STEPS, _MAX_METRICS, _MAX_VIEWS, _MAX_SEEDS = 24, 12, 8, 48


class Arm(StrEnum):
    BASELINE = "baseline"
    CANDIDATE = "candidate"


class StepKind(StrEnum):
    TRIALS = "trials"
    EVALUATE = "evaluate"
    DECIDE = "decide"


# What each kind of step takes from the steps it needs.
_TAKES = {StepKind.TRIALS: None, StepKind.EVALUATE: StepKind.TRIALS, StepKind.DECIDE: StepKind.EVALUATE}


@dataclass(frozen=True, slots=True)
class Metric:
    key: str
    label: str
    unit: str
    places: int
    higher_is_better: bool


@dataclass(frozen=True, slots=True)
class Cohort:
    """Two trials can be compared only when everything here is the same for both."""

    baseline: str
    candidate: str
    seeds: tuple[int, ...]
    scoring: str
    environment: str
    step_limit: int

    def revision(self, arm: Arm) -> str:
        return self.baseline if arm is Arm.BASELINE else self.candidate

    @property
    def digest(self) -> str:
        return digest({"baseline": self.baseline, "candidate": self.candidate, "seeds": list(self.seeds),
                       "scoring": self.scoring, "environment": self.environment, "step_limit": self.step_limit})


@dataclass(frozen=True, slots=True)
class EvaluatorChoice:
    """One evaluator with its settings. Its digest marks every score that it makes."""

    id: str
    version: int
    confidence: float

    @property
    def digest(self) -> str:
        return digest(self.wire())

    def wire(self) -> dict[str, object]:
        return {"id": self.id, "version": self.version, "confidence": self.confidence}


@dataclass(frozen=True, slots=True)
class Limits:
    parallel: int
    attempts: int
    spend_microusd: int
    stall_seconds: int


@dataclass(frozen=True, slots=True)
class Step:
    id: str
    label: str
    kind: StepKind
    needs: tuple[str, ...]
    arm: Arm | None
    metric: str | None
    target: str | None


@dataclass(frozen=True, slots=True)
class View:
    id: str
    title: str
    metric: str


@dataclass(frozen=True, slots=True)
class Workflow:
    name: str
    title: str
    cohort: Cohort
    evaluator: EvaluatorChoice
    limits: Limits
    metrics: tuple[Metric, ...]
    steps: tuple[Step, ...]
    order: tuple[str, ...]
    views: tuple[View, ...]
    dataset: str | None
    dataset_sha256: str | None
    source: str

    @property
    def digest(self) -> str:
        return digest(self.source)

    def step(self, name: str) -> Step:
        for step in self.steps:
            if step.id == name:
                return step
        raise ResearchRefused(ResearchCode.STEP_UNKNOWN, Stage.VALIDATE, f"{self.name} has no step {name}")

    def metric(self, name: str) -> Metric:
        for metric in self.metrics:
            if metric.key == name:
                return metric
        raise ResearchRefused(ResearchCode.METRIC_UNKNOWN, Stage.VALIDATE, f"{self.name} has no metric {name}")


def _metric(raw: object, where: str) -> Metric:
    fields = Fields(raw, where)
    found = Metric(fields.match("key", NAME, "a metric name"), fields.text("label", most=40),
                   fields.text("unit", most=24), fields.whole("places", 0, 6), fields.flag("higher_is_better"))
    fields.done()
    return found


def _name(raw: object, where: str) -> str:
    return Fields({"name": raw}, where).name("name")


def _seed(raw: object, where: str) -> int:
    return Fields({"seed": raw}, where).whole("seed", 0, 2**53)


def _step(raw: object, where: str) -> Step:
    fields = Fields(raw, where)
    kind = fields.choice("kind", StepKind)
    found = Step(
        fields.name("id"), fields.text("label", most=60), kind,
        fields.rows("needs", _name, low=0, high=_MAX_STEPS) if fields.has("needs") else (),
        fields.choice("arm", Arm) if kind is StepKind.TRIALS else None,
        fields.name("metric") if kind is StepKind.EVALUATE else None,
        fields.name("target") if kind is StepKind.DECIDE else None,
    )
    fields.done()
    return found


def _view(raw: object, where: str) -> View:
    fields = Fields(raw, where)
    found = View(fields.name("id"), fields.text("title", most=60), fields.name("metric"))
    fields.done()
    return found


def evaluator_choice(raw: object, where: str = "evaluator") -> EvaluatorChoice:
    fields = Fields(raw, where)
    found = EvaluatorChoice(fields.match("id", NAME, "an evaluator name"), fields.whole("version", 1, 1000),
                            fields.number("confidence"))
    fields.done()
    return found


def _refuse(code: ResearchCode, detail: str) -> ResearchRefused:
    return ResearchRefused(code, Stage.VALIDATE, detail)


def _once(names: Iterable[str], what: str) -> None:
    seen: set[str] = set()
    for name in names:
        if name in seen:
            raise _refuse(ResearchCode.NAME_REPEATED, f"{what} {name} appears twice")
        seen.add(name)


def _ordered(steps: tuple[Step, ...], metrics: tuple[Metric, ...]) -> tuple[str, ...]:
    """Check every edge before anything runs, and give the order to run in."""
    known = {step.id: step for step in steps}
    names = {metric.key for metric in metrics}
    for step in steps:
        for need in step.needs:
            if need not in known:
                raise _refuse(ResearchCode.STEP_UNKNOWN, f"{step.id} needs {need}, which does not exist")
    try:
        order = tuple(TopologicalSorter({step.id: sorted(step.needs) for step in steps}).static_order())
    except CycleError as error:
        raise _refuse(ResearchCode.STEP_CYCLE, "steps wait for each other: " + " > ".join(error.args[1])) from error
    for step in steps:
        takes = _TAKES[step.kind]
        wrong = [need for need in step.needs if known[need].kind is not takes]
        if wrong or (takes is not None and not step.needs):
            wanted = "no step" if takes is None else f"{takes} steps"
            raise _refuse(ResearchCode.STEP_TYPE, f"{step.id} is a {step.kind} step and takes {wanted}")
        if step.kind is StepKind.EVALUATE:
            if sorted(str(known[need].arm) for need in step.needs) != sorted(Arm):
                raise _refuse(ResearchCode.STEP_TYPE, f"{step.id} needs one baseline and one candidate trials step")
            if step.metric not in names:
                raise _refuse(ResearchCode.METRIC_UNKNOWN, f"{step.id} scores {step.metric}, which is not a metric")
        if step.kind is StepKind.DECIDE and step.target not in step.needs:
            raise _refuse(ResearchCode.STEP_UNKNOWN, f"{step.id} targets {step.target}, which it does not need")
    if sum(step.kind is StepKind.DECIDE for step in steps) != 1:
        raise _refuse(ResearchCode.STEP_TYPE, "a workflow has exactly one decide step")
    return order


def decode_workflow(raw: bytes) -> Workflow:
    """Read and check a whole workflow. Nothing has run and nothing was spent if this refuses."""
    if len(raw) > MAX_WORKFLOW_BYTES:
        raise ResearchRefused(ResearchCode.FILE_TOO_LARGE, Stage.DECODE, f"workflow is over {MAX_WORKFLOW_BYTES} bytes")
    try:
        source = raw.decode("utf-8")
        table = tomllib.loads(source)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError) as error:
        raise ResearchRefused(ResearchCode.NOT_TOML, Stage.DECODE, f"workflow: {error}") from error
    fields = Fields(table, "workflow")
    if fields.value("schema") != SCHEMA:
        raise ResearchRefused(ResearchCode.VERSION_UNKNOWN, Stage.DECODE, f"workflow.schema is not {SCHEMA}")
    name, title = fields.name("name"), fields.text("title", most=80)
    cohort = fields.table("cohort")
    plan = Cohort(cohort.digest("baseline"), cohort.digest("candidate"),
                  cohort.rows("seeds", _seed, low=2, high=_MAX_SEEDS), cohort.digest("scoring"),
                  cohort.digest("environment"), cohort.whole("step_limit", 1, 10**7))
    cohort.done()
    if plan.baseline == plan.candidate:
        raise _refuse(ResearchCode.SAME_REVISION, "the baseline and the candidate are the same revision")
    _once(map(str, plan.seeds), "seed")
    limits = fields.table("limits")
    bounds = Limits(limits.whole("parallel", 1, 16), limits.whole("attempts", 1, 10),
                    limits.whole("spend_microusd", 0, 10**10), limits.whole("stall_seconds", 1, 86_400))
    limits.done()
    metrics = fields.rows("metrics", _metric, low=1, high=_MAX_METRICS)
    steps = fields.rows("steps", _step, low=1, high=_MAX_STEPS)
    views = fields.rows("views", _view, low=1, high=_MAX_VIEWS)
    _once((metric.key for metric in metrics), "metric")
    _once((step.id for step in steps), "step")
    _once((view.id for view in views), "view")
    order = _ordered(steps, metrics)
    for view in views:
        if view.metric not in {metric.key for metric in metrics}:
            raise _refuse(ResearchCode.METRIC_UNKNOWN, f"{view.id} shows {view.metric}, which is not a metric")
        if view.id == STEPS_VIEW:
            raise _refuse(ResearchCode.NAME_REPEATED, f"view {STEPS_VIEW} is the run's own")
    dataset = fields.optional("dataset", lambda key: fields.table(key))
    path = checksum = None
    if dataset is not None:
        path, checksum = dataset.text("file"), dataset.digest("sha256")
        dataset.done()
    evaluator = evaluator_choice(fields.value("evaluator"))
    fields.done()
    return Workflow(name, title, plan, evaluator, bounds, metrics, steps, order, views, path, checksum, source)
