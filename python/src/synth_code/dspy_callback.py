"""Optional DSPy BaseCallback. Import only in a DSPy producer environment.

``CompilationTrace`` writes the compile as Glyph v2 rows (``synth_code.glyph_progress``) under a
Glyph directory: a ``dspy:progress`` snapshot of the ``dspy-state`` payload on every change, and
the measurements Temper monitors read. Follow the directory with
``synth-code source-feed dspy <stream> --endpoint <glyph dir>``.

Inside a ``script_launch`` script omit the path: the trace adopts the launch's Glyph directory and
run id, so Core's monitors on the launch stream see the compile.
"""
import math
from pathlib import Path
from threading import Lock
from time import monotonic_ns

from dspy.utils.callback import BaseCallback

from .limits import LIMITS
from synth_code.glyph_progress import Lifecycle, OptimizerRun

WORKLOAD = "dspy"
UNIT_PCT = "percent"
UNIT_COUNT = "evaluations"
# The view's phase words for each run lifecycle.
STATUS = {Lifecycle.RUNNING: "Compiling", Lifecycle.COMPLETED: "Complete", Lifecycle.FAILED: "Failed"}


class CompilationTrace(BaseCallback):
    """Use as a context manager around compile(), and include it in DSPy's callbacks."""
    def __init__(self, path=None, program=None):
        """PATH is the Glyph directory; None adopts the launched run (LaunchedRunUnavailable if none)."""
        max_name = LIMITS.dspy_program_name_chars_max
        if not isinstance(program, str) or not 1 <= len(program) <= max_name:
            raise ValueError(f"DSPy program name must contain 1–{max_name} characters")
        self.lock = Lock()
        self.started = {}
        self.failed = 0
        self.latest_pct = None
        self.glyph = OptimizerRun.at(None if path is None else Path(path), WORKLOAD, run_body={"program": program})
        self.path = self.glyph.root
        self.state = {"run": str(self.glyph.run_id), "program": program, "status": STATUS[Lifecycle.RUNNING],
                      "ended": 0, "active": 0, "best_pct": None, "trials": []}
        self._measured = {}

    def _fields(self):
        return {key: value for key, value in self.state.items() if key != "run"}

    def _measure(self):
        values = {
            "best_validation_pct": (self.state["best_pct"], UNIT_PCT),
            "latest_validation_pct": (self.latest_pct, UNIT_PCT),
            "evaluations_ended": (self.state["ended"], UNIT_COUNT),
            "evaluations_failed": (self.failed, UNIT_COUNT),
            "evaluations_active": (self.state["active"], UNIT_COUNT),
        }
        for name, (value, unit) in values.items():
            if value is not None and self._measured.get(name) != value:
                self.glyph.measure(name, value, unit)
                self._measured[name] = value

    def __enter__(self):
        with self.lock:
            self.glyph.start(self._fields())
            self._measure()
        return self

    def __exit__(self, exc_type, exc, traceback):
        with self.lock:
            try:
                lifecycle = Lifecycle.FAILED if exc_type else Lifecycle.COMPLETED
                self.state["status"] = STATUS[lifecycle]
                if exc_type:
                    self.glyph.fail(self._fields(), exc_type.__name__)
                else:
                    self.glyph.complete(self._fields())
            finally:
                self.glyph.close()

    def on_evaluate_start(self, call_id, instance, inputs):
        with self.lock:
            max_module = LIMITS.dspy_module_name_chars_max
            row = {"id": call_id, "module": type(inputs.get("program")).__name__[:max_module],
                   "status": "Running", "score_pct": None, "elapsed_ms": None}
            self.started[call_id] = (monotonic_ns(), row)
            keep_prior = LIMITS.dspy_recent_trials_max - 1
            self.state["trials"] = [*self.state["trials"][-keep_prior:], row]
            self.state["active"] = len(self.started)
            self.glyph.progress(self._fields())
            self._measure()

    def on_evaluate_end(self, call_id, outputs, exception=None):
        with self.lock:
            item = self.started.pop(call_id, None)
            if item is None:
                return
            start, row = item
            score = None if exception else getattr(outputs, "score", None)
            score = score if type(score) in (float, int) and math.isfinite(score) else None
            row.update(status="Failed" if exception else "Evaluated", score_pct=score,
                       elapsed_ms=(monotonic_ns() - start) // 1_000_000)
            if score is not None:
                self.latest_pct = score
                if self.state["best_pct"] is None or score > self.state["best_pct"]:
                    self.state["best_pct"] = score
            if exception is not None:
                self.failed += 1
            self.state["ended"] += 1
            self.state["active"] = len(self.started)
            self.glyph.progress(self._fields())
            self._measure()
