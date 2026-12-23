"""Run daemon and subprocess round-trips off the UI thread; drain typed outcomes on the loop.

The terminal loop submits a callable and polls `UiJob.outcome()` once per frame. The
outcome is `PENDING`, `Done(value)` or `Failed(fault, cause)`; the fault is a closed enum,
so callers never compare error text. Mirrors `ComposerDelivery`: the submitter is injected
(the loop passes its waking `submit`), so a finished call wakes the loop and tests hand in
resolved futures without threads.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from enum import Enum, StrEnum
from typing import Final, Generic, TypeVar

from .client import Rejected
from .fault_words import CONNECTION_LOST, NOT_READABLE, why
from .limits import LIMITS
from .transport import CommandCapacity

__all__ = [
    "MAX_IN_FLIGHT",
    "PENDING",
    "CallKind",
    "Done",
    "Failed",
    "Fault",
    "Pending",
    "UiJob",
    "UiWorker",
    "WorkerBusy",
]

T = TypeVar("T")

# Owner actions that can be in flight at once (cancel, one approval, copy, a picker, a
# skill setup). A 20 s `rex` subprocess must not queue Ctrl+C behind it, so the cap is a
# small count of concurrent calls, not one serial thread; past it the loop refuses typed.
MAX_IN_FLIGHT = LIMITS.ui_worker_in_flight_max


class Fault(StrEnum):
    """Why an off-thread call failed."""

    TIMEOUT = "timeout"  # the call or its subprocess ran past its deadline
    REFUSED = "refused"  # the daemon answered with a typed refusal
    UNREACHABLE = "unreachable"  # the daemon connection failed or dropped
    SUBPROCESS = "subprocess"  # a local helper process could not run or exited non-zero
    # The daemon exchange broke the wire contract: a malformed reply or frame, or a request
    # the transport would not send. A daemon `ValueError`, e.g. from `/new`'s fresh client.
    PROTOCOL = "protocol"


_FAULT_WORDS: Final = {
    Fault.TIMEOUT: "no answer in time",
    Fault.REFUSED: "refused",
    Fault.UNREACHABLE: CONNECTION_LOST,
    Fault.SUBPROCESS: "the program failed",
    Fault.PROTOCOL: NOT_READABLE,
}


class CallKind(Enum):
    """What the submitted callable talks to; it decides what an `OSError` means."""

    DAEMON = "daemon"
    SUBPROCESS = "subprocess"


class Pending(Enum):
    """The call has not finished yet."""

    PENDING = "pending"


PENDING = Pending.PENDING


@dataclass(frozen=True, slots=True)
class Done(Generic[T]):
    value: T


@dataclass(frozen=True, slots=True)
class Failed:
    fault: Fault
    cause: BaseException

    def __str__(self) -> str:
        return why(self.cause) or _FAULT_WORDS[self.fault]


class WorkerBusy(ValueError):
    """Typed refusal (a `ValueError`, like `PendingLimitReached`, so the composer reports it): `MAX_IN_FLIGHT` calls are already running."""

    def __init__(self, limit: int):
        super().__init__(f"Busy · {limit} requests already in flight")
        self.limit = limit


def classify(error: BaseException, kind: CallKind) -> Fault | None:
    """Map a worker exception to its fault; `None` means a defect the caller must see."""
    # Order matters: TimeoutExpired is a SubprocessError, TimeoutError is an OSError.
    if isinstance(error, (subprocess.TimeoutExpired, TimeoutError)):
        return Fault.TIMEOUT
    if isinstance(error, (Rejected, CommandCapacity)):
        return Fault.REFUSED
    if isinstance(error, subprocess.SubprocessError):
        return Fault.SUBPROCESS
    if isinstance(error, OSError):
        return Fault.SUBPROCESS if kind is CallKind.SUBPROCESS else Fault.UNREACHABLE
    if isinstance(error, ValueError) and kind is CallKind.DAEMON:
        return Fault.PROTOCOL
    return None


@dataclass(slots=True)
class UiJob(Generic[T]):
    future: Future
    kind: CallKind

    def outcome(self) -> Pending | Done[T] | Failed:
        """Poll on the loop. An unclassified exception re-raises here: it is a defect."""
        if not self.future.done():
            return PENDING
        error = self.future.exception()
        if error is None:
            return Done(self.future.result())
        fault = classify(error, self.kind)
        if fault is None:
            raise error
        return Failed(fault, error)


class UiWorker:
    """Bounded off-thread calls for owner actions."""

    def __init__(self, submit: Callable[..., Future], *, limit: int = MAX_IN_FLIGHT):
        self._submit = submit
        self._limit = limit
        self._jobs: list[UiJob] = []

    def submit(self, kind: CallKind, fn: Callable[..., T], *args, **kwargs) -> UiJob[T]:
        self._jobs = [job for job in self._jobs if not job.future.done()]
        if len(self._jobs) >= self._limit:
            raise WorkerBusy(self._limit)
        job = UiJob(self._submit(fn, *args, **kwargs), kind)
        self._jobs.append(job)
        return job
