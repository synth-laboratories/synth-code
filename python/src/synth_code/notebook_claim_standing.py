"""What the records say of each claim, in a few words for its line and for the project's list.

The one owner of the words. The states themselves come from `notebook_theory_epistemic` and the
evidence ledger. A mark names every limit of its record, so it never says more than the record does.
Only the owner's page and list read this module: a claim's label is about notes an agent may not have.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path

from .notebook_conjecture import DeclarationRole, witnessed_by
from .notebook_evidence import EvidencePin, EvidenceRelation, EvidenceStatus, EvidenceStore
from .notebook_lean_assumptions import AssumptionState, WitnessTarget, stored_assumptions
from .notebook_outline import block_metadata
from .notebook_project import Block, NotebookProject, Page, ProjectSnapshot
from .notebook_theory import _project_receipts
from .notebook_theory_cascade import open_obligations
from .notebook_theory_epistemic import (
    AxiomState,
    CompileState,
    CorrespondenceState,
    claim_changed,
    epistemic_summary,
    latest_receipt,
)

__all__ = ["ClaimStanding", "Limit", "Mark", "Standing", "Weight", "claim_standings"]


class Weight(StrEnum):
    """What a mark asks of the person, the most pressing first. All but the last two are in the list."""

    FAILED = "failed"
    STALE = "stale"
    OPEN = "open"
    SETTLED = "settled"
    NOTED = "noted"


class Standing(StrEnum):
    """What the record is. The value is the start of the label."""

    CHECK_FAILED = "Check failed"
    CHECK_REFUSED = "Check refused"
    CONTRARY = "Contrary evidence"
    NEUTRAL = "Neutral evidence"
    NEEDS_REVIEW = "Evidence needs review"
    FAILED_EVIDENCE = "Failed evidence"
    CHANGED = "Changed since check"
    SOURCE_MISSING = "Lean source missing"
    UNREADABLE = "Record unreadable"
    GAP = "Proof has a gap"
    AXIOMS = "Unapproved axioms"
    UNFINISHED = "Check unfinished"
    NOT_CHECKED = "Not checked"
    OBLIGATION = "Open obligation"
    INCONCLUSIVE = "Inconclusive evidence"
    CHECKED = "Checked"
    COMPUTED = "Computed"
    EVIDENCE = "Evidence"
    LINKED = "Linked"


class Limit(StrEnum):
    """What keeps a record from speaking for the whole claim as it stands now."""

    RESTRICTED = "restricted case"
    COUNTEREXAMPLE = "counterexample"
    LEMMA = "lemma"
    DEFINITION = "definition"
    WITNESS = "witness"
    ALTERNATIVE = "alternative"
    NO_ROLE = "role not recorded"
    MISMATCH = "does not match"
    MATCH_UNCERTAIN = "match uncertain"
    MATCH_UNREVIEWED = "match not reviewed"
    REVIEW_STALE = "review out of date"
    FAILED_BEFORE = "failed before"
    CHANGED = "changed since pinned"
    MISSING = "file or claim missing"
    NOT_COMPARED = "file not compared"
    NO_CHECK = "check record missing"
    ASSUMPTIONS_OPEN = "assumptions not shown to hold"
    DOMAIN_OPEN = "domain may be empty"
    CONTRADICTION = "assumptions contradict"
    ASSUMPTIONS_UNREAD = "assumptions not read"


_ROLES: Mapping[DeclarationRole | None, Limit | None] = {
    DeclarationRole.TARGET: None,
    DeclarationRole.RESTRICTION: Limit.RESTRICTED,
    DeclarationRole.COUNTEREXAMPLE: Limit.COUNTEREXAMPLE,
    DeclarationRole.LEMMA: Limit.LEMMA,
    DeclarationRole.DEFINITION: Limit.DEFINITION,
    DeclarationRole.WITNESS: Limit.WITNESS,
    DeclarationRole.ALTERNATIVE: Limit.ALTERNATIVE,
    None: Limit.NO_ROLE,
}
_MATCH: Mapping[CorrespondenceState, tuple[Limit | None, Weight]] = {
    CorrespondenceState.AGREES: (None, Weight.SETTLED),
    CorrespondenceState.DISAGREES: (Limit.MISMATCH, Weight.FAILED),
    CorrespondenceState.UNCERTAIN: (Limit.MATCH_UNCERTAIN, Weight.OPEN),
    CorrespondenceState.UNREVIEWED: (Limit.MATCH_UNREVIEWED, Weight.OPEN),
    CorrespondenceState.STALE: (Limit.REVIEW_STALE, Weight.OPEN),
}
# What a proved theorem without a checked witness leaves open. It is said beside the check and does not weigh.
_ASSUMED: Mapping[AssumptionState, Limit | None] = {
    AssumptionState.NONE: None,
    AssumptionState.INHABITED: None,
    AssumptionState.DOMAIN: Limit.DOMAIN_OPEN,
    AssumptionState.HYPOTHESES: Limit.ASSUMPTIONS_OPEN,
    AssumptionState.CONTRADICTION: Limit.CONTRADICTION,
    AssumptionState.UNREAD: Limit.ASSUMPTIONS_UNREAD,
}
_REFUSED = {CompileState.FAILED: Standing.CHECK_FAILED, CompileState.REFUSED: Standing.CHECK_REFUSED}
_PIN_LIMITS: Mapping[EvidenceStatus, tuple[Limit | None, Weight]] = {
    EvidenceStatus.CURRENT: (None, Weight.SETTLED),
    EvidenceStatus.UNPINNED: (None, Weight.SETTLED),
    EvidenceStatus.NOT_COMPARED: (Limit.NOT_COMPARED, Weight.SETTLED),
    EvidenceStatus.STALE: (Limit.CHANGED, Weight.STALE),
    EvidenceStatus.MISSING: (Limit.MISSING, Weight.STALE),
}
_WEIGHTS = tuple(Weight)
_STANDINGS = tuple(Standing)
# Lean checks a proof. A definition has none, so a link to it can only be shown.
_PROVABLE = frozenset({"theorem", "lemma"})


@dataclass(frozen=True, slots=True)
class Mark:
    standing: Standing
    weight: Weight
    limits: tuple[Limit, ...] = ()

    @property
    def label(self) -> str:
        if self.standing is Standing.CHECKED and not self.limits:
            return "Checked by Lean"
        return ", ".join((self.standing, *self.limits))


@dataclass(frozen=True, slots=True)
class ClaimStanding:
    page_id: str
    block_id: str
    # The most pressing first, so that a cut label never hides a failure behind a success.
    marks: tuple[Mark, ...]

    @property
    def weight(self) -> Weight:
        return self.marks[0].weight

    @property
    def needs_work(self) -> bool:
        return self.weight in (Weight.FAILED, Weight.STALE, Weight.OPEN)

    @property
    def is_formal(self) -> bool:
        """Whether the proof page, and not the evidence page, has the record that presses most."""
        return self.marks[0].standing not in _EVIDENCE_PAGE

    @property
    def label(self) -> str:
        said = Counter(mark.label for mark in self.marks)
        return " · ".join(label if count == 1 else f"{label} ×{count}" for label, count in said.items())


_EVIDENCE_PAGE = frozenset(
    {
        Standing.CONTRARY,
        Standing.FAILED_EVIDENCE,
        Standing.INCONCLUSIVE,
        Standing.NEUTRAL,
        Standing.NEEDS_REVIEW,
        Standing.COMPUTED,
        Standing.EVIDENCE,
    }
)


def claim_standings(
    project: NotebookProject, owner: Path, snapshot: ProjectSnapshot, *, page_id: str | None = None
) -> tuple[ClaimStanding, ...]:
    """The claims of SNAPSHOT, or of one page, that have a formal link, evidence or an open obligation.

    In the order of the outline. PROJECT is where the sources are. It raises when a whole store is
    unreadable; one damaged record marks its own claim.
    """
    placed = [(page, block) for page in snapshot.pages if page_id in (None, page.id) for block in page.blocks]
    pins: dict[str, list[tuple[EvidencePin, EvidenceStatus]]] = {}
    for pin, status in EvidenceStore(project).current(snapshot, {block.id for _, block in placed}):
        pins.setdefault(pin.block_id, []).append((pin, status))
    claims = [(page, block) for page, block in placed if block.id in pins or _has_plan(block)]
    if not claims:
        return ()
    receipts: dict[str, list[dict]] = {}
    for record in _project_receipts(owner, snapshot.project_id):
        receipts.setdefault(record["preview"]["block_id"], []).append(record)
    digests: dict[str, str | None] = {}
    found = []
    for page, block in claims:
        reader = _Claim(project, _only(snapshot, page, block), block, receipts.get(block.id, []), digests)
        marks = sorted(reader.marks(pins.get(block.id, [])), key=_pressing)
        if marks:
            found.append(ClaimStanding(page.id, block.id, tuple(marks)))
    return tuple(found)


def _pressing(mark: Mark) -> tuple[int, int]:
    return _WEIGHTS.index(mark.weight), _STANDINGS.index(mark.standing)


def _has_plan(block: Block) -> bool:
    """Spares the thousands of plain lines a parse of their metadata."""
    return '"declaration_links"' in block.metadata or '"proof_notes"' in block.metadata


def _only(snapshot: ProjectSnapshot, page: Page, block: Block) -> ProjectSnapshot:
    """The states of one claim look for its block in the whole notebook. This one has no other."""
    return replace(snapshot, pages=(replace(page, blocks=(block,)),))


@dataclass(frozen=True, slots=True)
class _Claim:
    project: NotebookProject
    snapshot: ProjectSnapshot
    block: Block
    receipts: Sequence[dict]
    # Shared by the claims of one answer: they often rest on the same files.
    digests: dict[str, str | None]

    def marks(self, pins: Sequence[tuple[EvidencePin, EvidenceStatus]]) -> Iterator[Mark]:
        data = block_metadata(self.block)
        notes = data.get("proof_notes")
        if isinstance(notes, dict):
            for _ in open_obligations(notes.get("obligations", "")):
                yield Mark(Standing.OBLIGATION, Weight.OPEN)
        linked = set()
        for link in data.get("declaration_links", ()):
            try:
                file, name, role = link["file"], link["name"], DeclarationRole(link["role"])
                provable = link["kind"] in _PROVABLE
            except (KeyError, TypeError, ValueError):
                yield Mark(Standing.UNREADABLE, Weight.OPEN)
                continue
            linked.add((file, name))
            if provable:
                yield self._declaration(file, name, role)
            else:
                yield Mark(Standing.LINKED, Weight.NOTED, (_ROLES[role] or Limit.DEFINITION,))
        for pin, status in pins:
            if pin.kind != "formal" or pin.relation == EvidenceRelation.NEUTRAL:
                yield _evidence(pin, status)
                continue
            target = self._pinned_target(pin)
            if target is None:
                yield _evidence(pin, status, Limit.NO_CHECK)
                continue
            adverse = pin.relation in {
                EvidenceRelation.CONTRARY,
                EvidenceRelation.FAILED,
                EvidenceRelation.INCONCLUSIVE,
            }
            stale_pin = status in {EvidenceStatus.STALE, EvidenceStatus.MISSING}
            if target not in linked:
                linked.add(target)
                against = pin.relation == EvidenceRelation.CONTRARY
                yield self._declaration(*target, DeclarationRole.COUNTEREXAMPLE if against else None)
                if pin.relation in {EvidenceRelation.FAILED, EvidenceRelation.INCONCLUSIVE} or stale_pin:
                    yield _evidence(pin, status)
            elif adverse or stale_pin:
                yield _evidence(pin, status)

    def _pinned_target(self, pin: EvidencePin) -> tuple[str, str] | None:
        """The declaration whose check PIN names. A person can type any run, so the check must be of this claim."""
        found = next((record for record in self.receipts if record["receipt_id"] == pin.run_id), None)
        return None if found is None else (found["preview"]["target"]["file"], found["preview"]["target"]["name"])

    def _declaration(self, file: str, name: str, role: DeclarationRole | None) -> Mark:
        record = latest_receipt(self.receipts, file=file, name=name, block_id=self.block.id)
        part = _ROLES[role]
        if record is None:
            return Mark(Standing.NOT_CHECKED, Weight.OPEN, _limits(part))
        try:
            summary, source_state, _ = epistemic_summary(
                self.project, self.snapshot, record, source_cache=self.digests
            )
            changed = claim_changed(self.snapshot, record["preview"])
            assumed = self._assumed(record)
        except (KeyError, TypeError, ValueError):
            return Mark(Standing.UNREADABLE, Weight.OPEN, _limits(part))
        mark = _check(summary, source_state, claim_differs=changed, part=part, is_witness=_is_witness(record))
        return replace(mark, limits=_limits(*mark.limits, assumed)) if mark.standing is Standing.CHECKED else mark

    def _assumed(self, record: dict) -> Limit | None:
        """What the check of a theorem leaves open about its assumptions. A check from before 0.0.8 did not ask."""
        found = stored_assumptions(record)
        if found is None or (limit := _ASSUMED[found.state]) is None:
            return None
        return None if any(self._shows(witness, record) for witness in self._witnesses(record)) else limit

    def _witnesses(self, record: dict) -> Iterator[dict]:
        """The last check of each declaration that the claim links as a witness of the theorem of RECORD."""
        target = record["preview"]["target"]
        theorem = WitnessTarget(target["file"], target["name"])
        links = block_metadata(self.block).get("declaration_links", ())
        for file, name in {(link.get("file"), link.get("name")) for link in links if isinstance(link, dict)}:
            if theorem in witnessed_by(links, file, name):
                found = latest_receipt(self.receipts, file=file, name=name, block_id=self.block.id)
                if found is not None and asdict(theorem) in found["preview"].get("witness_of", ()):
                    yield found

    def _shows(self, witness: dict, record: dict) -> bool:
        """Whether WITNESS passed, still stands, and was compared with the very theorem that RECORD proved."""
        summary, _, _ = epistemic_summary(self.project, self.snapshot, witness, source_cache=self.digests)
        ours, theirs = record["preview"], witness["preview"]
        return (
            summary["compiles"]["check_status"] == "checked"
            and summary["compiles"]["state"] == CompileState.COMPILED
            and summary["axioms"]["state"] == AxiomState.CLEAN
            and ours["source_digests"].items() <= theirs["source_digests"].items()
            and _libraries(ours) == _libraries(theirs)
        )


def _is_witness(record: dict) -> bool:
    return bool(record["preview"].get("witness_of"))


def _libraries(preview: dict) -> tuple[object, object]:
    """The Lean and the compiled libraries of a check. In others the same source can mean something else."""
    project = preview.get("lean_project") or {}
    return preview.get("tool_digest"), project.get("compiled_stat_sha256")


def _check(
    summary: dict, source_state: str, *, claim_differs: bool, part: Limit | None, is_witness: bool = False
) -> Mark:
    """The mark of the last check of one declaration. PART is what the declaration is to its claim.

    The check of a witness compares its statement with what the theorem assumes, so nobody has to review it.
    """
    state = CompileState(summary["compiles"]["state"])
    if source_state == "unavailable":
        return Mark(Standing.SOURCE_MISSING, Weight.STALE, _limits(part))
    if state is CompileState.STALE:
        failed = summary["compiles"]["check_status"] in tuple(_REFUSED)
        return Mark(Standing.CHANGED, Weight.STALE, _limits(part, Limit.FAILED_BEFORE if failed else None))
    if state in _REFUSED:
        return Mark(_REFUSED[state], Weight.FAILED, _limits(part))
    if state is not CompileState.COMPILED:
        return Mark(Standing.UNFINISHED, Weight.OPEN, _limits(part))
    if claim_differs:
        return Mark(Standing.CHANGED, Weight.STALE, _limits(part))
    axioms = AxiomState(summary["axioms"]["state"])
    if axioms is AxiomState.SORRY:
        return Mark(Standing.GAP, Weight.OPEN, _limits(part))
    if axioms is AxiomState.UNAPPROVED:
        return Mark(Standing.AXIOMS, Weight.OPEN, _limits(part))
    if axioms is not AxiomState.CLEAN or summary["compiles"]["check_status"] != "checked":
        return Mark(Standing.UNFINISHED, Weight.OPEN, _limits(part))
    if part is Limit.COUNTEREXAMPLE:
        match, _ = _MATCH[CorrespondenceState(summary["correspondence"]["state"])]
        # A checked counterexample speaks against the claim, whoever has reviewed it or whether it also witnesses another theorem.
        return Mark(Standing.CHECKED, Weight.FAILED, _limits(part, match))
    if is_witness and part is Limit.WITNESS:
        return Mark(Standing.CHECKED, Weight.SETTLED, _limits(part))
    match, weight = _MATCH[CorrespondenceState(summary["correspondence"]["state"])]
    return Mark(Standing.CHECKED, weight, _limits(part, match))


def _evidence(pin: EvidencePin, status: EvidenceStatus, limit: Limit | None = None) -> Mark:
    state, weight = _PIN_LIMITS[status]
    limits = _limits(limit, state)
    if pin.relation in {EvidenceRelation.NEUTRAL, EvidenceRelation.NEEDS_REVIEW}:
        standing = Standing.NEUTRAL if pin.relation == EvidenceRelation.NEUTRAL else Standing.NEEDS_REVIEW
        return Mark(standing, Weight.STALE if weight is Weight.STALE else Weight.OPEN, limits)
    if pin.relation == EvidenceRelation.CONTRARY:
        return Mark(Standing.CONTRARY, Weight.FAILED, limits)
    if pin.relation == EvidenceRelation.FAILED:
        return Mark(Standing.FAILED_EVIDENCE, Weight.FAILED, limits)
    if pin.relation == EvidenceRelation.INCONCLUSIVE:
        return Mark(Standing.INCONCLUSIVE, Weight.OPEN if weight is Weight.SETTLED else weight, limits)
    if pin.kind == "experiment" and pin.run_id:
        return Mark(Standing.COMPUTED, weight, limits)
    return Mark(Standing.EVIDENCE, Weight.NOTED if weight is Weight.SETTLED else weight, limits)


def _limits(*limits: Limit | None) -> tuple[Limit, ...]:
    return tuple(limit for limit in limits if limit is not None)
