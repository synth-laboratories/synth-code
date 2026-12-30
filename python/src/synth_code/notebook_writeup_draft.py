"""Compose a short paper from a research record, without a model (SUB-315).

The order is the order a reader needs: the question, the answer, what shows it, what does not
hold, what is open, and how to reproduce it. A claim becomes a sentence only when its evidence
stands today. Everything else is listed with one reason, so a gap is never silent.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from typing import Any

from .notebook_writeup_against import Against, PinnedAgainst, said_by_record
from .notebook_writeup_evidence import (
    CitedFile,
    CitedFiles,
    HoldReason,
    Source,
    hold_numbers,
    hold_words,
    number_problem,
)
from .notebook_writeup_measure import Measure, measure
from .notebook_writeup_numbers import Bound, Fact, FactKind, display
from .notebook_writeup_record import Record, RecordEntry, WriteupError, WriteupErrorCode
from .research_record import (
    ArtifactIntegrityStatus,
    EntryKind,
    EvidenceStatus,
    RecordCitation,
    RecordLifecycleStatus,
)
from .research_record_links import contradicted_by
from .result_walkthrough import (
    CitedStatement,
    CompiledWalkthrough,
    MetricAvailability,
    MetricComparison,
)

__all__ = ("Draft", "HeldBack", "ProofLine", "Section", "Sentence", "compose")

_GAIN = re.compile(
    r"\b(?:improve[sd]?|better|beats?|beat|wins?|won|outperform(?:s|ed)?|exceed(?:s|ed)?|higher|gain(?:s|ed)?)\b",
    re.IGNORECASE,
)
# A negation speaks only for the claim word it stands next to: "without assuming convexity" does not take back "we prove".
_NOT = re.compile(
    r"(?:\b(?:not(?! only\b)|never|neither|nor|cannot|fail(?:s|ed)?|no longer)|n't)(?:\s+\S+){0,3}\s+$"
    r"|\b(?:no|without)(?:\s+\S+)?\s+$",
    re.IGNORECASE,
)
_PROVES = re.compile(r"\b(?:prove[sdn]?|proving|holds?)\b", re.IGNORECASE)
_PROOF = re.compile(r"\b(?:proofs?|theorems?|lemmas?)\b", re.IGNORECASE)
_NEXT_CLAUSE = re.compile(r"[,;:.()]|\b(?:and|but|or|so|while|because|although|though|when|if|that|which)\b", re.IGNORECASE)
_STRENGTH: dict[EvidenceStatus | None, str] = {
    EvidenceStatus.ONE_RUN: "The result rests on one run and has not been repeated.",
    EvidenceStatus.PAIRED: "The result rests on a paired comparison and has not been replicated.",
    EvidenceStatus.REPLICATED: "The record marks this result as replicated.",
}
_RANK = {None: 0, EvidenceStatus.UNTESTED: 0, EvidenceStatus.ONE_RUN: 1, EvidenceStatus.PAIRED: 2,
         EvidenceStatus.REPLICATED: 3}


class Section(StrEnum):
    QUESTION = "Question"
    ANSWER = "Answer"
    EVIDENCE = "Evidence"
    LIMITS = "What does not hold"
    OPEN = "Open"
    REPRODUCE = "How to reproduce"


@dataclass(frozen=True, slots=True)
class Sentence:
    """One paragraph of the draft with everything it rests on.

    ``notebook_block`` names the block of a claim that a person's own pin speaks against. Such a
    sentence is in no record entry, and ``entry_ids`` then holds the identity of the pin.
    """

    id: str
    section: Section
    text: str
    entry_ids: tuple[str, ...]
    sources: tuple[Source, ...] = ()
    numbers: tuple[Bound, ...] = ()
    measure: Measure | None = None
    proof: ProofLine | None = None
    notebook_block: str | None = None

    @property
    def basis(self) -> str:
        """Changes when the sentence, an entry or a cited file changes."""
        value = [self.text, self.entry_ids, [asdict(source) for source in self.sources]]
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class HeldBack:
    """A claim that is not in the draft. ``detail`` names the number, file or entry at fault."""

    id: str
    entry_id: str
    title: str
    text: str
    reason: HoldReason
    detail: str
    # Only the person at this Mac may read the text of a private entry, whatever else held it back.
    private: bool
    notebook_block: str | None = None


@dataclass(frozen=True, slots=True)
class ProofLine:
    """What the Lean source shows about one declaration, and what Lean said when it checked this very source."""

    name: str
    file: str
    line: int
    state: str
    via: tuple[str, ...]
    statement: str = ""
    lean_version: str = ""
    axioms: tuple[str, ...] = ()

    @classmethod
    def from_wire(cls, value: Mapping[str, Any]) -> ProofLine:
        """A page made before Lean's answer was kept has neither a version nor axioms."""
        return cls(**{**value, "via": tuple(value["via"]), "axioms": tuple(value.get("axioms", ()))})

    @property
    def checked(self) -> bool:
        return bool(self.lean_version)

    @property
    def rests_on(self) -> str:
        if not self.axioms:
            return "no axioms"
        named = _joined([f"`{axiom}`" for axiom in self.axioms])
        return f"{'axiom' if len(self.axioms) == 1 else 'axioms'} {named}"


@dataclass(frozen=True, slots=True)
class Draft:
    title: str
    question_id: str | None
    record_revision: int
    sentences: tuple[Sentence, ...]
    held: tuple[HeldBack, ...]

    @property
    def digest(self) -> str:
        value = [self.title, [sentence.basis for sentence in self.sentences], [asdict(h) for h in self.held]]
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    def section(self, name: Section) -> tuple[Sentence, ...]:
        return tuple(sentence for sentence in self.sentences if sentence.section is name)


def _sentence_id(root: str, role: str) -> str:
    return "ws-" + hashlib.sha256(f"{root}\n{role}".encode()).hexdigest()[:24]


def _unbound(cited: Iterable[CitedFile], numbers: str) -> tuple[HoldReason, str]:
    """A number is called absent only when every cited file was read whole."""
    unread = number_problem(cited)
    return (HoldReason.NUMBER_NOT_IN_EVIDENCE, numbers) if unread is None else (unread[0], f"{unread[1]}: {numbers}")


def _as_sentence(text: str) -> str:
    text = " ".join(text.split())
    return text if text.endswith((".", "!", "?")) else text + "."


def _title(item: RecordEntry) -> str:
    return "a private entry" if item.private else item.entry.title


def _joined(items: Sequence[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


class _Composer:
    def __init__(self, record: Record, files: CitedFiles, proofs: Sequence[ProofLine]) -> None:
        self.record, self.files, self.proofs = record, files, proofs
        self.by_id = {item.id: item for item in record.entries}
        self.sentences: list[Sentence] = []
        self.held: list[HeldBack] = []
        self.contradicted = {
            entry_id: item
            for item in record.entries if item.lifecycle is RecordLifecycleStatus.ACTIVE
            for entry_id in contradicted_by(item.entry)
        }

    def root(self, item: RecordEntry) -> str:
        """The first version of an entry, so a corrected claim stays the same sentence."""
        seen = {item.id}
        while (older := item.entry.supersedes_entry_id) in self.by_id and older not in seen:
            assert older is not None
            seen.add(older)
            item = self.by_id[older]
        return item.id

    def hold(self, item: RecordEntry, role: str, text: str, reason: HoldReason, detail: str = "") -> None:
        self.held.append(
            HeldBack(_sentence_id(self.root(item), role), item.id, item.entry.title, text, reason, detail, item.private)
        )

    def hold_unbound(
        self, item: RecordEntry, role: str, text: str, cited: Iterable[CitedFile], unbound: str
    ) -> None:
        self.hold(item, role, text, *_unbound(cited, unbound))

    def standing(self, item: RecordEntry) -> tuple[HoldReason, str] | None:
        """What the record itself says against an entry, before any file is opened."""
        if item.lifecycle is RecordLifecycleStatus.WITHDRAWN:
            return HoldReason.WITHDRAWN, item.check.withdrawal_reason or ""
        if item.lifecycle is RecordLifecycleStatus.SUPERSEDED:
            newer = [self.by_id[entry_id] for entry_id in item.check.superseded_by if entry_id in self.by_id]
            return HoldReason.SUPERSEDED, ", ".join(map(_title, newer))
        if (other := self.contradicted.get(item.id)) is not None:
            return HoldReason.CONTRADICTED, _title(other)
        if item.tagged_private:
            return HoldReason.PRIVATE_SOURCE, ""
        if item.entry.evidence_status is EvidenceStatus.UNTESTED:
            return HoldReason.UNTESTED, ""
        if item.entry.kind is EntryKind.WALKTHROUGH and item.walkthrough is None:
            if any(a.status is ArtifactIntegrityStatus.DRIFTED for a in item.check.artifact_integrity.artifacts):
                return HoldReason.DOCUMENT_CHANGED, ""
            return HoldReason.EVIDENCE_MISSING, item.entry.walkthrough_document_ref or ""
        return None

    def admit(
        self, item: RecordEntry, role: str, section: Section, text: str, cited: Sequence[CitedFile],
        *, template: str = "{}", derived: Iterable[Fact] = (), extra: Callable[[str], str | None] | None = None,
        measure: Measure | None = None,
    ) -> bool:
        """Add one claim if every file it cites stands and holds every number it prints."""
        text = _as_sentence(text)
        problem = next((file for file in cited if file.problem is not None), None)
        if not cited:
            self.hold(item, role, text, HoldReason.NO_EVIDENCE)
            return False
        if problem is not None:
            assert problem.problem is not None
            self.hold(item, role, text, problem.problem, problem.ref)
            return False
        numbers, unbound = hold_numbers(text, [*derived, *(fact for file in cited for fact in file.facts)])
        if unbound is not None:
            self.hold_unbound(item, role, text, cited, unbound)
            return False
        if extra is not None and (open_step := extra(text)) is not None:
            self.hold(item, role, text, HoldReason.PROOF_OPEN, open_step)
            return False
        sources = tuple(dict.fromkeys(file.source for file in cited if file.source is not None))
        self.sentences.append(Sentence(
            _sentence_id(self.root(item), role), section, template.format(text), (item.id,), sources, numbers, measure,
        ))
        return True

    def note(
        self, item: RecordEntry, role: str, section: Section, text: str, sources: tuple[Source, ...],
        *, proof: ProofLine | None = None, first: bool = False,
    ) -> None:
        """A sentence about the record itself. It prints no measurement."""
        sentence = Sentence(
            _sentence_id(self.root(item), role), section, text, (item.id,), sources, proof=proof
        )
        self.sentences.insert(0 if first else len(self.sentences), sentence)

    def against(self, item: PinnedAgainst, related: bool) -> None:
        """Evidence against a claim is printed when its file stands, and otherwise left out by name."""
        text, sentence_id = _as_sentence(item.outcome), _sentence_id(item.id, "against")
        source = Source(item.path, item.sha256, item.run_id, item.trial_id)
        cited = self.files.pinned(source)
        numbers, unbound = hold_numbers(text, cited.facts)
        if item.withdrawn:
            held = HoldReason.WITHDRAWN, ""
        elif cited.problem is not None:
            held = cited.problem, item.path
        elif not item.claim_stands:
            held = HoldReason.CLAIM_CHANGED, ""
        elif not related:
            held = HoldReason.OTHER_SUBJECT, item.path
        elif unbound is not None:
            held = _unbound((cited,), unbound)
        else:
            self.sentences.append(Sentence(
                sentence_id, Section.LIMITS, f"{item.lead} {text}", (item.id,), (source,), numbers,
                notebook_block=item.block_id,
            ))
            return
        self.held.append(HeldBack(
            sentence_id, item.id, item.lead.rstrip(":"), f"{item.lead} {text}", *held,
            cited.problem is HoldReason.PRIVATE_SOURCE, item.block_id,
        ))

    # One claim

    def proof_step(self, item: RecordEntry) -> Callable[[str], str | None]:
        """A claim that something is proved is refused while its Lean source still has a gap."""
        lines = self.proof_lines(item)

        def check(text: str) -> str | None:
            if not _claims_proof(text):
                return None
            return next((f"{line.name}: {line.state}" for line in lines if line.state != "no_hole"), None)

        return check

    def proof_lines(self, item: RecordEntry) -> tuple[ProofLine, ...]:
        cited = {citation.artifact_ref for citation in item.entry.citations}
        named = item.entry.title + " " + item.entry.claim + " " + " ".join(item.entry.entities)
        return tuple(
            line for line in self.proofs
            if line.file in cited and re.search(rf"(?<![\w.]){re.escape(line.name)}(?![\w])", named)
        )

    def claim(self, item: RecordEntry, section: Section, template: str = "{}") -> bool:
        if (against := self.standing(item)) is not None:
            self.hold(item, "claim", _as_sentence(item.entry.claim), *against)
            return False
        cited = self.files.all(item.entry.citations)
        shown = self.admit(item, "claim", section, item.entry.claim, cited,
                           template=template, extra=self.proof_step(item))
        # The gap that keeps a claim out is itself a fact about the file, and a reader needs it.
        if all(file.problem is None for file in cited):
            sources = tuple(dict.fromkeys(file.source for file in cited if file.source is not None))
            for line in self.proof_lines(item):
                self.note(item, f"proof:{line.name}", *_proof_sentence(line), sources, proof=line)
        return shown

    # One walk-through

    def walkthrough(self, item: RecordEntry, walk: CompiledWalkthrough, lead: bool) -> bool:
        refs = {
            ref.ref_id: RecordCitation(ref.run_id or walk.run_id, ref.artifact_ref, ref.trial_id, ref.revision,
                                       ref.artifact_sha256, ref.excerpt_hash)
            for ref in walk.key_artifacts
        }

        def cited(statement: CitedStatement) -> tuple[CitedFile, ...]:
            return self.files.all(refs[ref] for ref in statement.citation_ref_ids if ref in refs)

        measured = [(index, metric, *self.metric(metric, refs)) for index, metric in enumerate(walk.metrics)]
        differences = [fact for _, _, _, facts in measured for fact in facts if fact.kind is FactKind.DIFFERENCE]
        summary = walk.run_summary
        if _claims_gain(summary.text) and _no_gain(walk.metrics):
            self.hold(item, "summary", _as_sentence(summary.text), HoldReason.CONTRADICTED, "the measured difference")
            shown = False
        else:
            shown = self.admit(item, "summary", Section.ANSWER if lead else Section.EVIDENCE, summary.text,
                               cited(summary), derived=differences)
        for index, metric, files, facts in measured:
            self.measurement(item, index, metric, files, facts)
        for role, section, statements, template in (
            ("ruled-out", Section.LIMITS, walk.ruled_out, "Ruled out: {}"),
            ("anomaly", Section.LIMITS, walk.anomalies_or_failures, "{}"),
            ("open", Section.OPEN, walk.open_questions, "{}"),
            ("next", Section.OPEN, (walk.recommended_next_action,), "Next: {}"),
        ):
            for index, statement in enumerate(statements):
                self.admit(item, f"{role}:{index}", section, statement.text, cited(statement), template=template)
        return shown

    def metric(
        self, metric: MetricComparison, refs: Mapping[str, RecordCitation]
    ) -> tuple[tuple[CitedFile, ...], tuple[Fact, ...]]:
        operands = [
            value for value in (metric.observed, metric.control, metric.floor)
            if value.status is MetricAvailability.MEASURED
        ]
        files = self.files.all(
            refs[value.citation_ref_id] for value in operands if value.citation_ref_id in refs
        )
        differences = [
            Fact(metric.observed.value - other.value, FactKind.DIFFERENCE, "", f"{metric.name}, observed minus {name}")
            for name, other in (("control", metric.control), ("floor", metric.floor))
            if metric.observed.value is not None and other.value is not None
        ]
        return files, tuple(differences)

    def measurement(
        self, item: RecordEntry, index: int, metric: MetricComparison, files: tuple[CitedFile, ...],
        differences: tuple[Fact, ...],
    ) -> None:
        role, name = f"metric:{index}", metric.name.replace("_", " ").replace("held out", "held-out")
        if metric.observed.value is None:
            why = f" ({metric.observed.reason})" if metric.observed.reason else ""
            self.note(item, role, Section.LIMITS, f"{name[:1].upper()}{name[1:]} was not measured{why}.", ())
            return
        # The operands must stand in the files; the difference is this module's own subtraction.
        operands = " ".join(display(value.value) for value in (metric.observed, metric.control, metric.floor)
                            if value.value is not None)
        _, unbound = hold_numbers(operands, [fact for file in files for fact in file.facts])
        result = measure(metric, [fact for file in files for fact in file.facts])
        text = result.sentence()
        if unbound is not None and files and all(file.problem is None for file in files):
            self.hold_unbound(item, role, text, files, unbound)
            return
        self.admit(item, role, Section.EVIDENCE, text, files, derived=differences, measure=result)
        for label, value in (("control", metric.control), ("floor", metric.floor)):
            if value.value is None and value.reason:
                self.note(item, f"{role}:{label}", Section.LIMITS,
                          f"No {label} was measured for {name} ({value.reason}).", ())


def _denied(text: str, word: re.Match[str]) -> bool:
    """Whether a negation stands within a few words before WORD, in the same clause."""
    return _NOT.search(_NEXT_CLAUSE.split(text[:word.start()])[-1]) is not None


def _claims_gain(text: str) -> bool:
    return any(not _denied(text, word) for word in _GAIN.finditer(text))


def _claims_proof(text: str) -> bool:
    """The verb decides where there is one. Without one, naming a proof or theorem is a claim unless it is denied."""
    said = list(_PROVES.finditer(text)) or list(_PROOF.finditer(text))
    return any(not _denied(text, word) for word in said)


def _no_gain(metrics: Sequence[MetricComparison]) -> bool:
    """Every measured comparison with a control went the wrong way or nowhere."""
    gains = [
        (metric.observed.value - metric.control.value) * (1 if metric.higher_is_better else -1)
        for metric in metrics if metric.observed.value is not None and metric.control.value is not None
    ]
    return bool(gains) and max(gains) <= 0


def _proof_sentence(line: ProofLine) -> tuple[Section, str]:
    name, place = f"`{line.name}`", f"`{line.file}`"
    via = _joined([f"`{step}`" for step in line.via]) if line.via else "a step"
    match line.state:
        case "no_hole" if line.checked:
            uses = f"the {line.rests_on}" if line.axioms else line.rests_on
            return Section.EVIDENCE, f"Lean {line.lean_version} checked {name} in {place}. The proof uses {uses}."
        case "no_hole":
            return Section.EVIDENCE, f"In {place}, {name} has no open step in its source. It was not compiled here."
        case "open":
            return Section.LIMITS, f"In {place}, {name} still has an open step."
        case "rests_on_open":
            return Section.LIMITS, f"In {place}, {name} rests on {via}, still open."
        case "assumed":
            return Section.LIMITS, f"In {place}, {name} is assumed, not proved."
        case "rests_on_assumed":
            return Section.LIMITS, f"In {place}, {name} rests on {via}, assumed and not proved."
        case _:
            return Section.LIMITS, f"In {place}, the proof state of {name} could not be read."


def _question(record: Record, question_id: str | None) -> RecordEntry | None:
    questions = record.questions()
    if question_id is not None:
        found = next((item for item in questions if item.id == question_id), None)
        if found is None:
            raise WriteupError(WriteupErrorCode.QUESTION_MISSING, "select", "no active question has this identity")
        return found
    if len(questions) > 1:
        raise WriteupError(WriteupErrorCode.QUESTION_REQUIRED, "select", f"{len(questions)} active questions")
    return questions[0] if questions else None


def _current(related: Sequence[RecordEntry]) -> tuple[RecordEntry, ...]:
    """Leave out an old version whose correction is here too: the correction carries the claim."""
    here = {item.id for item in related}
    return tuple(
        item for item in related
        if item.lifecycle is not RecordLifecycleStatus.SUPERSEDED or not here.intersection(item.check.superseded_by)
    )


def _order(item: RecordEntry) -> tuple[int, int, int]:
    """The best supported and then the newest first."""
    return (item.entry.kind is not EntryKind.WALKTHROUGH, -_RANK[item.entry.evidence_status], -item.entry.seq)


def _reproduce(composer: _Composer, used: Sequence[RecordEntry], first: RecordEntry) -> None:
    sources = tuple(dict.fromkeys(source for sentence in composer.sentences for source in sentence.sources))
    runs = sorted({source.run_id for source in sources if source.run_id})
    builds = sorted({item.entry.build.commit_sha for item in used if item.entry.build.commit_sha is not None})
    names = _joined([f"`{run}`" for run in runs])
    text = f"The runs are {names}." if len(runs) > 1 else f"The run is {names}."
    text += (
        f" The code is at commit {_joined([f'`{build[:12]}`' for build in builds])}." if builds
        else " The record names no commit for the code."
    )
    composer.note(first, "runs", Section.REPRODUCE, text, ())
    paths = _joined([f"`{path}`" for path in sorted({source.path for source in sources})])
    measured = any(sentence.numbers for sentence in composer.sentences)
    lead = "Every number above was read or counted from" if measured else "The evidence is in"
    composer.note(first, "files", Section.REPRODUCE, f"{lead} {paths}.", sources)


def compose(
    record: Record, files: CitedFiles, proofs: Sequence[ProofLine], pinned: Sequence[PinnedAgainst],
    question_id: str | None = None,
) -> Draft:
    """The same record, files, pins and question always give the same draft."""
    question = _question(record, question_id)
    related = _current(record.related(question))
    composer = _Composer(record, files, proofs)
    if question is not None:
        composer.note(question, "question", Section.QUESTION, _as_sentence(question.entry.claim), ())

    by_kind = {kind: [item for item in related if item.entry.kind is kind] for kind in EntryKind}
    leading: RecordEntry | None = None
    for item in sorted((*by_kind[EntryKind.WALKTHROUGH], *by_kind[EntryKind.FINDING]), key=_order):
        section = Section.ANSWER if leading is None else Section.EVIDENCE
        if item.walkthrough is None:
            shown = composer.claim(item, section)
        elif (against := composer.standing(item)) is not None:
            composer.hold(item, "summary", _as_sentence(item.entry.claim), *against)
            shown = False
        else:
            shown = composer.walkthrough(item, item.walkthrough, leading is None)
        if shown and leading is None:
            leading = item
    for item in by_kind[EntryKind.DEAD_END]:
        composer.claim(item, Section.LIMITS, "Tried without success: {}")
    for item in by_kind[EntryKind.DECISION]:
        composer.claim(item, Section.OPEN, "Decided: {}")
    for item in by_kind[EntryKind.STANDARD_NOTE]:
        composer.claim(item, Section.REPRODUCE)
    for item in by_kind[EntryKind.HYPOTHESIS]:
        if (against := composer.standing(item)) is not None:
            composer.hold(item, "claim", _as_sentence(item.entry.claim), *against)
        else:
            composer.note(item, "asked", Section.OPEN, f"Also asked: {_as_sentence(item.entry.claim)}", ())

    supported = [sentence for sentence in composer.sentences if sentence.sources]
    if not supported:
        raise WriteupError(
            WriteupErrorCode.NOTHING_TO_WRITE, "compose", f"{len(composer.held)} claims, none with standing evidence"
        )
    anchor = question or composer.by_id[supported[0].entry_ids[0]]
    if leading is None:
        composer.note(anchor, "no-answer", Section.ANSWER, "The record does not support an answer yet.", ())
    else:
        rests_on = next(sentence.sources for sentence in supported if leading.id in sentence.entry_ids)
        status = leading.entry.evidence_status
        # A run count says nothing about a proof. Its own state stands in the evidence.
        if status in _STRENGTH and not all(source.path.endswith(".lean") for source in rests_on):
            composer.note(leading, "strength", Section.LIMITS, _STRENGTH[status], rests_on, first=True)
    unsaid = [pin for pin in pinned if not said_by_record(pin, related)]
    for pin in unsaid:
        composer.against(pin, question is None or pin.concerns((*related, question)))
    failed_pin = any(pin.relation is Against.FAILED for pin in unsaid)
    for role, text in (
        ("no-dead-end", _failed_attempts(record, question, failed_pin)), ("elsewhere", _elsewhere(record, question)),
    ):
        if text is not None:
            composer.note(anchor, role, Section.LIMITS, text, ())
    if composer.held:
        composer.note(anchor, "held", Section.LIMITS, _held_sentence(composer.held), ())
    _reproduce(composer, [composer.by_id[entry_id] for sentence in supported for entry_id in sentence.entry_ids],
               anchor)
    return Draft(
        (question or leading or anchor).entry.title, None if question is None else question.id, record.revision,
        _placed(composer.sentences), tuple(composer.held),
    )


def _held_sentence(held: Sequence[HeldBack]) -> str:
    """The page can leave this Mac without the list, so the sentence itself says why."""
    found = {item.reason for item in held}
    reasons = ", ".join(hold_words(reason) for reason in HoldReason if reason in found)
    return f"One more claim is left out ({reasons})." if len(held) == 1 else (
        f"Another {len(held)} claims are left out ({reasons})."
    )


def _elsewhere(record: Record, question: RecordEntry | None) -> str | None:
    """How many claims on record belong to other questions. Failed attempts have their own sentence."""
    if question is None:
        return None
    here = {item.id for item in record.related(question)} | {question.id}
    count = sum(
        item.id not in here and item.lifecycle is RecordLifecycleStatus.ACTIVE
        and item.entry.kind not in (EntryKind.DEAD_END, EntryKind.HYPOTHESIS)
        for item in record.related(None)
    )
    if not count:
        return None
    return "One claim on record names no subject of this question." if count == 1 else (
        f"{count} claims on record name no subject of this question."
    )


def _failed_attempts(record: Record, question: RecordEntry | None, pinned: bool) -> str | None:
    """A failed attempt filed without this question's subject is still on record, and the reader is told."""
    here = {item.id for item in record.related(question)}
    attempts = [item for item in record.related(None) if item.entry.kind is EntryKind.DEAD_END]
    elsewhere = sum(item.id not in here for item in attempts)
    if elsewhere:
        return "One failed attempt on record names no subject of this question." if elsewhere == 1 else (
            f"{elsewhere} failed attempts on record name no subject of this question."
        )
    return None if attempts or pinned else "No failed attempt is on record."


def _placed(sentences: Sequence[Sentence]) -> tuple[Sentence, ...]:
    """Reading order, with one paragraph for one identity."""
    seen: dict[str, int] = {}
    unique = []
    for sentence in sentences:
        seen[sentence.id] = seen.get(sentence.id, 0) + 1
        repeat = seen[sentence.id]
        unique.append(sentence if repeat == 1 else replace(sentence, id=f"{sentence.id}-{repeat}"))
    order = list(Section)
    return tuple(sorted(unique, key=lambda sentence: order.index(sentence.section)))
