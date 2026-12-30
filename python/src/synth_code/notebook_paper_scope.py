"""The limits that a claim carries into a paper, and where each of them was recorded."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from .notebook_conjecture import DeclarationRole, validate_notes
from .notebook_evidence import EvidencePin, EvidenceRelation
from .notebook_links import plain_annotation
from .notebook_outline import block_metadata
from .notebook_paper import PaperError, require_id
from .notebook_paper_marks import SourceKind, source_mark
from .notebook_project import Block, ProjectSnapshot
from .notebook_theory_epistemic import CorrespondenceState, claim_block, judgment_of

__all__ = [
    "EvidenceScope",
    "PassageScope",
    "Qualification",
    "QualificationKind",
    "QuestionSource",
    "QuestionState",
    "ScopeState",
    "named_questions",
    "passage_scope",
    "question_source",
    "question_state",
    "relation_review",
    "restrictions",
]


class QualificationKind(StrEnum):
    """What limits a claim. The value is the label that the paper prints."""

    ASSUMPTION = "Assumption"
    RECONSIDER = "Reconsider if"
    SCOPE = "Scope"
    QUANTIFIERS = "Quantifiers"
    DEFINITIONS = "Definitions"
    OBLIGATIONS = "Open obligations"
    EVIDENCE = "Evidence"
    LEAN_RESULT = "Lean result"
    REVIEW = "Review"


class ScopeState(StrEnum):
    """Where the domain of a claim is recorded."""

    RECORDED = "recorded"
    # Only the question above the claim in the outline states assumptions.
    ON_QUESTION = "on_question"
    NOT_RECORDED = "not_recorded"
    # The notebook no longer has the claim.
    UNAVAILABLE = "unavailable"


class QuestionState(StrEnum):
    """What the notebook now says of the assumptions that a paper took from a question."""

    CURRENT = "assumptions_current"
    CHANGED = "assumptions_changed"
    MISSING = "question_missing"
    # The comment in the paper names the question alone.
    NOT_RECORDED = "assumptions_not_recorded"


# Supporting evidence needs no word: the sentence that cites it says so.
_RELATION_NOTES = {
    EvidenceRelation.CONTRARY: "Against this claim",
    EvidenceRelation.NEUTRAL: "Neutral evidence",
    EvidenceRelation.NEEDS_REVIEW: "Conflicting comparison verdict requires review",
    EvidenceRelation.FAILED: "Failed, and no support for this claim",
    EvidenceRelation.INCONCLUSIVE: "Inconclusive; leaves this claim open",
}
_SOURCE = re.compile(
    r"[ \t]*%[ \t]*synth-question:[ \t]*([a-zA-Z0-9_-]{1,128})(?:[ \t]+assumptions:([a-f0-9]{12}))?[ \t]*"
)
# A definition or an open obligation alone does not say where the claim holds.
_DOMAIN = frozenset({QualificationKind.ASSUMPTION, QualificationKind.SCOPE, QualificationKind.QUANTIFIERS})
# A claim with a scope of its own can take its assumptions from the question above.
_WITH_QUESTION = (ScopeState.ON_QUESTION, ScopeState.RECORDED)
_WITHOUT_QUESTION = (ScopeState.RECORDED, ScopeState.NOT_RECORDED, ScopeState.UNAVAILABLE)
_NOTES = (
    ("scope", QualificationKind.SCOPE),
    ("quantifiers", QualificationKind.QUANTIFIERS),
    ("definitions", QualificationKind.DEFINITIONS),
    ("obligations", QualificationKind.OBLIGATIONS),
)


@dataclass(frozen=True, slots=True)
class Qualification:
    kind: QualificationKind
    text: str

    def wire(self) -> dict[str, str]:
        return {"label": self.kind.value, "text": self.text}


@dataclass(frozen=True, slots=True)
class QuestionSource:
    """A question and the identity of the assumptions used from it, None when a paper did not record it."""

    block_id: str
    assumptions: str | None

    def comment(self) -> str:
        recorded = "" if self.assumptions is None else f" assumptions:{self.assumptions}"
        return source_mark(SourceKind.QUESTION, self.block_id) + recorded


@dataclass(frozen=True, slots=True)
class EvidenceScope:
    """What limits one pin. `assessed` says that a person judged that it fits its claim."""

    qualifications: tuple[Qualification, ...]
    assessed: bool


@dataclass(frozen=True, slots=True)
class PassageScope:
    state: ScopeState
    # The question above the claim whose assumptions are used. None when none is used.
    question: QuestionSource | None
    claim: tuple[Qualification, ...]
    evidence: Mapping[str, EvidenceScope]

    def wire(self) -> dict[str, str | None]:
        """Names the question and leaves out its words: a reader of the paper may lack access to it."""
        return {"state": self.state.value, "question_id": self.question.block_id if self.question else None}


def passage_scope(snapshot: ProjectSnapshot, block_id: str, pins: Sequence[EvidencePin]) -> PassageScope:
    """The limits of the claim BLOCK_ID and, by revision, of each of PINS."""
    pages = [{block.id: block for block in page.blocks} for page in snapshot.pages]
    blocks = {identity: block for page in pages for identity, block in page.items()}
    evidence = {pin.revision: _evidence_scope(blocks.get(pin.block_id), pin) for pin in pins}
    outline = next((page for page in pages if block_id in page), None)
    if outline is None:
        return PassageScope(ScopeState.UNAVAILABLE, None, (), evidence)
    block = outline[block_id]
    own = (*_question_limits(block), *_note_limits(block))
    state = ScopeState.RECORDED if any(item.kind in _DOMAIN for item in own) else ScopeState.NOT_RECORDED
    if any(item.kind is QualificationKind.ASSUMPTION for item in own):
        return PassageScope(state, None, own, evidence)
    for ancestor in _ancestors(outline, block):
        assumed = _assumptions(ancestor)
        if assumed:
            state = ScopeState.ON_QUESTION if state is ScopeState.NOT_RECORDED else state
            return PassageScope(state, _source(ancestor.id, assumed), (*assumed, *own), evidence)
    return PassageScope(state, None, own, evidence)


def question_source(line: str) -> QuestionSource | None:
    """The question that LINE of a paper names as the source of assumptions, or None for any other line."""
    found = _SOURCE.fullmatch(line)
    return QuestionSource(found[1], found[2]) if found is not None else None


def question_state(snapshot: ProjectSnapshot, source: QuestionSource) -> QuestionState:
    question = claim_block(snapshot, source.block_id)
    if question is None:
        return QuestionState.MISSING
    if source.assumptions is None:
        return QuestionState.NOT_RECORDED
    current = _source(question.id, _assumptions(question))
    return QuestionState.CURRENT if current == source else QuestionState.CHANGED


def named_questions(claim: Mapping[str, object]) -> tuple[str, ...]:
    """The questions whose words or names CLAIM of a citations report holds. A reader needs access to each of them.

    Raises when a scope does not say which question it used. A draft from before 0.0.8 stored no scope, and
    none of a question's words.
    """
    scopes = [claim[key] for key in ("drafted_scope", "scope") if key in claim]
    named = (_named_question(scope) for scope in scopes)
    return tuple(dict.fromkeys(question for question in named if question is not None))


def restrictions(qualifications: Sequence[dict[str, str]]) -> list[str]:
    """What a stored or current list says about the part of the claim that Lean checked."""
    return [item["text"] for item in qualifications if item["label"] == QualificationKind.LEAN_RESULT.value]


def _named_question(scope: object) -> str | None:
    """Reads what `PassageScope.wire` wrote. Another shape is a refusal: its words may be those of any question."""
    if not isinstance(scope, dict) or scope.keys() != {"state", "question_id"}:
        raise PaperError("the draft does not name the source of its scope")
    state, question = scope["state"], scope["question_id"]
    if question is None and state in _WITHOUT_QUESTION:
        return None
    if question is not None and state in _WITH_QUESTION:
        return require_id(question)
    raise PaperError("the draft does not name the source of its scope")


def _ancestors(outline: Mapping[str, Block], block: Block) -> Iterator[Block]:
    """The blocks above BLOCK, nearest first. A damaged outline ends the walk and never repeats it."""
    seen = {block.id}
    parent = block_metadata(block).get("parent_id")
    while isinstance(parent, str) and parent in outline and parent not in seen:
        seen.add(parent)
        yield outline[parent]
        parent = block_metadata(outline[parent]).get("parent_id")


def _assumptions(question: Block) -> tuple[Qualification, ...]:
    return tuple(item for item in _question_limits(question) if item.kind is QualificationKind.ASSUMPTION)


def _source(question_id: str, assumptions: Sequence[Qualification]) -> QuestionSource:
    words = json.dumps([item.text for item in assumptions], separators=(",", ":"))
    return QuestionSource(question_id, hashlib.sha256(words.encode()).hexdigest()[:12])


def _question_limits(block: Block) -> tuple[Qualification, ...]:
    question = block_metadata(block).get("question", {})
    if not isinstance(question, dict):
        raise PaperError("invalid question metadata")
    found = []
    for key, kind in (
        ("assumptions", QualificationKind.ASSUMPTION),
        ("change_conditions", QualificationKind.RECONSIDER),
    ):
        values = question.get(key, [])
        if not isinstance(values, list) or any(not isinstance(text, str) for text in values):
            raise PaperError("invalid question qualifications")
        found.extend(Qualification(kind, plain_annotation(text)) for text in values if text.strip())
    return tuple(found)


def _note_limits(block: Block) -> tuple[Qualification, ...]:
    """The saved notes without the proof sketch, which stays private."""
    notes = validate_notes(block_metadata(block).get("proof_notes", {}))
    return tuple(Qualification(kind, plain_annotation(notes[key])) for key, kind in _NOTES if notes[key].strip())


def relation_review(pin: EvidencePin) -> str | None:
    relation = EvidenceRelation(pin.relation)
    if relation == EvidenceRelation.SUPPORTING:
        return None
    if relation in {EvidenceRelation.NEUTRAL, EvidenceRelation.NEEDS_REVIEW}:
        return _RELATION_NOTES[relation]
    return "Contrary or qualifying evidence"


def _evidence_scope(claim: Block | None, pin: EvidencePin) -> EvidenceScope:
    text, assessed = _review(pin)
    found = []
    relation = EvidenceRelation(pin.relation)
    if relation in _RELATION_NOTES:
        found.append(Qualification(QualificationKind.EVIDENCE, _RELATION_NOTES[relation]))
    if claim is not None and _restricted(claim, pin):
        found.append(Qualification(QualificationKind.LEAN_RESULT, "Restricted case of this claim"))
    if text.strip():
        found.append(Qualification(QualificationKind.REVIEW, plain_annotation(text)))
    return EvidenceScope(tuple(found), assessed)


def _restricted(claim: Block, pin: EvidencePin) -> bool:
    """Whether the claim links the pinned declaration as a restricted case."""
    if pin.kind != "formal":
        return False
    declaration = (pin.source_path, pin.locator.partition(" · ")[2], DeclarationRole.RESTRICTION)
    links = block_metadata(claim).get("declaration_links", [])
    return any((link["file"], link["name"], link["role"]) == declaration for link in links)


def _review(pin: EvidencePin) -> tuple[str, bool]:
    """A compiler receipt does not establish that the sentence matches its theorem."""
    if pin.kind == "formal":
        said = _correspondence(pin.review)
        if said is None:
            return "Correspondence review pending.", False
        assessed = said.judgment is CorrespondenceState.AGREES and bool(said.author and said.rationale)
        return f"Correspondence ({said.author}, {said.judgment}). {said.rationale}", assessed
    if pin.decision:
        return f"Decision: {pin.decision}. Evidence: {pin.empirical_grade or 'ungraded'}.", bool(
            pin.empirical_grade and pin.empirical_grade != "untested"
        )
    return pin.review, bool(pin.review)


@dataclass(frozen=True, slots=True)
class _Correspondence:
    judgment: CorrespondenceState
    author: str
    rationale: str


def _correspondence(review: str) -> _Correspondence | None:
    """The judgment that a formal pin holds as JSON, or None for a pending one and for free text."""
    try:
        stored = json.loads(review)
    except (ValueError, RecursionError):
        return None
    if not isinstance(stored, dict):
        return None
    judgment = judgment_of(stored.get("correspondence"))
    author, rationale = stored.get("author"), stored.get("rationale")
    if judgment is None or not isinstance(author, str) or not isinstance(rationale, str):
        return None
    return _Correspondence(judgment, author, rationale)
