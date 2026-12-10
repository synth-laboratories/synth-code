"""Glyph v2 rows for one optimizer run, the shape Temper monitors read (SYN-6629).

An :class:`OptimizerRun` owns one ``synth_glyph.Writer`` incarnation under a Glyph
directory. It writes, all on the run subject unless noted:

- ``run`` once, then ``<workload>:progress`` snapshots carrying ``lifecycle`` (``running``,
  ``completed`` or ``failed``) beside the caller's own fields;
- ``measurement`` rows, each on its own subject whose ``subject_id`` names the run;
- ``<workload>:<name>`` journal rows a producer keeps beside its snapshots (``record``);
- ``finalize`` when the run ends. An exception inside the ``with`` block first writes a
  ``failed`` snapshot whose ``reason`` is the exception class, then ``finalize``.

The runtime's Glyph bridge reads ``measurement`` rows as monitor fields, ``finalize`` as
``finished`` and a ``failed`` lifecycle as ``failed``. A failed lifecycle outranks the
finalize, so a crashed run reads failed, never finished; the finalize only closes its open
measurement windows, so a crash's last measurements publish at once rather than when their
interval lapses. Nothing here names an optimizer.

Inside a script ``script_launch`` started, :meth:`OptimizerRun.launched` adopts the launch's
Glyph directory (``SYNTH_CODE_GLYPH_DIR``) and run id (``SYNTH_CODE_SCRIPT_RUN``), so the
script's rows land on the run Core's monitors follow.
"""

from __future__ import annotations

import math
import os
from collections.abc import Iterable, Mapping
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Any, Self
from uuid import UUID, uuid4, uuid5

from synth_glyph import Writer

from .limits import LIMITS

__all__ = (
    "GLYPH_DIR_ENV",
    "OUTPUT_DIR_ENV",
    "RUN_ENV",
    "LaunchedRunUnavailable",
    "Lifecycle",
    "OptimizerRun",
    "RunClosed",
    "launched_target",
    "progress_kind",
)

# The launch contract `script_launch` sets in a confined script's clean environment.
GLYPH_DIR_ENV = "SYNTH_CODE_GLYPH_DIR"
RUN_ENV = "SYNTH_CODE_SCRIPT_RUN"
OUTPUT_DIR_ENV = "SYNTH_CODE_OUTPUT_DIR"

class Lifecycle(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    CANCELLING = "cancelling"
    IN_DOUBT = "in_doubt"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


_TERMINAL_LIFECYCLES = frozenset({Lifecycle.COMPLETED, Lifecycle.FAILED, Lifecycle.CANCELLED})


class RunClosed(RuntimeError):
    """A row was written after the run's terminal lifecycle."""


class LaunchedRunUnavailable(ValueError):
    """Neither a Glyph path nor a ``script_launch`` environment names where the run writes."""

    def __init__(self, cause: str) -> None:
        super().__init__(f"glyph_progress_launch_env_missing: {cause}")
        self.code = "glyph_progress_launch_env_missing"
        self.cause = cause


def launched_target(environ: Mapping[str, str] | None = None) -> tuple[Path, UUID] | None:
    """The launch's Glyph directory and run id, or None outside a launched script.

    Raises LaunchedRunUnavailable when only one of the two is set or the run id is malformed.
    """
    environ = os.environ if environ is None else environ
    glyph, run = environ.get(GLYPH_DIR_ENV), environ.get(RUN_ENV)
    if glyph is None and run is None:
        return None
    if not glyph or not run:
        raise LaunchedRunUnavailable(f"{GLYPH_DIR_ENV} and {RUN_ENV} are set together")
    try:
        return Path(glyph), UUID(run)
    except ValueError as error:
        raise LaunchedRunUnavailable(f"{RUN_ENV} is not a UUID") from error


def progress_kind(workload: str) -> str:
    """The namespaced snapshot kind the bridge reads a run's lifecycle from."""
    return f"{workload}:progress"


class OptimizerRun:
    """One optimizer run's Glyph producer. Use as a context manager around the run."""

    def __init__(
        self, root: Path, workload: str, *, run_id: UUID | None = None, run_body: dict[str, Any] | None = None
    ) -> None:
        if (
            not workload or len(workload) > LIMITS.glyph_progress_workload_chars
            or not workload.isascii() or ":" in workload
        ):
            raise ValueError("glyph_progress_workload_invalid")
        self.root = Path(root)
        self.workload = workload
        self.run_id = run_id if run_id is not None else uuid4()
        self._run_body = {"workload": workload, **(run_body or {})}
        self._writer: Writer | None = None
        self._measured = 0
        self._lifecycle: Lifecycle | None = None

    @classmethod
    def launched(
        cls, workload: str, *, run_body: dict[str, Any] | None = None, environ: Mapping[str, str] | None = None
    ) -> OptimizerRun:
        """The run a ``script_launch`` script writes: its Glyph directory and run id from the env."""
        target = launched_target(environ)
        if target is None:
            raise LaunchedRunUnavailable(f"{GLYPH_DIR_ENV} and {RUN_ENV} are unset (not a launched script)")
        root, run_id = target
        return cls(root, workload, run_id=run_id, run_body=run_body)

    @classmethod
    def at(
        cls, root: Path | None, workload: str, *, run_body: dict[str, Any] | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> OptimizerRun:
        """An explicit ``root`` (a fresh run there), else the launched run; neither is typed."""
        if root is not None:
            return cls(Path(root), workload, run_body=run_body)
        target = launched_target(environ)
        if target is None:
            raise LaunchedRunUnavailable("pass a Glyph path or run inside script_launch")
        return cls(target[0], workload, run_id=target[1], run_body=run_body)

    @property
    def lifecycle(self) -> Lifecycle | None:
        return self._lifecycle

    def start(self, fields: dict[str, Any] | None = None) -> None:
        """Open the producer, write the run row and the first ``running`` snapshot."""
        self._begin()
        self.progress(fields or {})

    def _begin(self) -> None:
        if self._writer is not None:
            raise RunClosed("glyph_progress_already_started")
        self.root.mkdir(parents=True, exist_ok=True)
        self._writer = Writer(self.root, self.run_id)
        self._writer.run(self.run_id, self._run_body)

    def replay_snapshot(
        self, lifecycle: Lifecycle, fields: dict[str, Any], measurements: Iterable[tuple[str, int, str]]
    ) -> None:
        """Publish one retained state, including its finality, without inferring a state transition."""
        self._begin()
        for name, value, unit in measurements:
            self.measure(name, value, unit)
        writer = self._open()
        self._snapshot(lifecycle, fields)
        if lifecycle in _TERMINAL_LIFECYCLES:
            writer.finalize(self.run_id, {"finality": "sealed"})

    def progress(self, fields: dict[str, Any]) -> None:
        """Write a ``running`` snapshot with ``fields``."""
        self._snapshot(Lifecycle.RUNNING, fields)

    def measure(self, name: str, value: float, unit: str) -> None:
        """Write one finite measurement. Callers omit unknown values rather than write zero."""
        if not name or type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("glyph_progress_measurement_invalid")
        writer = self._open()
        self._measured += 1
        subject = uuid5(self.run_id, f"measurement/{self._measured}/{name}")
        writer.measurement(subject, {
            "name": name,
            "subject_id": str(self.run_id),
            "value": {"kind": "measured", "value": float(value), "unit": unit},
        })

    def record(self, name: str, body: dict[str, Any]) -> None:
        """Write one ``<workload>:<name>`` journal row on the run subject."""
        if not name or not name.isascii() or ":" in name or name == "progress":
            raise ValueError("glyph_progress_record_kind_invalid")
        self._open().emit(self.run_id, f"{self.workload}:{name}", body)

    def complete(self, fields: dict[str, Any]) -> None:
        """Write the ``completed`` snapshot and finalize the run subject."""
        writer = self._open()
        self._snapshot(Lifecycle.COMPLETED, fields)
        writer.finalize(self.run_id, {"finality": "sealed"})

    def fail(self, fields: dict[str, Any], reason: str) -> None:
        """Write the ``failed`` snapshot, then finalize so the bridge closes the run's windows."""
        if not reason or len(reason) > LIMITS.glyph_progress_reason_chars:
            raise ValueError("glyph_progress_reason_invalid")
        writer = self._open()
        self._snapshot(Lifecycle.FAILED, {**fields, "reason": reason})
        writer.finalize(self.run_id, {"finality": "sealed"})

    def close(self) -> None:
        if self._writer is not None:
            self._writer.__exit__(None, None, None)

    def _snapshot(self, lifecycle: Lifecycle, fields: dict[str, Any]) -> None:
        writer = self._open()
        writer.emit(self.run_id, progress_kind(self.workload), {**fields, "lifecycle": lifecycle.value})
        if lifecycle is not Lifecycle.RUNNING:
            self._lifecycle = lifecycle
        elif self._lifecycle is None:
            self._lifecycle = Lifecycle.RUNNING

    def _open(self) -> Writer:
        if self._writer is None:
            raise RunClosed("glyph_progress_not_started")
        if self._lifecycle in _TERMINAL_LIFECYCLES:
            raise RunClosed("glyph_progress_run_closed")
        return self._writer

    def __enter__(self) -> Self:
        if self._writer is None:
            self.start()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        try:
            if self._lifecycle is Lifecycle.RUNNING:
                if exc_type is None:
                    self.complete({})
                else:
                    # The class name, never the message: message text may carry data the
                    # producer privacy check refuses, which would mask the original error.
                    self.fail({}, exc_type.__name__)
        finally:
            self.close()
