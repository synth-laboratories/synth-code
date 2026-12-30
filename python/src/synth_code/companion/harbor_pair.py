"""Two finished Harbor jobs as one comparison that the panels can show.

The owner names two job folders of the project. Their receipts are read, and one
``comparison.json`` is written into the candidate's folder. Nothing is launched, and no text of a
trial is copied. A task counts as the same only when Harbor's checksum of it is the same.
"""

from __future__ import annotations

import os
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Annotated, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import evidence
from .pairing import Id, Sha
from .storage import Closed, Local, canonical, decode, digest, key, read, replace

if TYPE_CHECKING:
    from synth_code_plugins.hillclimb.comparison import Measurement, Pair

__all__ = ["Jobs", "document", "register"]

FILENAME = "comparison.json"


class Jobs(Closed):
    baseline: Annotated[str, Field(min_length=1, max_length=512)]
    candidate: Annotated[str, Field(min_length=1, max_length=512)]
    # Tasks that may not get worse. None is every task of the baseline.
    protected: list[Id] | None = Field(default=None, min_length=1, max_length=64)
    share: bool = False


class _Receipt(BaseModel):
    """Harbor's receipts have many more fields. These are the ones a comparison rests on."""

    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)


class _Job(_Receipt):
    id: Id
    finished_at: str | None
    n_total_trials: Annotated[int, Field(ge=1)]


class _Config(_Receipt):
    agent: dict[str, object]
    job_id: Id


class _Verified(_Receipt):
    rewards: dict[str, float] | None


class _Trial(_Receipt):
    task_name: Id
    task_checksum: Sha
    config: _Config
    verifier_result: _Verified | None

    @property
    def score(self) -> float | None:
        rewards = None if self.verifier_result is None else self.verifier_result.rewards
        return None if rewards is None else rewards.get("reward")


R = TypeVar("R", bound=_Receipt)


def _receipt(local: Local, path: PurePosixPath, kind: type[R]) -> R:
    from synth_code_plugins.hillclimb.local_index import snapshot

    data, _ = snapshot(local.workspace, str(path))
    try:
        return kind.model_validate(decode(data))
    except ValidationError as error:
        raise ValueError("harbor_receipt_invalid") from error


def _measured(local: Local, folder: str) -> tuple[Measurement, str]:
    """One job's scores by task, and the digest of the receipts they come from."""
    from synth_code_plugins.hillclimb.comparison import Case, Measurement

    place = PurePosixPath(folder)
    job = _receipt(local, place / "result.json", _Job)
    if job.finished_at is None:
        raise ValueError("harbor_job_unfinished")
    with os.scandir(local.workspace / place) as entries:
        names = sorted(entry.name for entry in entries if entry.is_dir(follow_symlinks=False)
                       and (local.workspace / place / entry.name / "result.json").exists())
    trials = [_receipt(local, place / name / "result.json", _Trial) for name in names]
    if len(trials) != job.n_total_trials:
        raise ValueError("harbor_trials_missing")
    if any(trial.config.job_id != job.id for trial in trials):
        raise ValueError("harbor_trial_of_another_job")
    if len({trial.task_name for trial in trials}) != len(trials):
        raise ValueError("harbor_repeated_attempts")
    agents = {key(trial.config.agent) for trial in trials}
    if len(agents) != 1:
        raise ValueError("harbor_agents_differ")
    # Harbor's checksum covers the task's instruction and its tests together.
    tasks = key(sorted((trial.task_name, trial.task_checksum) for trial in trials))
    measured = Measurement(
        candidate=job.id, policy_sha256=agents.pop(), input_sha256=tasks, evaluator_sha256=tasks, split="harbor",
        rows=[Case(case=trial.task_name, seed=0, score=trial.score) for trial in trials])
    return measured, key([job.model_dump(), *(trial.model_dump() for trial in trials)])


def document(local: Local, jobs: Jobs) -> Pair:
    from synth_code_plugins.hillclimb.comparison import Pair

    (baseline, before), (candidate, after) = _measured(local, jobs.baseline), _measured(local, jobs.candidate)
    return Pair(producer=candidate.candidate, request_sha256=digest(f"{before}{after}".encode()), baseline=baseline,
                candidate=candidate, protected=jobs.protected or [row.case for row in baseline.rows])


def register(local: Local, jobs: Jobs) -> dict[str, object]:
    """Write the comparison beside the candidate's receipts, or refuse to change one that is there."""
    written = canonical(document(local, jobs).model_dump(mode="json"))
    path = PurePosixPath(jobs.candidate) / FILENAME
    before = read(local.workspace / path)
    if before not in (None, written):
        raise ValueError("comparison_exists")
    replace(local.workspace / path, before, written)
    return evidence.register_pair(local, str(path), share=jobs.share)
