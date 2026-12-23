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
]

_LEDGER = "revisions.json"
_MAX_ENTRIES = LIMITS.notebook_evidence_max_entries
_MAX_BYTES = LIMITS.notebook_evidence_max_bytes
_MAX_INPUTS = LIMITS.notebook_evidence_max_inputs


class EvidenceRelation(StrEnum):
    """What a pin says about its claim."""

    SUPPORTING = "supporting"
    CONTRARY = "contrary"
    FAILED = "failed"


class EvidenceStatus(StrEnum):
    CURRENT = "current"
    # The file still matches its digest, and no revision holds a copy of it.
    UNPINNED = "unpinned"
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
    ) -> EvidencePin:
        if kind not in {"informal", "experiment", "formal"}:
            raise EvidenceError("unknown evidence kind")
        if relation not in tuple(EvidenceRelation):
            raise EvidenceError("unknown evidence relation")
        said = {"author": author, "locator": locator, "method": method, "outcome": outcome}
        missing = [name for name, value in said.items() if not isinstance(value, str) or not value.strip()]
        if missing:
            raise EvidenceError(f"missing: {', '.join(missing)}")
        if len(inputs) > _MAX_INPUTS or len(set(inputs)) != len(inputs):
            raise EvidenceError("invalid evidence inputs")
        if len(affected_blocks) > _MAX_INPUTS:
            raise EvidenceError("too many affected blocks")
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
            return self._append(directory, revisions, pin, source)

    def import_record(
        self,
        block_id: str,
        *,
        source_path: str,
        affected_blocks: Sequence[str] = (),
        inputs: Sequence[str] = (),
    ) -> EvidencePin:
        """Pin an explicitly selected, serialized ResearchEntry with its original grade."""
        from .research_record import ResearchEntry, ResearchRecordError

        data = self._source(source_path)
        try:
            raw = json.loads(data)
            entry = ResearchEntry.from_stored(raw, expected_seq=raw["seq"])
        except (ValueError, KeyError, TypeError, ResearchRecordError) as exc:
            raise EvidenceError("invalid legacy research entry") from exc
        citation = entry.citations[0] if entry.citations else None
        return self.promote(
            block_id,
            source_path=source_path,
            locator=entry.entry_id,
            author=entry.author_role,
            method="imported research record",
            outcome=entry.claim,
            kind="experiment" if entry.evidence_status is not None else "informal",
            run_id=citation.run_id if citation is not None else "",
            trial_id=(citation.trial_id or "") if citation is not None else "",
            empirical_grade=entry.evidence_status.value
            if entry.evidence_status is not None
            else "",
            affected_blocks=affected_blocks,
            inputs=inputs,
            expected_source_digest=_digest(data),
        )

    def pins(self) -> tuple[EvidencePin, ...]:
        return tuple(revision.pin for revision in self._revisions())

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
            return self._append(directory, revisions, _withdrawn(previous.pin), previous.source)

    def status(self, pin: EvidencePin) -> EvidenceStatus:
        pins = self.pins()
        if pin not in pins:
            return EvidenceStatus.MISSING
        return self._status(pin, _latest_pins(pins), _copied_digests(pins))

    def statuses(self) -> tuple[tuple[EvidencePin, EvidenceStatus], ...]:
        """Every revision with its status, from one read of the ledger."""
        pins = self.pins()
        latest, copied = _latest_pins(pins), _copied_digests(pins)
        return tuple((pin, self._status(pin, latest, copied)) for pin in pins)

    def affected(self) -> dict[str, tuple[EvidencePin, ...]]:
        affected: dict[str, list[EvidencePin]] = {}
        for pin, status in self.statuses():
            if status in {EvidenceStatus.STALE, EvidenceStatus.MISSING}:
                for anchor in pin.affected_blocks:
                    affected.setdefault(anchor, []).append(pin)
        return {anchor: tuple(pins) for anchor, pins in affected.items()}

    def _status(
        self, pin: EvidencePin, latest: Mapping[str, EvidencePin], copied: Container[str]
    ) -> EvidenceStatus:
        if latest[pin.evidence_id].withdrawn:
            return EvidenceStatus.WITHDRAWN
        if latest[pin.evidence_id] != pin:
            return EvidenceStatus.SUPERSEDED
        project = self.project.read()
        if project.project_id != pin.project_id:
            return EvidenceStatus.MISSING
        blocks = {block.id: block for page in project.pages for block in page.blocks}
        changed = False
        for anchor, digest in pin.block_digests:
            if anchor not in blocks:
                return EvidenceStatus.MISSING
            changed |= claim_digest(blocks[anchor]) != digest
        for path, digest in ((pin.source_path, pin.source_digest), *pin.inputs):
            try:
                changed |= self.measure(path).digest != digest
            except SourceChanging:
                changed = True
            except EvidenceError:
                return EvidenceStatus.MISSING
        if changed:
            return EvidenceStatus.STALE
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
                raw["schema"] != "synth.notebook-evidence.v1"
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
        return _json(
            {
                "schema": "synth.notebook-evidence.v1",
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
