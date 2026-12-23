"""A fresh trial of a published result: approved once, started once, stopped on request, compared at the end.

An opened package holds its trials under ``trials/<number>``. The first start of a number is the
trial; every later start of it returns that record. ``run_fresh_discovery`` runs and records the
attempt itself.
"""

from __future__ import annotations

import fcntl
import json
import math
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from .synth_econ_package import atomic_write_mode, mkdir_private
from .synth_econ_project import EconError, digest, encode
from .synth_econ_reproduce import (
    ComputeAuthorization,
    LaunchPreflightDiff,
    PinnedPublicWorkspace,
    run_fresh_discovery,
)

__all__ = [
    "Ending", "Incomparable", "Launcher", "Measure", "ProgramResult", "TrialOutcome", "TrialPlan", "TrialRecord",
    "TrialRefusal", "TrialRefused", "TrialResult", "TrialState", "find", "plan_trial", "published_measure", "start",
    "stop",
]

SCHEMA = "synth.econ.fresh-trial.v1"
_START, _RESULT, _STOP, _LOCK = "start.json", "result.json", "stop", "trial.lock"
_RECORD_SECONDS = 5.0


class TrialRefusal(StrEnum):
    PREFLIGHT_BLOCKED = "trial_preflight_blocked"
    APPROVAL_REQUIRED = "trial_approval_required"
    APPROVAL_STALE = "trial_approval_stale"
    NOT_STARTED = "trial_not_started"
    NOT_RUNNING = "trial_not_running"
    RECORD_INVALID = "trial_record_invalid"


class TrialRefused(EconError):
    """Nothing was started and nothing was changed."""

    def __init__(self, code: TrialRefusal, words: str) -> None:
        super().__init__(words)
        self.code = code


class TrialState(StrEnum):
    RUNNING = "running"
    ENDED = "ended"
    INTERRUPTED = "interrupted"  # its process ended before it wrote a result


class TrialOutcome(StrEnum):
    REPRODUCED = "reproduced"
    NOT_REPRODUCED = "not_reproduced"
    NOT_COMPARABLE = "not_comparable"


class Incomparable(StrEnum):
    """Why two numbers cannot be compared."""

    NO_PUBLISHED_NUMBER = "no_published_number"
    NO_NEW_NUMBER = "no_new_number"
    OTHER_MEASURE = "other_measure"
    FAILED = "trial_failed"
    STOPPED = "trial_stopped"
    TIME_LIMIT = "trial_time_limit"


class Ending(StrEnum):
    FINISHED = "finished"
    FAILED = "failed"
    STOPPED = "stopped"
    TIME_LIMIT = "time_limit"


_CUT_SHORT = {
    Ending.FAILED: Incomparable.FAILED,
    Ending.STOPPED: Incomparable.STOPPED,
    Ending.TIME_LIMIT: Incomparable.TIME_LIMIT,
}


@dataclass(frozen=True, slots=True)
class Measure:
    """One number and what it measures. ``tolerance`` is how far a new number may be from a published one."""

    name: str
    value: float
    tolerance: float = 0.0

    @classmethod
    def decode(cls, raw: object, where: str) -> Measure:
        if not isinstance(raw, Mapping) or not {"name", "value"} <= set(raw) <= {"name", "value", "tolerance"}:
            raise TrialRefused(TrialRefusal.RECORD_INVALID, f"{where}: a measure has a name and a value")
        name, value, tolerance = raw["name"], raw["value"], raw.get("tolerance", 0.0)
        numbers = [number for number in (value, tolerance) if type(number) in (int, float) and math.isfinite(number)]
        if not isinstance(name, str) or not name.strip() or len(numbers) != 2 or tolerance < 0:
            raise TrialRefused(TrialRefusal.RECORD_INVALID, f"{where}: the measure is not a finite number")
        return cls(name.strip(), float(value), float(tolerance))


@dataclass(frozen=True, slots=True)
class ProgramResult:
    """How the program of a trial ended, and the number it gave when it gave one."""

    ending: Ending
    measure: Measure | None = None
    cost_usd: float | None = None
    detail: str = ""


class Launcher(Protocol):
    """What runs a trial. ``stop`` answers True once somebody asked the trial to stop."""

    @property
    def facts(self) -> Mapping[str, object]: ...

    def launch(self, sandbox: Path, stop: Callable[[], bool]) -> ProgramResult: ...


@dataclass(frozen=True, slots=True)
class TrialPlan:
    """Everything the person sees before the start. ``approval`` is the digest of exactly that."""

    number: int
    problem: str
    version: str
    preflight: LaunchPreflightDiff
    launcher: Mapping[str, object]
    writes: str
    published: Measure | None

    def shown(self) -> dict[str, object]:
        preflight = self.preflight.to_dict()
        del preflight["computed_at"]
        return {
            "schema": SCHEMA, "trial": self.number, "problem_id": self.problem, "version": self.version,
            "preflight": preflight, "launcher": dict(self.launcher), "writes": self.writes,
            "published": None if self.published is None else asdict(self.published),
        }

    @property
    def approval(self) -> str:
        return digest(encode(self.shown()))


@dataclass(frozen=True, slots=True)
class TrialResult:
    outcome: TrialOutcome
    reason: Incomparable | None
    published: Measure | None
    new: Measure | None
    cost_usd: float | None
    attempt_id: str
    seconds: float
    detail: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TrialRecord:
    number: int
    state: TrialState
    approval: str
    approved_by: str
    started_at: str
    plan: Mapping[str, object]
    result: TrialResult | None

    def to_dict(self) -> dict[str, object]:
        return {
            "trial": self.number, "state": self.state.value, "approval": self.approval,
            "approved_by": self.approved_by, "started_at": self.started_at, "plan": dict(self.plan),
            "result": None if self.result is None else self.result.to_dict(),
        }


def published_measure(workspace: PinnedPublicWorkspace) -> Measure | None:
    """The number the package's recipe says a trial has to reach. The manifest digest binds it."""
    for name in ("recipe.json", "experiment.json"):
        if name in workspace.artifact_digests:
            raw = json.loads(workspace.read_artifact(name))
            break
    else:
        manifest = workspace.package.archive_manifest or {}
        raw = manifest.get("recipe") or manifest.get("experiment")
    if not isinstance(raw, Mapping) or raw.get("measure") is None:
        return None
    return Measure.decode(raw["measure"], "recipe")


def _folder(workspace: PinnedPublicWorkspace, number: int) -> Path:
    if type(number) is not int or not 1 <= number <= 9999:
        raise TrialRefused(TrialRefusal.NOT_STARTED, "A trial number is from 1 to 9999")
    return workspace.root / "trials" / f"{number:04d}"


def plan_trial(
    workspace: PinnedPublicWorkspace, number: int, preflight: LaunchPreflightDiff, launcher: Launcher
) -> TrialPlan:
    package = workspace.package
    _folder(workspace, number)
    return TrialPlan(
        number, package.problem_id, package.version, preflight, launcher.facts,
        str(workspace.root / "attempts"), published_measure(workspace),
    )


def compare(published: Measure | None, found: ProgramResult) -> tuple[TrialOutcome, Incomparable | None]:
    """The outcome of a trial. Only two numbers of the same measure are compared."""
    if (cut := _CUT_SHORT.get(found.ending)) is not None:
        return TrialOutcome.NOT_COMPARABLE, cut
    if published is None:
        return TrialOutcome.NOT_COMPARABLE, Incomparable.NO_PUBLISHED_NUMBER
    if found.measure is None:
        return TrialOutcome.NOT_COMPARABLE, Incomparable.NO_NEW_NUMBER
    if found.measure.name != published.name:
        return TrialOutcome.NOT_COMPARABLE, Incomparable.OTHER_MEASURE
    near = abs(found.measure.value - published.value) <= published.tolerance
    return (TrialOutcome.REPRODUCED if near else TrialOutcome.NOT_REPRODUCED), None


def _measure(raw: object, where: str) -> Measure | None:
    return None if raw is None else Measure.decode(raw, where)


def _read(path: Path) -> dict[str, object] | None:
    if not path.is_file():
        return None
    raw = json.loads(path.read_bytes())
    if not isinstance(raw, dict) or raw.pop("schema", None) != SCHEMA:
        raise TrialRefused(TrialRefusal.RECORD_INVALID, f"{path.name} of the trial is damaged")
    return raw


@contextmanager
def _locked(path: Path) -> Iterator[bool]:
    """Hold PATH, or answer False when another process does. The hold ends with the process."""
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def find(workspace: PinnedPublicWorkspace, number: int) -> TrialRecord | None:
    """The trial with this number as it is now, or None when it was never started."""
    folder = _folder(workspace, number)
    started = _read(folder / _START)
    if started is None:
        return None
    try:
        begun = (str(started["approval"]), str(started["approved_by"]), str(started["started_at"]))
        plan = started["plan"]
        if not isinstance(plan, Mapping):
            raise TypeError("plan")
        # Free of its lock, a trial has ended: its result is written before the lock is let go.
        with _locked(folder / _LOCK) as free:
            ended = _read(folder / _RESULT)
        if ended is None:
            state = TrialState.INTERRUPTED if free else TrialState.RUNNING
            return TrialRecord(number, state, *begun, plan, None)
        result = TrialResult(
            TrialOutcome(str(ended["outcome"])),
            None if ended["reason"] is None else Incomparable(str(ended["reason"])),
            _measure(ended["published"], _RESULT), _measure(ended["new"], _RESULT),
            None if ended["cost_usd"] is None else float(str(ended["cost_usd"])),
            str(ended["attempt_id"]), float(str(ended["seconds"])), str(ended["detail"]),
        )
    except (KeyError, TypeError, ValueError) as error:
        if isinstance(error, TrialRefused):
            raise
        raise TrialRefused(TrialRefusal.RECORD_INVALID, f"The record of trial {number} is damaged") from error
    return TrialRecord(number, TrialState.ENDED, *begun, plan, result)


def _write(path: Path, body: Mapping[str, object]) -> None:
    atomic_write_mode(path, encode({"schema": SCHEMA, **body}), mode=0o600)


def start(
    workspace: PinnedPublicWorkspace, plan: TrialPlan, launcher: Launcher, *, approval: str | None, approved_by: str
) -> TrialRecord:
    """Run PLAN once. A number that was started before gives its own record back and starts nothing."""
    if (seen := find(workspace, plan.number)) is not None:
        return seen
    if not plan.preflight.can_launch:
        raise TrialRefused(TrialRefusal.PREFLIGHT_BLOCKED, "; ".join(plan.preflight.blocking_reasons))
    if approval is None:
        raise TrialRefused(TrialRefusal.APPROVAL_REQUIRED, "This trial is not approved")
    if approval != plan.approval:
        raise TrialRefused(TrialRefusal.APPROVAL_STALE, "The trial changed since it was approved")
    recipe = workspace.recipe
    authorization = ComputeAuthorization(
        approved_by, plan.preflight.max_cost_usd, recipe.model_snapshot, recipe.recipe_sha256,
    )
    authorization.validate_for(plan.preflight, recipe)
    folder = _folder(workspace, plan.number)
    mkdir_private(folder)
    # Two starts at the same moment: one gets the lock, and the other finds its record.
    with _locked(folder / _LOCK) as mine:
        if mine and not (folder / _START).exists():
            _write(folder / _START, {
                "approval": plan.approval, "approved_by": authorization.authorized_by,
                "started_at": authorization.approved_at, "plan": plan.shown(),
            })
            _run(workspace, plan, launcher, authorization, folder)
    return _recorded(workspace, plan.number)


def _recorded(workspace: PinnedPublicWorkspace, number: int) -> TrialRecord:
    """The record of a trial that has a start. Its first writer may be a moment behind."""
    until = time.monotonic() + _RECORD_SECONDS
    while (seen := find(workspace, number)) is None:
        if time.monotonic() > until:
            raise TrialRefused(TrialRefusal.RECORD_INVALID, f"Trial {number} has no record")
        time.sleep(0.02)
    return seen


def _run(
    workspace: PinnedPublicWorkspace, plan: TrialPlan, launcher: Launcher, authorization: ComputeAuthorization,
    folder: Path,
) -> None:
    ended: list[ProgramResult] = []

    def runner(sandbox: Path) -> dict[str, object]:
        try:
            found = launcher.launch(sandbox, (folder / _STOP).exists)
        except (OSError, EconError) as error:
            found = ProgramResult(Ending.FAILED, detail=str(error))
        ended.append(found)
        said: dict[str, object] = {
            "succeeded": found.ending is Ending.FINISHED, "summary": found.detail or found.ending.value,
            "error": None if found.ending is Ending.FINISHED else f"{found.ending.value}: {found.detail}",
            "output": None if found.measure is None else asdict(found.measure),
        }
        # Without a report the attempt keeps the recipe's estimate, as every other attempt does.
        return said if found.cost_usd is None else said | {"cost_usd": found.cost_usd}

    attempt = run_fresh_discovery(
        workspace, authorization=authorization, preflight=plan.preflight, runner_fn=runner,
    )
    found = ended[0] if ended else ProgramResult(Ending.FAILED, detail=attempt.error or "")
    outcome, reason = compare(plan.published, found)
    _write(folder / _RESULT, TrialResult(
        outcome, reason, plan.published, found.measure, found.cost_usd, attempt.attempt_id,
        round(attempt.duration_ms / 1000, 3), found.detail,
    ).to_dict())


def stop(workspace: PinnedPublicWorkspace, number: int) -> TrialRecord:
    """Ask a running trial to stop. It ends its program and writes its own result."""
    seen = find(workspace, number)
    if seen is None:
        raise TrialRefused(TrialRefusal.NOT_STARTED, f"Trial {number} was never started")
    if seen.state is not TrialState.RUNNING:
        raise TrialRefused(TrialRefusal.NOT_RUNNING, f"Trial {number} is not running")
    (_folder(workspace, number) / _STOP).touch(mode=0o600)
    return seen
