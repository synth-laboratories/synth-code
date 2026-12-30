"""Run `/skills` off the UI thread: a pending row now, the overlay or a typed row later (SYN-6442).

`rex skill setup` may run for `REX_TIMEOUT_S`; the loop keeps drawing meanwhile. A skill
refusal (`RexRefusal`, `RexTimedOut`, an unknown skill) is part of the job's answer, so it
lands as a status row and never re-raises on the loop.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

from .commands import Overlay, Skills, StatusRow
from .edition import EditionUnavailable
from .ui_worker import PENDING, CallKind, Done, UiJob, UiWorker

__all__ = ["PENDING_ROW", "SkillsInFlight", "SkillsJob"]

PENDING_ROW = "Running /skills…"


class SkillsInFlight(ValueError):
    """Typed refusal (a `ValueError`, so the composer keeps the draft): one `/skills` at a time."""

    def __init__(self) -> None:
        super().__init__("/skills is already running")


@dataclass(frozen=True, slots=True)
class SkillRefused:
    """The skill operation's own typed refusal, carried as the job's value."""

    error: ValueError | EditionUnavailable

    def __str__(self) -> str:
        return f"/skills · {self.error}"


def skill_list(names: list[str]) -> str:
    """The guides the agent reads, then those written for the person."""
    from .skills import OPERATOR_MARK

    owner = [name.removesuffix(OPERATOR_MARK).strip() for name in names if name.endswith(OPERATOR_MARK)]
    agent = [name for name in names if not name.endswith(OPERATOR_MARK)]
    groups = (("The agent uses", agent), ("For you", owner))
    return "\n\n".join(
        "\n".join([f"{head} · {len(rows)}", *(f"  {row}" for row in rows)]) for head, rows in groups if rows
    ) or "No skills"


def _run(operator: Callable[..., object], client, workspace, text: str, operation: str):
    try:
        answer = str(operator(client, workspace, text, operation))
        verb = [*text.split(), "list"][1]
        # The operator answers a listing as JSON for scripts; the terminal shows it to a person.
        return skill_list(json.loads(answer)) if verb in ("list", "search") else answer
    # RexRefusal and RexTimedOut are ValueErrors, like every skills refusal; the edition
    # gate is the one other typed refusal `skills.action` raises.
    except (ValueError, EditionUnavailable) as refusal:
        return SkillRefused(refusal)


class SkillsJob:
    def __init__(self) -> None:
        self._job: UiJob[str | SkillRefused] | None = None

    def request(self, worker: UiWorker, operator, client, workspace, result: Skills, operation: str) -> str:
        if self._job is not None:
            raise SkillsInFlight()
        self._job = worker.submit(CallKind.SUBPROCESS, _run, operator, client, workspace, result.text, operation)
        return PENDING_ROW

    def drain(self) -> Overlay | StatusRow | None:
        if self._job is None:
            return None
        outcome = self._job.outcome()
        if outcome is PENDING:
            return None
        self._job = None
        if isinstance(outcome, Done):
            value = outcome.value
            return StatusRow(str(value)) if isinstance(value, SkillRefused) else Overlay(value)
        return StatusRow(f"/skills · {outcome}")
