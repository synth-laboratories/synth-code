"""Instrument an upstream gepa-ai ``optimize`` run as Glyph rows Temper monitors read (SYN-6630).

``OptimizationTrace`` writes through :class:`synth_code.glyph_progress.OptimizerRun` with
workload ``gepa-ai``: the run row, ``gepa-ai:progress`` snapshots of the ``gepa-ai-state``
payload, every callback receipt verbatim as ``gepa-ai:callback`` (and the runner's held-out
pass as ``gepa-ai:held-out``), and these measurements, each written only when it changes::

    valset_best  valset_latest  metric_calls_used  candidates_accepted
    proposals_rejected  evaluations_invalid  heldout_mean_delta

Use it as a context manager around ``gepa.optimize(..., callbacks=[trace.callback])`` and record
the runner's held-out pass with ``trace.held_out(...)`` inside the block. Follow the directory
with ``synth-code source-feed gepa-ai <stream> --endpoint <glyph dir>``. Inside a ``script_launch``
script pass ``glyph_dir=None``: the trace adopts the launch's Glyph directory and run id.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from importlib import metadata
from pathlib import Path
from threading import Lock
from types import TracebackType
from typing import Any, Self

from .gepa_ai_glyph import (
    CALLBACK_KIND,
    HELD_OUT_KIND,
    GepaAiFold,
    HeldOut,
    SplitName,
    Verdict,
)
from .gepa_ai_receipts import (
    Receipt,
    ReceiptRecorder,
    RedactedReceiptBundle,
    UpstreamIdentity,
    build_redacted_receipt_bundle,
)
from .gepa_ai_state import evaluate_held_out_comparison, project_state
from .glyph_progress import Lifecycle, OptimizerRun
from .local_index_readonly import IndexExcerpt
from .paired_comparison import ComparisonDecision, EvidenceCitation, SpendReceipt

__all__ = ("WORKLOAD", "GepaNotInstalled", "OptimizationTrace", "ReceiptFailures", "installed_upstream")

WORKLOAD = "gepa-ai"
UNIT_SCORE = "score"
UNIT_DELTA = "score_delta"
UNIT_CALLS = "metric_calls"
UNIT_COUNT = "proposals"
_CALLBACK_RECORD = CALLBACK_KIND.split(":", 1)[1]
_HELD_OUT_RECORD = HELD_OUT_KIND.split(":", 1)[1]


class GepaNotInstalled(RuntimeError):
    """The producer environment has no ``gepa`` distribution to name as upstream."""


class ReceiptFailures(RuntimeError):
    """Upstream swallowed callback errors; the run's receipts are incomplete."""

    def __init__(self, failures: list[str]) -> None:
        super().__init__(f"gepa_ai_trace_receipt_failures: {len(failures)}")
        self.failures = tuple(failures)


def installed_upstream() -> UpstreamIdentity:
    """The installed ``gepa`` distribution: version, and commit when installed from a VCS URL."""
    try:
        dist = metadata.distribution("gepa")
    except metadata.PackageNotFoundError as error:
        raise GepaNotInstalled("gepa_ai_trace_gepa_not_installed") from error
    commit, source = "unavailable", "index"
    raw = dist.read_text("direct_url.json")
    if raw:
        direct = json.loads(raw)
        vcs = direct.get("vcs_info", {})
        commit = vcs.get("commit_id", commit)
        source = direct.get("url", source)
    return UpstreamIdentity("gepa", dist.version, commit, source)


class OptimizationTrace:
    """One upstream gepa-ai run's Glyph producer."""

    def __init__(
        self,
        glyph_dir: Path | None = None,
        *,
        target: str,
        lever: str,
        valset_ids: Iterable[str],
        held_out_split: str = SplitName.HELD_OUT,
        upstream: UpstreamIdentity | None = None,
    ) -> None:
        if not target or not lever:
            raise ValueError("gepa_ai_trace_target_and_lever_required")
        self.target = target
        self.lever = lever
        self.upstream = upstream if upstream is not None else installed_upstream()
        self.fold = GepaAiFold(tuple(valset_ids), lever, held_out_split=held_out_split)
        self.glyph = OptimizerRun.at(
            None if glyph_dir is None else Path(glyph_dir),
            WORKLOAD,
            run_body={"target": target, "lever": lever, "upstream": self.upstream.as_json()},
        )
        self.callback = ReceiptRecorder(sink=self.accept)
        self._lock = Lock()
        self._measured: dict[str, float] = {}
        self._previous: dict[str, Any] | None = None
        self._receipts: list[Receipt] = []
        self._paired_decision: ComparisonDecision | None = None
        self._closed = False

    def state(self, lifecycle: str | None = None) -> dict[str, Any]:
        return project_state(
            self.fold,
            run=str(self.glyph.run_id),
            target=self.target,
            lever=self.lever,
            lifecycle=lifecycle,
            paired_decision=self._paired_decision,
        )

    def evaluate_held_out(
        self,
        *,
        baseline_run_id: str,
        candidate_run_id: str,
        evaluator_digest: str,
        input_digest: str,
        baseline_version_digest: str,
        candidate_version_digest: str,
        seeds: Mapping[str, int] | None = None,
        baseline_spend: SpendReceipt | None = None,
        candidate_spend: SpendReceipt | None = None,
        min_improvement: float = 0.0,
        max_case_regression: float = 0.0,
        approved_root: Path | str | None = None,
        ledger_path: Path | str | None = None,
        extra_citations: Sequence[EvidenceCitation] = (),
    ) -> ComparisonDecision:
        """Evaluate the recorded held-out pass through strict paired comparison and optional ledger verification."""
        with self._lock:
            decision = evaluate_held_out_comparison(
                self.fold,
                baseline_run_id=baseline_run_id,
                candidate_run_id=candidate_run_id,
                evaluator_digest=evaluator_digest,
                input_digest=input_digest,
                baseline_version_digest=baseline_version_digest,
                candidate_version_digest=candidate_version_digest,
                seeds=seeds,
                baseline_spend=baseline_spend,
                candidate_spend=candidate_spend,
                min_improvement=min_improvement,
                max_case_regression=max_case_regression,
                approved_root=approved_root,
                ledger_path=ledger_path,
                extra_citations=extra_citations,
            )
            self._paired_decision = decision
            if not self._closed:
                self._publish()
            return decision

    def redacted_receipt_bundle(
        self,
        *,
        ledger_excerpts: Sequence[IndexExcerpt] = (),
        extra_citations: Sequence[EvidenceCitation] = (),
    ) -> RedactedReceiptBundle:
        """Emit a redacted, SHA-256 signed receipt bundle with verified ledger & comparison citations."""
        with self._lock:
            return build_redacted_receipt_bundle(
                str(self.glyph.run_id),
                self._receipts,
                upstream=self.upstream,
                decision=self._paired_decision,
                ledger_excerpts=ledger_excerpts,
                extra_citations=extra_citations,
            )

    def held_out(
        self, best_idx: int, seed_scores: Mapping[str, float], best_scores: Mapping[str, float]
    ) -> None:
        """Record the runner's paired held-out pass (seed vs selected candidate)."""
        if seed_scores.keys() != best_scores.keys() or not seed_scores:
            raise ValueError("gepa_ai_trace_held_out_unpaired")
        held = HeldOut(best_idx, dict(seed_scores), dict(best_scores), self.fold.held_out_split)
        with self._lock:
            self.fold.apply_held_out(held, self.fold.cursor + 1)
            self.glyph.record(_HELD_OUT_RECORD, {"cursor": self.fold.cursor, **held.as_json()})
            self._publish()

    def accept(self, receipt: Receipt) -> None:
        """Fold and journal one receipt: the live recorder's sink, or a recorded run's replay."""
        with self._lock:
            self.fold.apply(receipt)
            self._receipts.append(receipt)
            self.glyph.record(_CALLBACK_RECORD, receipt.as_json())
            self._publish()

    def _measurements(self) -> dict[str, tuple[float | None, str]]:
        lineage = self.fold.lineage
        state = self._previous or {}
        held = self.fold.held_out
        return {
            "valset_best": (state.get("valset_best"), UNIT_SCORE),
            "valset_latest": (state.get("valset_latest"), UNIT_SCORE),
            "metric_calls_used": (self.fold.metric_calls, UNIT_CALLS),
            "candidates_accepted": (sum(row["disposition"] == Verdict.ACCEPTED for row in lineage), UNIT_COUNT),
            "proposals_rejected": (sum(row["disposition"] == Verdict.REJECTED for row in lineage), UNIT_COUNT),
            "evaluations_invalid": (len(self.fold.failed), UNIT_COUNT),
            "heldout_mean_delta": (held.mean_delta() if held is not None else None, UNIT_DELTA),
        }

    def _publish(self) -> None:
        state = self.state()
        if state != self._previous:
            self._previous = state
            self.glyph.progress(_fields(state))
        for name, (value, unit) in self._measurements().items():
            if value is not None and self._measured.get(name) != value:
                self.glyph.measure(name, value, unit)
                self._measured[name] = value

    def __enter__(self) -> Self:
        with self._lock:
            self._previous = self.state()
            self.glyph.start(_fields(self._previous))
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        with self._lock:
            try:
                failures = list(self.callback.failures)
                if exc_type is not None:
                    self.glyph.fail(_fields(self.state(Lifecycle.FAILED.value)), exc_type.__name__)
                elif failures:
                    self.glyph.fail(_fields(self.state(Lifecycle.FAILED.value)), ReceiptFailures.__name__)
                else:
                    self.glyph.complete(_fields(self.state(Lifecycle.COMPLETED.value)))
            finally:
                self._closed = True
                self.glyph.close()
        if exc_type is None and failures:
            raise ReceiptFailures(failures)


def _fields(state: dict[str, Any]) -> dict[str, Any]:
    """Snapshot fields: the producer's ``lifecycle`` names the run, ``run`` is the subject."""
    return {key: value for key, value in state.items() if key != "run"}
