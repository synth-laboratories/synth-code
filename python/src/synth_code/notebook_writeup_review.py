"""What Advisor is asked about a draft, and what it may answer (SUB-315).

Advisor reads the sentences, the claims behind them and the values of the cited files. It answers
with findings, each bound to one sentence. A finding is shown beside its sentence and changes
nothing. A draft without a review always says so, with the reason.
"""

from __future__ import annotations

import json
import os
import secrets
import stat
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .limits import LIMITS
from .notebook_writeup_draft import Draft
from .notebook_writeup_evidence import CitedFiles
from .notebook_writeup_record import Record
from .research_record import EntryKind

__all__ = (
    "NotReviewed", "RefusedFinding", "Review", "ReviewCode", "ReviewFinding", "ReviewKind", "WriteupReviewError",
    "load_review", "packet", "read_reply", "save_review",
)

SCHEMA = "synth.writeup-review.v1"
FINDINGS_MAX = LIMITS.notebook_writeup_review_findings_max
REASON_MAX = LIMITS.notebook_writeup_review_reason_chars_max
_REPLY_BYTES = LIMITS.notebook_writeup_review_reply_bytes_max
_STORED_BYTES = LIMITS.notebook_writeup_review_stored_bytes_max
# What one file may add to the request. The place of every printed number is sent besides.
_VALUES_PER_FILE = LIMITS.notebook_writeup_review_values_per_file
_FOLDER = "writeup-reviews"
_FROM_NOTEBOOK = "Evidence against a claim, from the notebook. Its text is not shown."


class ReviewKind(StrEnum):
    UNSUPPORTED = "unsupported"
    STRONGER = "stronger_than_evidence"
    MISSING_LIMIT = "missing_limit"
    MISSING_ATTEMPT = "missing_failed_attempt"


class NotReviewed(StrEnum):
    """Why a draft has no review."""

    NOT_ASKED = "not_asked"
    OFF = "advisor_off"
    UNAVAILABLE = "advisor_unavailable"
    LATE = "advisor_late"
    FAILED = "advisor_failed"
    REPLY_INVALID = "advisor_reply_invalid"


class RefusedFinding(StrEnum):
    """Why one finding of a reply was not shown."""

    FIELDS = "fields"
    KIND = "unknown_kind"
    SENTENCE = "unknown_sentence"
    REASON = "reason"


class ReviewCode(StrEnum):
    REPLY_INVALID = "writeup_review_reply_invalid"
    STORE_UNREADABLE = "writeup_review_unreadable"


class WriteupReviewError(ValueError):
    def __init__(self, code: ReviewCode, stage: str, cause: str) -> None:
        self.code, self.stage, self.cause = code, stage, cause
        super().__init__(f"{code}: {stage}: {cause}")


@dataclass(frozen=True, slots=True)
class ReviewFinding:
    kind: ReviewKind
    sentence_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class Review:
    """``missing`` is None exactly when Advisor's reply was read. ``detail`` is a code, never a reply."""

    draft_digest: str
    missing: NotReviewed | None
    findings: tuple[ReviewFinding, ...] = ()
    refused: tuple[RefusedFinding, ...] = ()
    detail: str = ""

    @property
    def reviewed(self) -> bool:
        return self.missing is None

    def wire(self) -> dict[str, object]:
        return {
            "state": "reviewed" if self.reviewed else "not_reviewed",
            "reason": None if self.missing is None else str(self.missing), "detail": self.detail,
            "findings": [
                {"kind": str(item.kind), "sentence_id": item.sentence_id, "reason": item.reason}
                for item in self.findings
            ],
            "refused": [str(item) for item in self.refused],
        }


# The request


def packet(draft: Draft, record: Record, files: CitedFiles) -> dict[str, object]:
    """Everything Advisor may use. A private entry is counted and not shown."""
    held = {item.entry_id: item for item in draft.held}
    hidden = {item.id for item in record.entries if item.private}
    used = {entry_id for sentence in draft.sentences for entry_id in sentence.entry_ids}
    # A person's own pins can stand on pages this run was never given, so they are counted and not shown.
    paths = {
        (source.path, source.sha256) for sentence in draft.sentences if sentence.notebook_block is None
        for source in sentence.sources
    }
    return {
        "title": draft.title,
        "sentences": [
            {"id": short, "section": str(sentence.section), "text": _FROM_NOTEBOOK, "claims": [], "files": [],
             "numbers": []}
            if sentence.notebook_block is not None else {
                "id": short, "section": str(sentence.section), "text": sentence.text,
                "claims": list(sentence.entry_ids), "files": sorted({source.path for source in sentence.sources}),
                "numbers": [f"{item.number.text}: {item.place}" for item in sentence.numbers if item.fact is not None],
            }
            for short, sentence in zip(_short_ids(draft), draft.sentences, strict=True)
        ],
        "claims": [
            {
                "id": item.id, "kind": str(item.entry.kind), "title": item.entry.title, "claim": item.entry.claim,
                "strength": None if item.entry.evidence_status is None else str(item.entry.evidence_status),
                "left_out": str(held[item.id].reason) if item.id in held and item.id not in used else None,
            }
            for item in record.entries
            if item.id not in hidden and (item.id in used or item.id in held or item.entry.kind is EntryKind.DEAD_END)
        ],
        "private_claims_not_shown": len(hidden),
        "evidence": [
            {"file": path, "sha256": digest, **_values(files, path, digest)} for path, digest in sorted(paths)
        ],
    }


def _values(files: CitedFiles, path: str, digest: str) -> dict[str, object]:
    facts, unread = files.summary(path, digest)
    return {
        "not_read": None if unread is None else str(unread),
        "values": [f"{fact.where} = {fact.value:.6g}" for fact in facts[:_VALUES_PER_FILE]],
        "values_not_shown": max(0, len(facts) - _VALUES_PER_FILE),
    }


def _short_ids(draft: Draft) -> tuple[str, ...]:
    """A short name is easier to repeat than an identity, and a wrong one is easier to see."""
    return tuple(f"s{index}" for index in range(1, len(draft.sentences) + 1))


# The answer


def _strict_object(text: str) -> object:
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        if len({key for key, _ in items}) != len(items):
            raise ValueError("repeated field")
        return dict(items)

    return json.loads(text, object_pairs_hook=pairs)


def read_reply(text: str, draft: Draft) -> Review:
    """One strict decoder. A finding that names no sentence of this draft is refused by itself."""
    if len(text.encode()) > _REPLY_BYTES:
        raise WriteupReviewError(ReviewCode.REPLY_INVALID, "decode", "too large")
    try:
        raw = _strict_object(text)
    except (ValueError, RecursionError) as exc:
        raise WriteupReviewError(ReviewCode.REPLY_INVALID, "decode", "not one JSON object") from exc
    if not isinstance(raw, dict) or set(raw) != {"findings"} or not isinstance(raw["findings"], list):
        raise WriteupReviewError(ReviewCode.REPLY_INVALID, "decode", "fields")
    if len(raw["findings"]) > FINDINGS_MAX:
        raise WriteupReviewError(ReviewCode.REPLY_INVALID, "decode", "too many findings")
    names = dict(zip(_short_ids(draft), (sentence.id for sentence in draft.sentences), strict=True))
    findings: list[ReviewFinding] = []
    refused: list[RefusedFinding] = []
    for item in raw["findings"]:
        found = _finding(item, names)
        (refused if isinstance(found, RefusedFinding) else findings).append(found)  # type: ignore[arg-type]
    return Review(draft.digest, None, tuple(dict.fromkeys(findings)), tuple(refused))


def _finding(raw: object, names: Mapping[str, str]) -> ReviewFinding | RefusedFinding:
    if not isinstance(raw, dict) or set(raw) != {"sentence", "kind", "reason"}:
        return RefusedFinding.FIELDS
    if raw["kind"] not in tuple(ReviewKind):
        return RefusedFinding.KIND
    if not isinstance(raw["sentence"], str) or raw["sentence"] not in names:
        return RefusedFinding.SENTENCE
    reason = raw["reason"]
    if not isinstance(reason, str) or not reason.strip() or len(reason) > REASON_MAX or not reason.isprintable():
        return RefusedFinding.REASON
    return ReviewFinding(ReviewKind(raw["kind"]), names[raw["sentence"]], reason.strip())


# The owner's private store


def _path(owner: Path, project_id: str, digest: str) -> Path:
    if not digest.isalnum() or "/" in project_id or project_id.startswith("."):
        raise WriteupReviewError(ReviewCode.STORE_UNREADABLE, "locate", "identity")
    return owner / _FOLDER / f"{project_id}-{digest}.json"


def save_review(owner: Path, project_id: str, review: Review) -> None:
    """Keep the review of one exact draft. A review that was read is never replaced by a failure."""
    path = _path(owner, project_id, review.draft_digest)
    if not review.reviewed and load_review(owner, project_id, review.draft_digest).reviewed:
        return
    path.parent.mkdir(mode=0o700, exist_ok=True)
    staged = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    data = json.dumps({"schema": SCHEMA, "draft": review.draft_digest, **review.wire()}, sort_keys=True)
    try:
        with open(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "w") as out:
            out.write(data)
        os.replace(staged, path)
    finally:
        with suppress(FileNotFoundError):
            staged.unlink()


def load_review(owner: Path, project_id: str, digest: str) -> Review:
    """The kept review of this exact draft. Another draft, or none, was not reviewed."""
    try:
        descriptor = os.open(_path(owner, project_id, digest), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return Review(digest, NotReviewed.NOT_ASKED)
    except OSError as exc:
        raise WriteupReviewError(ReviewCode.STORE_UNREADABLE, "open", type(exc).__name__) from exc
    with open(descriptor, encoding="utf-8") as stream:
        held = os.fstat(stream.fileno())
        if not stat.S_ISREG(held.st_mode) or held.st_uid != os.getuid() or held.st_mode & 0o077:
            raise WriteupReviewError(ReviewCode.STORE_UNREADABLE, "open", "not a private file")
        text = stream.read(_STORED_BYTES + 1)
    try:
        return _stored(json.loads(text), digest)
    except (ValueError, KeyError, TypeError) as exc:
        raise WriteupReviewError(ReviewCode.STORE_UNREADABLE, "decode", type(exc).__name__) from exc


def _stored(raw: Mapping[str, object], digest: str) -> Review:
    if raw["schema"] != SCHEMA or raw["draft"] != digest:
        raise ValueError("another review")
    findings, refused = raw["findings"], raw["refused"]
    if not isinstance(findings, Sequence) or not isinstance(refused, Sequence):
        raise TypeError("lists")
    return Review(
        digest, None if raw["reason"] is None else NotReviewed(str(raw["reason"])),
        tuple(ReviewFinding(ReviewKind(f["kind"]), str(f["sentence_id"]), str(f["reason"])) for f in findings),
        tuple(RefusedFinding(item) for item in refused), str(raw["detail"]),
    )
