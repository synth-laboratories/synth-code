"""Private, offline evidence revisions and dependency inspection (SUB-871)."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import stat
from collections.abc import Container, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum

from .credential_files import one_look_at_homes
from .limits import LIMITS
from .notebook_evidence_source import (
    EVIDENCE_DIRECTORY,
    EvidenceError,
    EvidenceSources,
    SourceChanging,
    SourceFile,
)
from .notebook_lock import let_go
from .notebook_project import (
    Block,
    NotebookProject,
    ProjectError,
    ProjectErrorCode,
    ProjectSnapshot,
    _open_root,
    _read,
    _write,
    new_id,
)

__all__ = [
    "EvidenceError",
    "EvidencePin",
    "EvidenceRelation",
    "EvidenceStatus",
    "EvidenceStore",
    "claim_digest",
    "decision_relation",
]

_LEDGER = "revisions.json"
_SCHEMA_V1 = "synth.notebook-evidence.v1"
_SCHEMA_V2 = "synth.notebook-evidence.v2"
_V1_RELATIONS = frozenset({"supporting", "contrary", "failed"})
_MAX_ENTRIES = LIMITS.notebook_evidence_max_entries
_MAX_BYTES = LIMITS.notebook_evidence_max_bytes
_MAX_INPUTS = LIMITS.notebook_evidence_max_inputs


class EvidenceRelation(StrEnum):
    """What a pin says about its claim."""

    SUPPORTING = "supporting"
    CONTRARY = "contrary"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"
    NEUTRAL = "neutral"  # Earlier comparison receipts retain their original wire value.
    NEEDS_REVIEW = "needs_review"  # Read-only projection of a conflicting legacy pin.


_DECISION_RELATIONS: Mapping[str, EvidenceRelation] = {
    "keep": EvidenceRelation.SUPPORTING,
    "supporting": EvidenceRelation.SUPPORTING,
    "reject": EvidenceRelation.CONTRARY,
    "contrary": EvidenceRelation.CONTRARY,
    "inconclusive": EvidenceRelation.INCONCLUSIVE,
    "open": EvidenceRelation.INCONCLUSIVE,
    "failed_attempt": EvidenceRelation.FAILED,
    "failed": EvidenceRelation.FAILED,
}


def decision_relation(decision: str) -> EvidenceRelation:
    """Map an explicit experiment or review decision to its canonical EvidenceRelation.

    Preserves inconclusive and failed-attempt outcomes distinct from contrary refutations.
    """
    if not isinstance(decision, str) or decision not in _DECISION_RELATIONS:
        raise EvidenceError(f"unknown evidence decision: {decision}")
    return _DECISION_RELATIONS[decision]


class EvidenceStatus(StrEnum):
    CURRENT = "current"
    # The file still matches its digest, and no revision holds a copy of it.
    UNPINNED = "unpinned"
    # The file is large, and was not read since it last changed. Only `current` answers this.
    NOT_COMPARED = "not_compared"
    STALE = "stale"
    MISSING = "missing"
    SUPERSEDED = "superseded"
    WITHDRAWN = "withdrawn"


@dataclass(frozen=True, slots=True)
class EvidencePin:
    evidence_id: str
    revision: str
    parent_revision: str | None
    project_id: str
    project_revision: str
    block_id: str
    claim: str
    affected_blocks: tuple[str, ...]
    block_digests: tuple[tuple[str, str], ...]
    source_path: str
    locator: str
    source_digest: str
    inputs: tuple[tuple[str, str], ...]
    author: str
    kind: str
    method: str
    outcome: str
    relation: str
    run_id: str
    trial_id: str
    empirical_grade: str
    review: str
    decision: str
    created_at: str
    withdrawn: bool = False
    claim_start: int | None = None
    # Size of a file recorded by digest and path because this revision could not copy it.
    reference_bytes: int | None = None

    @property
    def comparison_decision(self) -> bool:
        """Only the comparison writers own these decisions. Other reviews are free text."""
        return (
            self.kind == "experiment"
            and self.method in {"multi-run comparison", "saved Craftax paired comparison"}
            and self.decision in {"keep", "reject", "inconclusive", "failed_attempt"}
        )


@dataclass(frozen=True, slots=True)
class _Revision:
    pin: EvidencePin
    snapshot: bytes | None

    @property
    def source(self) -> SourceFile:
        size = self.pin.reference_bytes if self.snapshot is None else len(self.snapshot)
        assert size is not None  # The ledger refuses to load any other pair.
        return SourceFile(self.pin.source_digest, size, self.snapshot)





def selected_claim(text: str, selection: dict | None) -> tuple[str, int | None]:
    """Bind a passage to code-point offsets, including when the wording repeats."""
    if selection is None:
        return text, None
    if not isinstance(selection, dict) or set(selection) != {"start", "end", "excerpt"}:
        raise EvidenceError("invalid claim selection")
    start, end = selection["start"], selection["end"]
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text):
        raise EvidenceError("invalid claim range")
    excerpt = text[start:end]
    if excerpt != selection["excerpt"] or not excerpt.strip():
        raise EvidenceError("claim selection changed")
    return excerpt, start if excerpt != text else None


class EvidenceStore:
    """Each explicit promotion appends a revision. Reads leave the folder unchanged."""

    def __init__(self, project: NotebookProject):
        self.project = project
        self.project_id = project.read().project_id
        self._sources = EvidenceSources(project.root)

    def promote(
        self,
        block_id: str,
        *,
        source_path: str,
        locator: str,
        author: str,
        method: str,
        outcome: str,
        kind: str = "informal",
        inputs: Sequence[str] = (),
        relation: str = EvidenceRelation.SUPPORTING,
        evidence_id: str | None = None,
        expected_revision: str | None = None,
        run_id: str = "",
        trial_id: str = "",
        empirical_grade: str = "",
        review: str = "",
        decision: str = "",
        affected_blocks: Sequence[str] = (),
        expected_source_digest: str | None = None,
        claim_selection: dict | None = None,
        expected_project_revision: str | None = None,
        expected_inputs: Sequence[tuple[str, str]] | None = None,
        idempotency_key: str | None = None,
    ) -> EvidencePin:
        if kind not in {"informal", "experiment", "formal"}:
            raise EvidenceError("unknown evidence kind")
        if relation not in tuple(EvidenceRelation) or relation == EvidenceRelation.NEEDS_REVIEW:
            raise EvidenceError("unknown evidence relation")
        said = {"author": author, "locator": locator, "method": method, "outcome": outcome}
        missing = [name for name, value in said.items() if not isinstance(value, str) or not value.strip()]
        if missing:
            raise EvidenceError(f"missing: {', '.join(missing)}")
        if len(inputs) > _MAX_INPUTS or len(set(inputs)) != len(inputs):
            raise EvidenceError("invalid evidence inputs")
        if len(affected_blocks) > _MAX_INPUTS:
            raise EvidenceError("too many affected blocks")
        normalized_idem: str | None = None
        if idempotency_key is not None:
            if (
                not isinstance(idempotency_key, str)
                or "\x00" in idempotency_key
                or not idempotency_key.strip()
                or len(idempotency_key) > 256
            ):
                raise EvidenceError("invalid idempotency_key")
            if evidence_id is not None or expected_revision is not None:
                raise EvidenceError("idempotency_key cannot combine with evidence_id or expected_revision")
            normalized_idem = idempotency_key.strip()
        snapshot = self.project.read()
        if expected_project_revision is not None and snapshot.revision != expected_project_revision:
            raise EvidenceError("stale claim revision")
        if snapshot.project_id != self.project_id:
            raise EvidenceError("project identity changed")
        blocks = {block.id: block for page in snapshot.pages for block in page.blocks}
        anchors = tuple(dict.fromkeys((block_id, *affected_blocks)))
        if any(anchor not in blocks for anchor in anchors):
            raise EvidenceError("unknown block anchor")
        claim, start = selected_claim(blocks[block_id].text, claim_selection)
        source = self.measure(source_path)
        if expected_source_digest is not None and source.digest != expected_source_digest:
            raise EvidenceError("source differs from reviewed revision")
        input_digests = tuple((path, self.measure(path).digest) for path in inputs)
        if expected_inputs is not None and tuple(expected_inputs) != input_digests:
            raise EvidenceError("inputs differ from reviewed revisions")
        block_digests = tuple((anchor, claim_digest(blocks[anchor])) for anchor in anchors)
        with self._directory(write=True) as directory:
            revisions = self._load(directory)
            if normalized_idem is not None:
                identifier = "ev-" + _digest(
                    _json(["evidence-idempotency-v1", self.project_id, normalized_idem])
                )[:24]
                previous = self._latest(revisions, identifier)
                if previous is not None:
                    existing = previous.pin
                    if existing.withdrawn or (
                        existing.block_id != block_id
                        or existing.claim != claim
                        or existing.affected_blocks != anchors
                        or existing.source_path != source_path
                        or existing.locator != locator
                        or existing.source_digest != source.digest
                        or existing.inputs != input_digests
                        or existing.author != author
                        or existing.kind != kind
                        or existing.method != method
                        or existing.outcome != outcome
                        or existing.relation != relation
                        or existing.run_id != run_id
                        or existing.trial_id != trial_id
                        or existing.empirical_grade != empirical_grade
                        or existing.review != review
                        or existing.decision != decision
                        or existing.claim_start != start
                    ):
                        raise EvidenceError("idempotency_key conflict")
                    return existing
            else:
                identifier = evidence_id or new_id()
                previous = self._latest(revisions, identifier)
                if evidence_id is None and expected_revision is not None:
                    raise EvidenceError("unexpected base revision")
                if evidence_id is not None and (
                    previous is None or previous.pin.revision != expected_revision
                ):
                    raise EvidenceError("stale evidence revision")
                if previous is not None and previous.pin.withdrawn:
                    raise EvidenceError("withdrawn evidence")
            if self.project.read() != snapshot:
                raise EvidenceError("project changed during promotion")
            pin = EvidencePin(
                identifier,
                "",
                expected_revision,
                self.project_id,
                snapshot.revision,
                block_id,
                claim,
                anchors,
                block_digests,
                source_path,
                locator,
                source.digest,
                input_digests,
                author,
                kind,
                method,
                outcome,
                relation,
                run_id,
                trial_id,
                empirical_grade,
                review,
                decision,
                _now(),
                claim_start=start,
            )
            return _display_pin(self._append(directory, revisions, pin, source))

    def import_record(
        self,
        block_id: str,
        *,
        source_path: str,
        affected_blocks: Sequence[str] = (),
        inputs: Sequence[str] = (),
    ) -> EvidencePin:
        """Pin an explicitly selected, serialized ResearchEntry with its original grade and kind."""
        from .research_record import EntryKind, ResearchEntry, ResearchRecordError
        from .research_record import EvidenceStatus as RecordEvidenceStatus

        data = self._source(source_path)
        try:
            raw = json.loads(data)
            entry = ResearchEntry.from_stored(raw, expected_seq=raw["seq"])
        except (ValueError, KeyError, TypeError, ResearchRecordError) as exc:
            raise EvidenceError("invalid legacy research entry") from exc
        citation = entry.citations[0] if entry.citations else None
        tested_grade = (
            entry.evidence_status is not None
            and entry.evidence_status is not RecordEvidenceStatus.UNTESTED
        )
        if entry.kind is EntryKind.WITHDRAWAL:
            pin = self.promote(
                block_id,
                source_path=source_path,
                locator=entry.entry_id,
                author=entry.author_role,
                method="imported research record",
                outcome=entry.claim or entry.withdrawal_reason or "withdrawn",
                kind="informal",
                relation=EvidenceRelation.FAILED,
                run_id="",
                trial_id="",
                empirical_grade="",
                affected_blocks=affected_blocks,
                inputs=inputs,
                expected_source_digest=_digest(data),
            )
            return self.withdraw(pin.evidence_id, pin.revision)
        if entry.kind is EntryKind.DEAD_END:
            relation = EvidenceRelation.FAILED
            kind = "experiment" if tested_grade else "informal"
        elif entry.kind is EntryKind.HYPOTHESIS or entry.evidence_status is RecordEvidenceStatus.UNTESTED:
            relation = EvidenceRelation.INCONCLUSIVE
            kind = "informal"
        else:
            relation = EvidenceRelation.SUPPORTING
            kind = "experiment" if tested_grade else "informal"
        use_run = kind == "experiment" and citation is not None
        return self.promote(
            block_id,
            source_path=source_path,
            locator=entry.entry_id,
            author=entry.author_role,
            method="imported research record",
            outcome=entry.claim,
            kind=kind,
            relation=relation,
            run_id=citation.run_id if use_run else "",
            trial_id=(citation.trial_id or "") if use_run else "",
            empirical_grade=entry.evidence_status.value
            if entry.evidence_status is not None
            else "",
            affected_blocks=affected_blocks,
            inputs=inputs,
            expected_source_digest=_digest(data),
        )

    def pins(self) -> tuple[EvidencePin, ...]:
        # Never persist the display relation. The original bytes and revision
        # digest must survive a subsequent append, review or withdrawal.
        return tuple(_display_pin(revision.pin) for revision in self._revisions())

    def reopen(self, revision: str) -> bytes | None:
        """The ledger's copy, or None when no revision holds one."""
        revisions = self._revisions()
        for item in revisions:
            if item.pin.revision == revision:
                return _copy(revisions, item.pin)
        raise EvidenceError("unknown evidence revision")

    def withdraw(self, evidence_id: str, expected_revision: str) -> EvidencePin:
        with self._directory(write=True) as directory:
            revisions = self._load(directory)
            previous = self._latest(revisions, evidence_id)
            if (
                previous is None
                or previous.pin.revision != expected_revision
                or previous.pin.withdrawn
            ):
                raise EvidenceError("stale or withdrawn evidence revision")
            return _display_pin(self._append(directory, revisions, _withdrawn(previous.pin), previous.source))

    def status(self, pin: EvidencePin) -> EvidenceStatus:
        pins = self.pins()
        if pin not in pins:
            return EvidenceStatus.MISSING
        return self._status(pin, _latest_pins(pins), _copied_digests(pins), self.project.read())

    def statuses(self, *, revisions: Container[str] | None = None) -> tuple[tuple[EvidencePin, EvidenceStatus], ...]:
        """Check selected sources against the full history, including later withdrawals."""
        pins = self.pins()
        latest, copied, now = _latest_pins(pins), _copied_digests(pins), self.project.read()
        with one_look_at_homes():
            return tuple(
                (pin, self._status(pin, latest, copied, now))
                for pin in pins if revisions is None or pin.revision in revisions
            )

    def current(
        self, snapshot: ProjectSnapshot, block_ids: Container[str]
    ) -> tuple[tuple[EvidencePin, EvidenceStatus], ...]:
        """The evidence that stands for BLOCK_IDS of SNAPSHOT. It waits for no large file."""
        pins = self.pins()
        latest, copied = _latest_pins(pins), _copied_digests(pins)
        standing = [pin for pin in latest.values() if pin.block_id in block_ids and not pin.withdrawn]
        if not standing:
            return ()
        with one_look_at_homes():
            return tuple((pin, self._status(pin, latest, copied, snapshot, reads_large=False)) for pin in standing)

    def affected(self) -> dict[str, tuple[EvidencePin, ...]]:
        affected: dict[str, list[EvidencePin]] = {}
        for pin, status in self.statuses():
            if status in {EvidenceStatus.STALE, EvidenceStatus.MISSING}:
                for anchor in pin.affected_blocks:
                    affected.setdefault(anchor, []).append(pin)
        return {anchor: tuple(pins) for anchor, pins in affected.items()}

    def _status(
        self,
        pin: EvidencePin,
        latest: Mapping[str, EvidencePin],
        copied: Container[str],
        project: ProjectSnapshot,
        *,
        reads_large: bool = True,
    ) -> EvidenceStatus:
        if latest[pin.evidence_id].withdrawn:
            return EvidenceStatus.WITHDRAWN
        if latest[pin.evidence_id] != pin:
            return EvidenceStatus.SUPERSEDED
        if project.project_id != pin.project_id:
            return EvidenceStatus.MISSING
        anchors = {anchor for anchor, _ in pin.block_digests}
        blocks = {block.id: block for page in project.pages for block in page.blocks if block.id in anchors}
        changed = unread = False
        for anchor, digest in pin.block_digests:
            if anchor not in blocks:
                return EvidenceStatus.MISSING
            changed |= claim_digest(blocks[anchor]) != digest
        for path, digest in ((pin.source_path, pin.source_digest), *pin.inputs):
            try:
                found = self.measure(path) if reads_large else self._sources.known(path)
                unread |= found is None
                changed |= found is not None and found.digest != digest
            except SourceChanging:
                changed = True
            except EvidenceError:
                return EvidenceStatus.MISSING
        if changed:
            return EvidenceStatus.STALE
        if unread:
            return EvidenceStatus.NOT_COMPARED
        return EvidenceStatus.CURRENT if pin.source_digest in copied else EvidenceStatus.UNPINNED

    def measure(self, path: str) -> SourceFile:
        return self._sources.measure(path)

    def _source(self, path: str) -> bytes:
        return self._sources.read(path)

    @contextmanager
    def _directory(self, *, write: bool) -> Iterator[int | None]:
        with _open_root(self.project.notebook_root) as root:
            if write:
                try:
                    os.mkdir(EVIDENCE_DIRECTORY, mode=0o700, dir_fd=root)
                except FileExistsError:
                    # Verify the existing directory through its descriptor below.
                    if not stat.S_ISDIR(
                        os.stat(EVIDENCE_DIRECTORY, dir_fd=root, follow_symlinks=False).st_mode
                    ):
                        raise EvidenceError("evidence directory is unsafe")
            try:
                directory = os.open(
                    EVIDENCE_DIRECTORY, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root
                )
            except FileNotFoundError:
                if write:
                    raise EvidenceError("evidence directory disappeared")
                yield None
                return
            except OSError as exc:
                raise EvidenceError("evidence directory unavailable") from exc
            try:
                metadata = os.fstat(directory)
                if metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
                    raise EvidenceError("evidence directory must be private")
                if write:
                    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                yield directory
            except (OSError, ProjectError) as exc:
                raise EvidenceError("evidence storage operation failed") from exc
            finally:
                let_go(directory)

    def _revisions(self) -> list[_Revision]:
        with self._directory(write=False) as directory:
            return [] if directory is None else self._load(directory)

    def _load(self, directory: int) -> list[_Revision]:
        try:
            data = _read(directory, _LEDGER)
        except ProjectError as exc:
            if exc.code == ProjectErrorCode.MISSING:
                return []
            raise EvidenceError("evidence ledger unreadable") from exc
        try:
            raw = json.loads(data)
            if (
                raw["schema"] not in (_SCHEMA_V1, _SCHEMA_V2)
                or raw["project_id"] != self.project_id
            ):
                raise EvidenceError("wrong evidence schema or project")
            if not isinstance(raw["revisions"], list) or len(raw["revisions"]) > _MAX_ENTRIES:
                raise EvidenceError("invalid ledger size")
            revisions = []
            latest: dict[str, str] = {}
            seen: set[str] = set()
            for item in raw["revisions"]:
                fields = item["pin"]
                for key in ("affected_blocks", "block_digests", "inputs"):
                    fields[key] = tuple(tuple(x) if isinstance(x, list) else x for x in fields[key])
                pin = EvidencePin(**fields)
                stored = item["snapshot"]
                snapshot = None if stored is None else base64.b64decode(stored, validate=True)
                if (
                    pin.project_id != self.project_id
                    or (
                        pin.claim_start is not None
                        and (type(pin.claim_start) is not int or pin.claim_start < 0)
                    )
                    or not _holds_source(pin, snapshot)
                    or _revision_digest(pin) != pin.revision
                    or latest.get(pin.evidence_id) != pin.parent_revision
                    or pin.revision in seen
                ):
                    raise EvidenceError("evidence revision integrity failure")
                latest[pin.evidence_id] = pin.revision
                seen.add(pin.revision)
                revisions.append(_Revision(pin, snapshot))
            return revisions
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise EvidenceError("invalid evidence ledger") from exc

    @staticmethod
    def _latest(revisions: Sequence[_Revision], evidence_id: str) -> _Revision | None:
        return next(
            (item for item in reversed(revisions) if item.pin.evidence_id == evidence_id), None
        )

    def _encoded(self, revisions: Sequence[_Revision]) -> bytes:
        # Older readers assume every other relation supports the claim or fail in
        # paper scope. Refuse at their schema gate, including for withdrawn history.
        legacy = all(item.pin.relation in _V1_RELATIONS for item in revisions)
        return _json(
            {
                "schema": _SCHEMA_V1 if legacy else _SCHEMA_V2,
                "project_id": self.project_id,
                "revisions": [
                    {
                        "pin": _record(item.pin),
                        "snapshot": None
                        if item.snapshot is None
                        else base64.b64encode(item.snapshot).decode("ascii"),
                    }
                    for item in revisions
                ],
            }
        )

    def _append(
        self, directory: int, revisions: list[_Revision], pin: EvidencePin, source: SourceFile
    ) -> EvidencePin:
        """Copy the file while the ledger has room, then record only its size and digest."""
        revision = _sealed(pin, source)
        ledger = [*revisions, revision]
        if len(self._encoded([*ledger, *_withdrawals(ledger)])) > _MAX_BYTES:
            revision = _sealed(pin, replace(source, data=None))
            ledger = [*revisions, revision]
        # Only a withdrawal may use the room every other revision leaves for it.
        needed = ledger if pin.withdrawn else [*ledger, *_withdrawals(ledger)]
        if len(needed) > _MAX_ENTRIES:
            raise EvidenceError("evidence revision limit")
        if len(self._encoded(needed)) > _MAX_BYTES:
            raise EvidenceError("evidence ledger byte limit")
        payload = self._encoded(ledger)
        # Re-read the committed ledger before returning a durable revision.
        _write(directory, _LEDGER, payload)
        if self._load(directory)[-1].pin != revision.pin:
            raise EvidenceError("committed evidence revision changed")
        return revision.pin


def _display_pin(pin: EvidencePin) -> EvidencePin:
    if pin.decision == "inconclusive" and pin.relation == EvidenceRelation.NEUTRAL:
        return pin
    if pin.comparison_decision and pin.relation != decision_relation(pin.decision):
        return replace(pin, relation=EvidenceRelation.NEEDS_REVIEW)
    return pin


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _record(pin: EvidencePin) -> dict[str, object]:
    record = asdict(pin)
    if pin.reference_bytes is None:
        # A ledger without references stays readable by versions that predate them.
        del record["reference_bytes"]
    return record


def _latest_pins(pins: Sequence[EvidencePin]) -> dict[str, EvidencePin]:
    return {pin.evidence_id: pin for pin in pins}


def _copied_digests(pins: Sequence[EvidencePin]) -> frozenset[str]:
    return frozenset(pin.source_digest for pin in pins if pin.reference_bytes is None)


def _copy(revisions: Sequence[_Revision], pin: EvidencePin) -> bytes | None:
    """The copy of a pinned file, which another revision of the same content may hold."""
    return next(
        (
            item.snapshot
            for item in revisions
            if item.snapshot is not None and item.pin.source_digest == pin.source_digest
        ),
        None,
    )


def _holds_source(pin: EvidencePin, snapshot: bytes | None) -> bool:
    if snapshot is None:
        return type(pin.reference_bytes) is int and pin.reference_bytes >= 0
    return pin.reference_bytes is None and _digest(snapshot) == pin.source_digest


def _sealed(pin: EvidencePin, source: SourceFile) -> _Revision:
    pin = replace(pin, reference_bytes=source.size if source.data is None else None)
    return _Revision(replace(pin, revision=_revision_digest(pin)), source.data)


def _withdrawn(pin: EvidencePin) -> EvidencePin:
    return replace(pin, parent_revision=pin.revision, created_at=_now(), withdrawn=True)


def _withdrawals(revisions: Sequence[_Revision]) -> list[_Revision]:
    """The records that would withdraw all remaining evidence without another copy."""
    latest = {item.pin.evidence_id: item for item in revisions}
    return [
        _sealed(_withdrawn(item.pin), replace(item.source, data=None))
        for item in latest.values()
        if not item.pin.withdrawn
    ]


def _revision_digest(pin: EvidencePin) -> str:
    record = _record(replace(pin, revision=""))
    if pin.claim_start is None:
        # Existing full-block receipts predate support for highlighted passages.
        del record["claim_start"]
    return _digest(_json(record))


def claim_digest(block: Block) -> str:
    """Identity of what BLOCK claims: its words and the domain and hypotheses they hold under."""
    # Preserve anchors across moves, collapse, new links and editorial proof sketches.
    # A changed mathematical domain or hypothesis changes what the evidence supports.
    payload = [block.text, block.references]
    metadata = json.loads(block.metadata) if block.metadata else {}
    question = metadata.get("question")
    notes = metadata.get("proof_notes")
    scope = {}
    if isinstance(question, dict) and question.get("assumptions"):
        scope["assumptions"] = question["assumptions"]
    if isinstance(notes, dict):
        scope.update(
            {key: notes[key] for key in ("scope", "quantifiers", "definitions") if notes.get(key)}
        )
    if scope:
        payload.append(scope)
    return _digest(_json(payload))


def _now() -> str:
    return datetime.now(UTC).isoformat()
