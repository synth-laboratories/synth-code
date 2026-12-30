"""Open `/new`, `/resume RUN` and `/fork` off the UI thread; drain a typed switch or refusal (SYN-6442).

The loop shows the pending row the moment Enter lands, the worker reads the daemon's run
list and creates the run, and `drain` hands back either the run to switch to or one status
line. A refusal or an unreachable daemon leaves the current run attached.
"""

from __future__ import annotations

from dataclasses import dataclass

from .commands import OpenRun, RunOpening, RunRefused, SwitchRun
from .terminal_commands import switch_run
from .ui_worker import PENDING, CallKind, Done, UiJob, UiWorker

__all__ = ["PENDING_ROW", "RunSwitch", "SwitchInFlight"]

PENDING_ROW = {RunOpening.NEW: "Creating run…", RunOpening.RESUME: "Resuming…", RunOpening.FORK: "Forking…"}


class SwitchInFlight(ValueError):
    """Typed refusal (a `ValueError`, so the composer keeps the draft): a switch is already opening."""

    def __init__(self, run: str):
        super().__init__(f"Already opening {run}")
        self.run = run


@dataclass(slots=True)
class _Opening:
    request: OpenRun
    job: UiJob[SwitchRun | RunRefused]


class RunSwitch:
    """At most one run opening in flight; the loop drains it once per frame."""

    def __init__(self) -> None:
        self._opening: _Opening | None = None

    @property
    def pending(self) -> bool:
        return self._opening is not None

    def request(self, worker: UiWorker, client, client_type, request: OpenRun) -> str:
        """Submit the opening and return its pending row; a second request refuses typed."""
        if self._opening is not None:
            raise SwitchInFlight(self._opening.request.run)
        job = worker.submit(CallKind.DAEMON, switch_run, request, client, client_type)
        self._opening = _Opening(request, job)
        return PENDING_ROW[request.opening]

    def drain(self) -> SwitchRun | str | None:
        """`None` while pending or idle; the run to switch to; or the status row for a refusal."""
        if self._opening is None:
            return None
        outcome = self._opening.job.outcome()
        if outcome is PENDING:
            return None
        request, self._opening = self._opening.request, None
        if isinstance(outcome, Done):
            return outcome.value if isinstance(outcome.value, SwitchRun) else str(outcome.value)
        return f"Open run {request.run} · {outcome}"
