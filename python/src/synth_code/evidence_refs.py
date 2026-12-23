"""Client mirror of `hc://` evidence citations in `agent.notice` text (SYN-6492).

The runtime parser is `src/agent_tools/evidence_ref.rs`; both run
`src/agent_tools/fixtures/evidence_ref_vectors.json`. A notice's refs are re-parsed from its journaled
text, so they survive reattach; `check` reports whether the cited bytes still hold.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

__all__ = [
    "EvidenceRef",
    "EvidenceRefError",
    "EvidenceRefErrorCode",
    "EvidenceSource",
    "EvidenceState",
    "check",
    "refs_in",
]

SCHEME = "hc://"
REFS_PER_NOTICE = 8
_ID_CHARS = 128
# How much of a refused token an error echoes back.
_ECHO_CHARS = 200
_RUN = re.compile(r"[A-Za-z0-9._:-]+")
_CANDIDATE = re.compile(r"[A-Za-z0-9._:-]+")
_POSITIVE = re.compile(r"[1-9][0-9]*")
_NATURAL = re.compile(r"0|[1-9][0-9]*")
_SHA = re.compile(r"[0-9a-f]{64}")
_TOKEN_END = re.compile(r"[^A-Za-z0-9._:/#=@-]")


class EvidenceSource(StrEnum):
    RESEARCH_LOG = "research_log"
    GLYPH = "glyph"
    RECEIPTS = "receipts"

    @property
    def file(self) -> str:
        return _FILES[self]


_FILES = {
    EvidenceSource.RESEARCH_LOG: "research_log.jsonl",
    EvidenceSource.GLYPH: "glyph.ndjson",
    EvidenceSource.RECEIPTS: "receipts.json",
}


class EvidenceRefErrorCode(StrEnum):
    """evidence_ref.rs `EvidenceRefError`, snake_case."""

    REF_SHAPE_INVALID = "ref_shape_invalid"
    REF_RUN_INVALID = "ref_run_invalid"
    REF_SOURCE_UNKNOWN = "ref_source_unknown"
    REF_LOCATOR_INVALID = "ref_locator_invalid"
    REF_REVISION_INVALID = "ref_revision_invalid"
    REFS_TOO_MANY = "refs_too_many"


class EvidenceRefError(ValueError):
    def __init__(self, code: EvidenceRefErrorCode, token: str) -> None:
        super().__init__(f"{code.value}: {token[:_ECHO_CHARS]}")
        self.code = code


class EvidenceState(StrEnum):
    """evidence_ref.rs `EvidenceState` and `UnavailableCode`, flattened for display."""

    CURRENT = "current"
    CHANGED = "changed"
    RUN_EVIDENCE_UNAVAILABLE = "run_evidence_unavailable"
    SOURCE_TRUNCATED = "source_truncated"


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    run: str
    source: EvidenceSource
    locator_kind: str  # "line" | "seq" | "candidate"
    locator: int | str
    revision_bytes: int
    revision_sha256: str

    def to_record(self) -> dict[str, object]:
        return {
            "run": self.run,
            "source": self.source.value,
            "locator": {"kind": self.locator_kind, "value": self.locator},
            "revision": {"bytes": self.revision_bytes, "sha256": self.revision_sha256},
        }

    @classmethod
    def parse(cls, token: str) -> EvidenceRef:
        code = EvidenceRefErrorCode
        if not token.startswith(SCHEME) or "@" not in token:
            raise EvidenceRefError(code.REF_SHAPE_INVALID, token)
        target, revision = token[len(SCHEME):].rsplit("@", 1)
        if "#" not in target or "/" not in target.split("#", 1)[0]:
            raise EvidenceRefError(code.REF_SHAPE_INVALID, token)
        path, locator = target.split("#", 1)
        run, file = path.split("/", 1)
        if not (0 < len(run) <= _ID_CHARS and _RUN.fullmatch(run)):
            raise EvidenceRefError(code.REF_RUN_INVALID, token)
        source = next((s for s, name in _FILES.items() if name == file), None)
        if source is None:
            raise EvidenceRefError(code.REF_SOURCE_UNKNOWN, token)
        kind, value = _locator(source, locator)
        if kind is None:
            raise EvidenceRefError(code.REF_LOCATOR_INVALID, token)
        size, _, sha = revision.partition(":")
        if not (_NATURAL.fullmatch(size) and _SHA.fullmatch(sha)):
            raise EvidenceRefError(code.REF_REVISION_INVALID, token)
        return cls(run, source, kind, value, int(size), sha)


def _locator(source: EvidenceSource, raw: str) -> tuple[str | None, int | str]:
    if source is EvidenceSource.RESEARCH_LOG and raw.startswith("L") and _POSITIVE.fullmatch(raw[1:]):
        return "line", int(raw[1:])
    seq = raw.removeprefix("seq=")
    if source is EvidenceSource.GLYPH and seq != raw and _NATURAL.fullmatch(seq):
        return "seq", int(seq)
    if source is EvidenceSource.RECEIPTS and raw.startswith("candidate="):
        candidate = raw[len("candidate="):]
        if 0 < len(candidate) <= _ID_CHARS and _CANDIDATE.fullmatch(candidate):
            return "candidate", candidate
    return None, ""


def refs_in(text: str) -> list[EvidenceRef]:
    """Every ref in `text`; a malformed `hc://` token raises (the runtime refused it already)."""
    refs: list[EvidenceRef] = []
    rest = text
    while (start := rest.find(SCHEME)) >= 0:
        tail = rest[start:]
        end_match = _TOKEN_END.search(tail)
        end = end_match.start() if end_match else len(tail)
        refs.append(EvidenceRef.parse(tail[:end].rstrip(".,")))
        if len(refs) > REFS_PER_NOTICE:
            raise EvidenceRefError(EvidenceRefErrorCode.REFS_TOO_MANY, text)
        rest = tail[end:]
    return refs


def check(ref: EvidenceRef, directory: Path) -> EvidenceState:
    """Whether the cited bytes in the bound evidence `directory` still hold (prefix for append-only)."""
    path = directory / ref.source.file
    if not path.is_file() or path.is_symlink():
        return EvidenceState.RUN_EVIDENCE_UNAVAILABLE
    data = path.read_bytes()
    if ref.source is not EvidenceSource.RECEIPTS:
        if len(data) < ref.revision_bytes:
            return EvidenceState.SOURCE_TRUNCATED
        data = data[: ref.revision_bytes]
    same = len(data) == ref.revision_bytes and hashlib.sha256(data).hexdigest() == ref.revision_sha256
    return EvidenceState.CURRENT if same else EvidenceState.CHANGED
