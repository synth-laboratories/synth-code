"""Bind an attached Hillclimb run's evidence for the side agents' ``hillclimb_evidence`` tool (SYN-6492).

When Synth Code attaches to or follows a Hillclimb run (``source-feed`` of
``hillclimb-experiments`` or ``hillclimb-ar``), :func:`bind_attached_run` sends the daemon op
``hillclimb.evidence.bind {hillclimb_run, directory}``. The op upserts the run's evidence scope,
so attaching to a different run rebinds (the old run's refs are then out of scope) and a
reattach to the same run changes nothing.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .glyph_registration import local_glyph_path
from .local_index_readonly import (
    SQLITE_AUTHORITY,
    IndexExcerpt,
    IndexReadResult,
    ReadOnlyLocalIndex,
    ReadStatus,
)
from .paired_comparison import (
    ComparisonDecision,
    DecisionOutcome,
    EvaluationRun,
    EvidenceCitation,
    compare_paired_runs,
    validate_cohort_parity,
)

__all__ = [
    "OP",
    "EvidenceBinding",
    "EvidenceScope",
    "LedgerEvidenceError",
    "bind_attached_run",
    "bind_evidence",
    "citation_from_excerpt",
    "evaluate_paired_runs",
    "evidence_scope",
    "inspect_local_ledger",
    "reopen_ledger_excerpt",
    "verify_ledger_citations",
]

OP = "hillclimb.evidence.bind"
_PLUGIN = "hillclimb"


class EvidenceBinding(StrEnum):
    """What a bind did to the run's earlier binding (the op's receipt ``binding``)."""

    NEW = "new"
    UNCHANGED = "unchanged"
    REPLACED = "replaced"


@dataclass(frozen=True)
class EvidenceScope:
    hillclimb_run: str
    directory: Path


def evidence_scope(source_spec: str | None, endpoint: str | None) -> EvidenceScope | None:
    """The Hillclimb run and evidence directory an attach follows; ``None`` when it follows none.

    The experiments source reads a receipts document, so its directory is the document's
    folder; the AR source reads a run directory.
    """
    from synth_code_plugins.hillclimb import run_sources

    if source_spec not in run_sources.SOURCES:
        return None
    local = local_glyph_path(endpoint)
    if local is None:
        return None
    path = local.resolve(strict=True)
    run = run_sources.project(source_spec, path)["run"]
    directory = path.parent if path.is_file() else path
    return EvidenceScope(hillclimb_run=run, directory=directory)


def bind_evidence(client, scope: EvidenceScope) -> EvidenceBinding:
    """Bind ``scope`` as ``client.run``'s Hillclimb evidence; refusals are raised unchanged."""
    receipt = client.send(OP, hillclimb_run=scope.hillclimb_run, directory=str(scope.directory))
    return EvidenceBinding(receipt["binding"])


def bind_attached_run(
    client, plugin: str, source_spec: str | None, endpoint: str | None
) -> EvidenceBinding | None:
    """Bind the run a ``source-feed`` attach follows; ``None`` when the attach is no Hillclimb run."""
    if plugin != _PLUGIN:
        return None
    scope = evidence_scope(source_spec, endpoint)
    return None if scope is None else bind_evidence(client, scope)


class LedgerEvidenceError(ValueError):
    """Raised when strictly read-only ledger inspection or citation verification fails closed."""

    def __init__(self, status: ReadStatus, detail: str, *, locator: str | None = None) -> None:
        self.status = status
        self.detail = detail
        self.locator = locator
        suffix = f" ({locator})" if locator else ""
        super().__init__(f"hillclimb_ledger_evidence_{status.value}: {detail}{suffix}")


def inspect_local_ledger(
    approved_root: Path | str,
    ledger_path: Path | str,
    *,
    query: str | None = None,
    item_id: str | None = None,
    run_id: str | None = None,
    expected_sha256: str | None = None,
    limit: int | None = None,
    max_excerpt_bytes: int | None = None,
) -> IndexReadResult:
    """Inspect an owner-approved Hillclimb SQLite ledger strictly read-only.

    Opens via ``file:<path>?mode=ro&immutable=1`` with ``PRAGMA query_only = ON`` so
    zero ``-wal`` or ``-shm`` sidecars are ever created, supporting both
    ``results_ledger`` and upstream ``hillclimb-beta`` ``runs``/``run_id`` schemas.
    """
    index = ReadOnlyLocalIndex(approved_root)
    if item_id is not None:
        return index.open_ledger_item(
            ledger_path,
            item_id,
            expected_sha256=expected_sha256,
            max_excerpt_bytes=max_excerpt_bytes,
        )
    if query is not None:
        return index.search_ledger(
            ledger_path,
            query,
            run_id=run_id,
            limit=limit,
            max_excerpt_bytes=max_excerpt_bytes,
        )
    if run_id is not None:
        return index.open_ledger_item(
            ledger_path,
            run_id,
            expected_sha256=expected_sha256,
            max_excerpt_bytes=max_excerpt_bytes,
        )
    raise ValueError("hillclimb_evidence_query_or_item_required")


def reopen_ledger_excerpt(
    approved_root: Path | str,
    excerpt: IndexExcerpt,
    *,
    max_excerpt_bytes: int | None = None,
) -> IndexReadResult:
    """Re-open and digest-verify a previously returned read-only ledger excerpt."""
    return ReadOnlyLocalIndex(approved_root).reopen(excerpt, max_excerpt_bytes=max_excerpt_bytes)


def citation_from_excerpt(role: str, excerpt: IndexExcerpt) -> EvidenceCitation:
    """Convert a verified read-only ``IndexExcerpt`` into a SHA-256 ``EvidenceCitation``."""
    return EvidenceCitation(
        role=role,
        locator=excerpt.locator,
        content_sha256=excerpt.content_sha256,
    )


def evaluate_paired_runs(
    baseline: EvaluationRun,
    candidate: EvaluationRun,
    *,
    approved_root: Path | str | None = None,
    ledger_path: Path | str | None = None,
    baseline_item_id: str | None = None,
    candidate_item_id: str | None = None,
    min_improvement: float = 0.0,
    max_case_regression: float = 0.0,
    decision_override: DecisionOutcome | None = None,
    rationale_override: str | None = None,
    extra_citations: Sequence[EvidenceCitation] = (),
) -> ComparisonDecision:
    """Compare paired baseline/candidate runs and optionally bind verified SQLite ledger citations.

    Enforces strict seed, case, evaluator, input, and split parity *before* computing any delta
    or reading ledger rows. When ``approved_root`` and ``ledger_path`` are supplied, both runs
    are opened strictly read-only via :class:`~synth_code.local_index_readonly.ReadOnlyLocalIndex`
    and their content-addressed ``sqlite:///...`` citations are signed into ``decision_sha256``.
    """
    validate_cohort_parity(baseline, candidate)

    if (approved_root is None) != (ledger_path is None):
        raise ValueError("hillclimb_evidence_approved_root_and_ledger_path_required_together")

    bound_citations = list(extra_citations)
    if approved_root is not None and ledger_path is not None:
        index = ReadOnlyLocalIndex(approved_root)
        for role, target_item in (
            ("baseline_ledger", baseline_item_id or baseline.run_id),
            ("candidate_ledger", candidate_item_id or candidate.run_id),
        ):
            opened = index.open_ledger_item(ledger_path, target_item)
            if opened.status is not ReadStatus.OK or not opened.excerpts:
                raise LedgerEvidenceError(opened.status, opened.detail or f"missing:{target_item}")
            bound_citations.append(citation_from_excerpt(role, opened.excerpts[0]))

    return compare_paired_runs(
        baseline,
        candidate,
        min_improvement=min_improvement,
        max_case_regression=max_case_regression,
        decision_override=decision_override,
        rationale_override=rationale_override,
        extra_citations=bound_citations,
    )


def verify_ledger_citations(
    approved_root: Path | str,
    decision: ComparisonDecision,
    *,
    roles: Sequence[str] = ("baseline_ledger", "candidate_ledger"),
) -> tuple[IndexExcerpt, ...]:
    """Re-verify every SQLite ledger citation on ``decision`` strictly read-only."""
    role_filter = set(roles)
    targets = [
        citation
        for citation in decision.citations
        if citation.locator.startswith("sqlite:///")
        and (not role_filter or citation.role in role_filter)
    ]
    if not targets:
        raise LedgerEvidenceError(ReadStatus.NO_MATCH, "no_matching_ledger_citations")

    index = ReadOnlyLocalIndex(approved_root)
    verified: list[IndexExcerpt] = []
    for citation in targets:
        stub = IndexExcerpt(
            authority=SQLITE_AUTHORITY,
            run_id="",
            item_id=citation.role,
            locator=citation.locator,
            excerpt="",
            revision="1",
            content_sha256=citation.content_sha256,
        )
        reopened = index.reopen(stub)
        if reopened.status is not ReadStatus.OK or not reopened.excerpts:
            raise LedgerEvidenceError(reopened.status, reopened.detail, locator=citation.locator)
        verified.append(reopened.excerpts[0])
    return tuple(verified)
