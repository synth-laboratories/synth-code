"""The cases a comparison still lacks, as text for the composer (SUB-250).

Nothing here sends or runs anything: the person sends the filled draft, or not.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

__all__ = ("Retest", "Run")


@dataclass(frozen=True, slots=True, order=True)
class Run:
    """One case and seed that a policy has no score for."""

    policy: str
    case: str
    seed: int


@dataclass(frozen=True, slots=True)
class Retest:
    baseline: str
    candidate: str
    split: str
    runs: tuple[Run, ...]

    @classmethod
    def of(cls, comparison: Mapping) -> Retest | None:
        """`None` when every case has both scores, so that running a case again settles nothing."""
        if comparison["state"] == "matched":
            return None
        baseline, candidate, unscored = comparison["baseline"], comparison["candidate"], comparison["unscored"]
        lacking = {baseline: [*comparison["extra"], *unscored["baseline"]],
                   candidate: [*comparison["missing"], *unscored["candidate"]]}
        # One name on both sides is another fault: its cases say nothing about which policy to run.
        if len(lacking) != 2:
            return None
        runs = tuple(sorted(Run(policy, case, seed) for policy, rows in lacking.items() for case, seed in rows))
        return cls(baseline, candidate, comparison["split"], runs) if runs else None

    @property
    def label(self) -> str:
        """The name of the action, and the line the terminal shows after it."""
        return f"Retest · {len(self.runs)} {'case' if len(self.runs) == 1 else 'cases'}"

    @property
    def text(self) -> str:
        head = f"Run only these cases, then compare {self.baseline} with {self.candidate} on {self.split} again."
        return "\n".join([head, *(f"- {policy} · {case} · {seeds}" for policy, case, seeds in _grouped(self.runs))])

    def wire(self) -> dict[str, str]:
        return {"text": self.text, "status": self.label}


def _grouped(runs: Iterable[Run]) -> list[tuple[str, str, str]]:
    seeds: dict[tuple[str, str], list[int]] = {}
    for run in runs:
        seeds.setdefault((run.policy, run.case), []).append(run.seed)
    return [(policy, case, f"{'seed' if len(found) == 1 else 'seeds'} {', '.join(map(str, found))}")
            for (policy, case), found in seeds.items()]
