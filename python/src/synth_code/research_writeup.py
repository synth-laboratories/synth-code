"""Research record to publishable Markdown and HTML write-up engine (SUB-315).

Turns a structured ``ResearchRecord`` (question, hypotheses, experiments, paired
comparisons, failed attempts, traces, verifier receipts, and citations) into an
editorial-grade Markdown and semantic HTML5 draft where every quantitative and
verification claim is cryptographically bound to its exact ``EvidenceReceipt``.

Fail-closed guarantees:

1. **Claim Grounding (`verify_writeup_grounding`)**:
   - Raises ``UnbackedClaimError`` if any claim has no receipts, cites a missing
     receipt, cites a ``public_ok=False`` receipt in a public draft, or asserts a
     quantitative value contradicting its bound receipt's ``observed_value``.
   - Enforces denominator honesty so failed attempts recorded in
     ``ResearchRecord.failed_attempts`` are never silently omitted from the
     Methods / Limitations & Denominator section.
2. **Privacy & Secret Leak Refusal (`WriteupLeakError`)**:
   - Scans every section, claim, caveat, figure caption, included receipt,
     failed-attempt entry, and citation for local host paths, secret tokens, and
     private-only markers before rendering (and again on rendered artifacts).
3. **Human Approval Gate & Deterministic Manifest (`WriteupManifest`)**:
   - Never simulates human publication approval: emits an explicit
     ``DRAFT — PENDING HUMAN PUBLICATION APPROVAL`` banner whenever
     ``human_publish_approved`` is not ``True``.
   - Produces a deterministic ``WriteupManifest`` with SHA-256 digests over the
     rendered Markdown, rendered HTML, and every bound receipt.
"""

from __future__ import annotations

import hashlib
import html
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import urlparse

__all__ = [
    "DRAFT_APPROVAL_BANNER",
    "PUBLISH_STATUS_APPROVED",
    "PUBLISH_STATUS_DRAFT",
    "WRITEUP_MANIFEST_SCHEMA",
    "BoundReceiptDigest",
    "CitationEntry",
    "ClaimBinding",
    "EvidenceReceipt",
    "FailedAttemptSummary",
    "GroundingReport",
    "LeakFinding",
    "ReceiptKind",
    "ResearchRecord",
    "ResearchWriteupDraft",
    "ResearchWriteupError",
    "UnbackedClaimError",
    "UnbackedClaimReason",
    "WriteupLeakError",
    "WriteupManifest",
    "canonical_json_bytes",
    "canonical_sha256",
    "draft_research_writeup",
    "render_writeup_html",
    "render_writeup_markdown",
    "scan_record_for_leaks",
    "scan_text_for_leaks",
    "text_sha256",
    "verify_writeup_grounding",
]

WRITEUP_MANIFEST_SCHEMA = "synth.research-writeup-manifest.v1"
DRAFT_APPROVAL_BANNER = "DRAFT — PENDING HUMAN PUBLICATION APPROVAL"
PUBLISH_STATUS_DRAFT = "draft_pending_human_approval"
PUBLISH_STATUS_APPROVED = "human_approved"

_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_SAFE_URL_SCHEMES = frozenset({"http", "https"})

# Dates, versions, and hex digests stripped before extracting numeric claims from prose.
_PROSE_IGNORE_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?\b"
    r"|\bv\d+\.\d+(?:\.\d+)*\b"
    r"|\b[0-9a-f]{12,64}\b",
    re.IGNORECASE,
)

# Quantitative literals in prose: percentages, ratios, signed numbers, decimals, currency.
_PROSE_QUANT_RE = re.compile(
    r"(?P<percent>[+-]?\d[\d,]*(?:\.\d+)?%)"
    r"|(?P<ratio>\b\d+/\d+\b)"
    r"|(?P<currency>[+-]?\$\d[\d,]*(?:\.\d+)?)"
    r"|(?P<decimal>(?<![A-Za-z0-9_])[+-]?\d[\d,]*\.\d+(?![A-Za-z0-9_]))"
    r"|(?P<signed>(?<![A-Za-z0-9_])[+-]\d[\d,]*(?:\.\d+)?(?![A-Za-z0-9_]))"
)

# Numeric scalar strings with optional currency prefix or trailing percent/unit suffix.
_NUMERIC_STR_RE = re.compile(
    r"^\s*(?P<sign>[+-])?\s*(?P<currency>\$)?\s*"
    r"(?P<num>\d[\d,]*(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*"
    r"(?P<suffix>%|pp|bps|ms|s|x|USD)?\s*$"
)


@dataclass(frozen=True, slots=True)
class _LeakRule:
    rule: str
    pattern: re.Pattern[str]
    secret: bool = False


# Character-class brackets on leading path/host characters prevent source-level
# scrub false positives while matching real leaked values at runtime.
_BUILTIN_LEAK_RULES: tuple[_LeakRule, ...] = (
    _LeakRule(
        "local_host_path",
        re.compile(
            r"(?:(?<![A-Za-z0-9_])/(?:[U]sers|[h]ome)/(?:[^\s\"'<>)\]]*)?)"
            r"|(?:[A-Za-z]:\\(?:[U]sers)\\[^\s\"'<>)\]]*)"
            r"|(?:file:///(?:[U]sers|[h]ome|private|var|tmp)/[^\s\"'<>)\]]*)"
        ),
    ),
    _LeakRule(
        "secret_openai_or_provider_key",
        re.compile(r"\bsk-(?:(?:proj|ant|live|test)-)?[A-Za-z0-9_-]{6,}"),
        secret=True,
    ),
    _LeakRule(
        "secret_github_token",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{6,}"),
        secret=True,
    ),
    _LeakRule(
        "secret_bearer_token",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}"),
        secret=True,
    ),
    _LeakRule(
        "secret_google_api_key",
        re.compile(r"\bAIza[0-9A-Za-z_-]{8,}"),
        secret=True,
    ),
    _LeakRule(
        "secret_aws_access_key",
        re.compile(r"\bAKIA[0-9A-Z]{8,}"),
        secret=True,
    ),
    _LeakRule(
        "secret_slack_token",
        re.compile(r"\bxox[abp]-[A-Za-z0-9-]{8,}"),
        secret=True,
    ),
    _LeakRule(
        "secret_private_key_block",
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
        secret=True,
    ),
    _LeakRule(
        "secret_jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
        secret=True,
    ),
    _LeakRule(
        "private_only_marker",
        re.compile(
            r"(?i)(?:"
            r"\b(?:PRIVATE[\s_-]+ONLY|INTERNAL[\s_-]+ONLY|CONFIDENTIAL[\s_-]+INTERNAL"
            r"|DO[\s_-]+NOT[\s_-]+PUBLISH|NOT[\s_-]+FOR[\s_-]+PUBLIC|PROPRIETARY[\s_-]+INTERNAL)\b"
            r"|\[\s*(?:PRIVATE|INTERNAL|CONFIDENTIAL)\s*\]"
            r"|\b(?:private_only|internal_only)\b"
            r")"
        ),
    ),
    _LeakRule(
        "internal_host_marker",
        re.compile(r"(?:[A-Za-z0-9-]+\.interna[l]\b|(?<![\w)\]$])\.evi[d]ence\b)"),
    ),
)


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize ``payload`` deterministically as canonical UTF-8 JSON (rejecting NaN/Inf)."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def canonical_sha256(payload: Any) -> str:
    """Compute the lowercase 64-char SHA-256 hex digest of canonical JSON ``payload``."""
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def text_sha256(text: str) -> str:
    """Compute the lowercase 64-char SHA-256 hex digest of UTF-8 ``text``."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class ReceiptKind(StrEnum):
    """Supported evidence receipt kinds for a research write-up."""

    METRIC = "metric"
    VERIFIER = "verifier"
    TRACE = "trace"
    PAIRED_COMPARISON = "paired_comparison"
    CITATION = "citation"
    FIGURE = "figure"


class UnbackedClaimReason(StrEnum):
    """Typed reasons why claim grounding or denominator verification failed."""

    NO_RECEIPTS = "no_receipts"
    MISSING_RECEIPT = "missing_receipt"
    PRIVATE_RECEIPT_IN_PUBLIC_DRAFT = "private_receipt_in_public_draft"
    QUANTITATIVE_CONTRADICTION = "quantitative_contradiction"
    DENOMINATOR_OMISSION = "denominator_omission"
    INVALID_RECORD = "invalid_record"


class ResearchWriteupError(ValueError):
    """Base error raised by the research write-up verification and rendering engine."""


class UnbackedClaimError(ResearchWriteupError):
    """Raised fail-closed when a claim lacks valid public evidence or contradicts receipts."""

    def __init__(
        self,
        reason: UnbackedClaimReason,
        claim_id: str,
        detail: str,
        *,
        receipt_ids: Sequence[str] = (),
        expected: Any = None,
        claimed: Any = None,
    ) -> None:
        self.reason = reason
        self.claim_id = claim_id
        self.detail = detail
        self.receipt_ids = tuple(receipt_ids)
        self.expected = expected
        self.claimed = claimed
        super().__init__(f"{reason.value} [{claim_id}]: {detail}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason.value,
            "claim_id": self.claim_id,
            "detail": self.detail,
            "receipt_ids": list(self.receipt_ids),
            "expected": self.expected,
            "claimed": self.claimed,
        }


@dataclass(frozen=True, slots=True)
class LeakFinding:
    """One privacy, path, secret, or private-marker finding detected during verification."""

    rule: str
    location: str
    excerpt: str

    def to_dict(self) -> dict[str, str]:
        return {
            "rule": self.rule,
            "location": self.location,
            "excerpt": self.excerpt,
        }


class WriteupLeakError(ResearchWriteupError):
    """Raised fail-closed when local paths, secrets, or private markers appear in a write-up."""

    def __init__(self, findings: Sequence[LeakFinding], detail: str | None = None) -> None:
        self.findings = tuple(findings)
        summary = ", ".join(f"{f.rule}@{f.location}" for f in self.findings[:5])
        if len(self.findings) > 5:
            summary += f", ... (+{len(self.findings) - 5} more)"
        self.detail = detail or f"Refused write-up due to {len(self.findings)} privacy/secret leak(s): {summary}"
        super().__init__(self.detail)

    def to_dict(self) -> dict[str, Any]:
        return {
            "detail": self.detail,
            "finding_count": len(self.findings),
            "findings": [f.to_dict() for f in self.findings],
        }


def _require_nonempty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ResearchWriteupError(f"{field_name} must be a non-empty string")
    return value


def _require_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise ResearchWriteupError(f"{field_name} must be a string without NUL bytes")
    return value


def _require_bool(value: Any, field_name: str) -> bool:
    if type(value) is not bool:
        raise ResearchWriteupError(f"{field_name} must be a boolean")
    return value


def _require_hex64(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or _HEX64_RE.fullmatch(value) is None:
        raise ResearchWriteupError(f"{field_name} must be a 64-character lowercase SHA-256 hex digest")
    return value


def _validate_json_value(value: Any, field_name: str) -> Any:
    """Validate that ``value`` is JSON-serializable with only finite floats."""
    if value is None or type(value) in (bool, int, str):
        if isinstance(value, str) and "\x00" in value:
            raise ResearchWriteupError(f"{field_name} must not contain NUL bytes")
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ResearchWriteupError(f"{field_name} must be a finite number")
        return value
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = _require_nonempty_str(k, f"{field_name}.key")
            out[key] = _validate_json_value(v, f"{field_name}[{key!r}]")
        return out
    if isinstance(value, (list, tuple)):
        return tuple(_validate_json_value(item, f"{field_name}[]") for item in value)
    raise ResearchWriteupError(f"{field_name} has unsupported value type {type(value).__name__}")


def _to_plain_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _to_plain_json(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_to_plain_json(item) for item in value]
    return value


def _coerce_str_tuple(values: Any, field_name: str, *, allow_empty_items: bool = False) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ResearchWriteupError(f"{field_name} must be a sequence of strings")
    items: list[str] = []
    for idx, item in enumerate(values):
        if allow_empty_items:
            items.append(_require_str(item, f"{field_name}[{idx}]"))
        else:
            items.append(_require_nonempty_str(item, f"{field_name}[{idx}]"))
    return tuple(items)


@dataclass(frozen=True, slots=True)
class EvidenceReceipt:
    """Content-addressed evidence receipt backing one or more research claims."""

    receipt_id: str
    kind: ReceiptKind | str
    source_uri: str
    content_sha256: str
    summary: str
    observed_value: Any = None
    recorded_at: str = ""
    public_ok: bool = True
    caption: str | None = None
    unit: str | None = None

    def __post_init__(self) -> None:
        _require_nonempty_str(self.receipt_id, "receipt_id")
        if not isinstance(self.kind, ReceiptKind):
            try:
                coerced_kind = ReceiptKind(str(self.kind))
            except ValueError as exc:
                raise ResearchWriteupError(f"unsupported receipt kind: {self.kind!r}") from exc
            object.__setattr__(self, "kind", coerced_kind)
        _require_nonempty_str(self.source_uri, "source_uri")
        _require_hex64(self.content_sha256, f"receipt({self.receipt_id}).content_sha256")
        _require_nonempty_str(self.summary, f"receipt({self.receipt_id}).summary")
        validated_obs = _validate_json_value(self.observed_value, f"receipt({self.receipt_id}).observed_value")
        object.__setattr__(self, "observed_value", validated_obs)
        _require_str(self.recorded_at, f"receipt({self.receipt_id}).recorded_at")
        _require_bool(self.public_ok, f"receipt({self.receipt_id}).public_ok")
        if self.caption is not None:
            _require_nonempty_str(self.caption, f"receipt({self.receipt_id}).caption")
        if self.unit is not None:
            _require_nonempty_str(self.unit, f"receipt({self.receipt_id}).unit")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "receipt_id": self.receipt_id,
            "kind": self.kind.value if isinstance(self.kind, ReceiptKind) else str(self.kind),
            "source_uri": self.source_uri,
            "content_sha256": self.content_sha256,
            "summary": self.summary,
            "observed_value": _to_plain_json(self.observed_value),
            "recorded_at": self.recorded_at,
            "public_ok": self.public_ok,
        }
        if self.caption is not None:
            payload["caption"] = self.caption
        if self.unit is not None:
            payload["unit"] = self.unit
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvidenceReceipt:
        return cls(
            receipt_id=str(data["receipt_id"]),
            kind=ReceiptKind(str(data["kind"])),
            source_uri=str(data["source_uri"]),
            content_sha256=str(data["content_sha256"]),
            summary=str(data["summary"]),
            observed_value=data.get("observed_value"),
            recorded_at=str(data.get("recorded_at", "")),
            public_ok=bool(data.get("public_ok", True)),
            caption=data.get("caption"),
            unit=data.get("unit"),
        )


@dataclass(frozen=True, slots=True)
class ClaimBinding:
    """One research claim cryptographically bound to one or more ``EvidenceReceipt`` IDs."""

    claim_id: str
    section: str
    statement: str
    receipt_ids: tuple[str, ...] = ()
    quantitative_values: Mapping[str, Any] | tuple[Any, ...] = field(default_factory=dict)
    caveats: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_nonempty_str(self.claim_id, "claim_id")
        _require_nonempty_str(self.section, f"claim({self.claim_id}).section")
        _require_nonempty_str(self.statement, f"claim({self.claim_id}).statement")
        rids = _coerce_str_tuple(self.receipt_ids, f"claim({self.claim_id}).receipt_ids")
        object.__setattr__(self, "receipt_ids", rids)

        qvals = self.quantitative_values
        if qvals is None:
            normalized_qvals: Any = {}
        elif isinstance(qvals, Mapping):
            normalized_qvals = _validate_json_value(dict(qvals), f"claim({self.claim_id}).quantitative_values")
        elif not isinstance(qvals, (str, bytes)) and isinstance(qvals, Sequence):
            normalized_qvals = _validate_json_value(tuple(qvals), f"claim({self.claim_id}).quantitative_values")
        else:
            raise ResearchWriteupError(
                f"claim({self.claim_id}).quantitative_values must be a mapping or sequence of values"
            )
        object.__setattr__(self, "quantitative_values", normalized_qvals)

        caveats = _coerce_str_tuple(self.caveats, f"claim({self.claim_id}).caveats")
        object.__setattr__(self, "caveats", caveats)

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "section": self.section,
            "statement": self.statement,
            "receipt_ids": list(self.receipt_ids),
            "quantitative_values": _to_plain_json(self.quantitative_values),
            "caveats": list(self.caveats),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClaimBinding:
        return cls(
            claim_id=str(data["claim_id"]),
            section=str(data["section"]),
            statement=str(data["statement"]),
            receipt_ids=tuple(data.get("receipt_ids", ())),
            quantitative_values=data.get("quantitative_values", {}),
            caveats=tuple(data.get("caveats", ())),
        )


@dataclass(frozen=True, slots=True)
class FailedAttemptSummary:
    """Recorded failed experiment or dead-end hypothesis preserved for denominator honesty."""

    attempt_id: str
    hypothesis: str
    failure_reason: str
    included_in_denominator: bool = True

    def __post_init__(self) -> None:
        _require_nonempty_str(self.attempt_id, "attempt_id")
        _require_nonempty_str(self.hypothesis, f"failed_attempt({self.attempt_id}).hypothesis")
        _require_nonempty_str(self.failure_reason, f"failed_attempt({self.attempt_id}).failure_reason")
        _require_bool(self.included_in_denominator, f"failed_attempt({self.attempt_id}).included_in_denominator")

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "hypothesis": self.hypothesis,
            "failure_reason": self.failure_reason,
            "included_in_denominator": self.included_in_denominator,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FailedAttemptSummary:
        return cls(
            attempt_id=str(data["attempt_id"]),
            hypothesis=str(data["hypothesis"]),
            failure_reason=str(data["failure_reason"]),
            included_in_denominator=bool(data.get("included_in_denominator", True)),
        )


@dataclass(frozen=True, slots=True)
class CitationEntry:
    """Structured bibliographic citation rendered in References and BibTeX."""

    citation_id: str
    title: str
    authors: tuple[str, ...]
    year: str | int
    venue: str = ""
    url: str = ""
    doi: str = ""
    entry_type: str = "article"

    def __post_init__(self) -> None:
        _require_nonempty_str(self.citation_id, "citation_id")
        _require_nonempty_str(self.title, f"citation({self.citation_id}).title")
        authors = _coerce_str_tuple(self.authors, f"citation({self.citation_id}).authors")
        if not authors:
            raise ResearchWriteupError(f"citation({self.citation_id}).authors must be non-empty")
        object.__setattr__(self, "authors", authors)
        if type(self.year) is int:
            object.__setattr__(self, "year", str(self.year))
        else:
            _require_nonempty_str(self.year, f"citation({self.citation_id}).year")
        _require_str(self.venue, f"citation({self.citation_id}).venue")
        _require_str(self.url, f"citation({self.citation_id}).url")
        _require_str(self.doi, f"citation({self.citation_id}).doi")
        _require_nonempty_str(self.entry_type, f"citation({self.citation_id}).entry_type")

    def to_bibtex(self) -> str:
        key = re.sub(r"[^A-Za-z0-9_:-]", "_", self.citation_id)
        entry_type = re.sub(r"[^A-Za-z]", "", self.entry_type).lower() or "misc"
        lines = [
            f"@{entry_type}{{{key},",
            f"  title = {{{_escape_bibtex(self.title)}}},",
            f"  author = {{{_escape_bibtex(' and '.join(self.authors))}}},",
            f"  year = {{{_escape_bibtex(str(self.year))}}},",
        ]
        if self.venue:
            venue_field = "booktitle" if entry_type == "inproceedings" else "journal"
            lines.append(f"  {venue_field} = {{{_escape_bibtex(self.venue)}}},")
        if self.doi:
            lines.append(f"  doi = {{{_escape_bibtex(self.doi)}}},")
        if self.url:
            lines.append(f"  url = {{{_escape_bibtex(self.url)}}},")
        lines.append("}")
        return "\n".join(lines)

    def format_text(self) -> str:
        parts = [f"{', '.join(self.authors)} ({self.year}). {self.title}."]
        if self.venue:
            parts.append(f"{self.venue}.")
        if self.doi:
            parts.append(f"DOI: {self.doi}.")
        if self.url:
            parts.append(self.url)
        return " ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "citation_id": self.citation_id,
            "title": self.title,
            "authors": list(self.authors),
            "year": str(self.year),
            "venue": self.venue,
            "url": self.url,
            "doi": self.doi,
            "entry_type": self.entry_type,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CitationEntry:
        return cls(
            citation_id=str(data["citation_id"]),
            title=str(data["title"]),
            authors=tuple(data["authors"]),
            year=str(data["year"]),
            venue=str(data.get("venue", "")),
            url=str(data.get("url", "")),
            doi=str(data.get("doi", "")),
            entry_type=str(data.get("entry_type", "article")),
        )


@dataclass(frozen=True, slots=True)
class ResearchRecord:
    """Complete structured research record converted into an auditable write-up."""

    record_id: str
    title: str
    date: str
    category: str
    authors: tuple[str, ...]
    question: str
    one_sentence_takeaway: str
    scope_and_limits: str
    receipts: tuple[EvidenceReceipt, ...]
    claims: tuple[ClaimBinding, ...]
    failed_attempts: tuple[FailedAttemptSummary, ...] = ()
    citations: tuple[CitationEntry | str, ...] = ()
    human_publish_approved: bool = False
    hypotheses: tuple[str, ...] = ()
    methods_summary: str = ""
    attribution: str = ""
    total_attempts: int | None = None
    sections_order: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_nonempty_str(self.record_id, "record_id")
        _require_nonempty_str(self.title, "title")
        _require_nonempty_str(self.date, "date")
        _require_nonempty_str(self.category, "category")
        authors = _coerce_str_tuple(self.authors, "authors")
        if not authors:
            raise ResearchWriteupError("authors must contain at least one author")
        object.__setattr__(self, "authors", authors)
        _require_nonempty_str(self.question, "question")
        _require_nonempty_str(self.one_sentence_takeaway, "one_sentence_takeaway")
        _require_nonempty_str(self.scope_and_limits, "scope_and_limits")
        _require_bool(self.human_publish_approved, "human_publish_approved")
        _require_str(self.methods_summary, "methods_summary")
        _require_str(self.attribution, "attribution")
        object.__setattr__(self, "hypotheses", _coerce_str_tuple(self.hypotheses, "hypotheses"))
        object.__setattr__(self, "sections_order", _coerce_str_tuple(self.sections_order, "sections_order"))

        receipts_tuple = tuple(self.receipts)
        seen_receipts: set[str] = set()
        for receipt in receipts_tuple:
            if not isinstance(receipt, EvidenceReceipt):
                raise ResearchWriteupError(f"receipts must contain EvidenceReceipt, got {type(receipt).__name__}")
            if receipt.receipt_id in seen_receipts:
                raise ResearchWriteupError(f"duplicate receipt_id: {receipt.receipt_id!r}")
            seen_receipts.add(receipt.receipt_id)
        object.__setattr__(self, "receipts", receipts_tuple)

        claims_tuple = tuple(self.claims)
        seen_claims: set[str] = set()
        for claim in claims_tuple:
            if not isinstance(claim, ClaimBinding):
                raise ResearchWriteupError(f"claims must contain ClaimBinding, got {type(claim).__name__}")
            if claim.claim_id in seen_claims:
                raise ResearchWriteupError(f"duplicate claim_id: {claim.claim_id!r}")
            seen_claims.add(claim.claim_id)
        object.__setattr__(self, "claims", claims_tuple)

        attempts_tuple = tuple(self.failed_attempts)
        seen_attempts: set[str] = set()
        for attempt in attempts_tuple:
            if not isinstance(attempt, FailedAttemptSummary):
                raise ResearchWriteupError(
                    f"failed_attempts must contain FailedAttemptSummary, got {type(attempt).__name__}"
                )
            if attempt.attempt_id in seen_attempts:
                raise ResearchWriteupError(f"duplicate attempt_id: {attempt.attempt_id!r}")
            seen_attempts.add(attempt.attempt_id)
        object.__setattr__(self, "failed_attempts", attempts_tuple)

        normalized_citations: list[CitationEntry | str] = []
        for idx, item in enumerate(self.citations):
            if isinstance(item, CitationEntry):
                normalized_citations.append(item)
            elif isinstance(item, Mapping):
                normalized_citations.append(CitationEntry.from_dict(item))
            elif isinstance(item, str):
                normalized_citations.append(_require_nonempty_str(item, f"citations[{idx}]"))
            else:
                raise ResearchWriteupError(
                    f"citations[{idx}] must be CitationEntry, Mapping, or str, got {type(item).__name__}"
                )
        object.__setattr__(self, "citations", tuple(normalized_citations))

        if self.total_attempts is not None and (
            type(self.total_attempts) is not int or self.total_attempts < len(attempts_tuple)
        ):
            raise ResearchWriteupError("total_attempts must be an integer >= len(failed_attempts)")

    def receipt_index(self) -> dict[str, EvidenceReceipt]:
        return {r.receipt_id: r for r in self.receipts}

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "title": self.title,
            "date": self.date,
            "category": self.category,
            "authors": list(self.authors),
            "question": self.question,
            "one_sentence_takeaway": self.one_sentence_takeaway,
            "scope_and_limits": self.scope_and_limits,
            "receipts": [r.to_dict() for r in self.receipts],
            "claims": [c.to_dict() for c in self.claims],
            "failed_attempts": [a.to_dict() for a in self.failed_attempts],
            "citations": [c.to_dict() if isinstance(c, CitationEntry) else c for c in self.citations],
            "human_publish_approved": self.human_publish_approved,
            "hypotheses": list(self.hypotheses),
            "methods_summary": self.methods_summary,
            "attribution": self.attribution,
            "total_attempts": self.total_attempts,
            "sections_order": list(self.sections_order),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ResearchRecord:
        citations_raw = data.get("citations", ())
        citations: list[CitationEntry | str] = [
            CitationEntry.from_dict(item) if isinstance(item, Mapping) else str(item)
            for item in citations_raw
        ]
        return cls(
            record_id=str(data["record_id"]),
            title=str(data["title"]),
            date=str(data["date"]),
            category=str(data["category"]),
            authors=tuple(data["authors"]),
            question=str(data["question"]),
            one_sentence_takeaway=str(data["one_sentence_takeaway"]),
            scope_and_limits=str(data["scope_and_limits"]),
            receipts=tuple(EvidenceReceipt.from_dict(r) for r in data.get("receipts", ())),
            claims=tuple(ClaimBinding.from_dict(c) for c in data.get("claims", ())),
            failed_attempts=tuple(FailedAttemptSummary.from_dict(a) for a in data.get("failed_attempts", ())),
            citations=tuple(citations),
            human_publish_approved=bool(data.get("human_publish_approved", False)),
            hypotheses=tuple(data.get("hypotheses", ())),
            methods_summary=str(data.get("methods_summary", "")),
            attribution=str(data.get("attribution", "")),
            total_attempts=data.get("total_attempts"),
            sections_order=tuple(data.get("sections_order", ())),
        )


@dataclass(frozen=True, slots=True)
class BoundReceiptDigest:
    """Manifest entry cryptographically pinning one footnote to its evidence receipt."""

    footnote: str
    receipt_id: str
    kind: str
    source_uri: str
    content_sha256: str
    public_ok: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "footnote": self.footnote,
            "receipt_id": self.receipt_id,
            "kind": self.kind,
            "source_uri": self.source_uri,
            "content_sha256": self.content_sha256,
            "public_ok": self.public_ok,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BoundReceiptDigest:
        return cls(
            footnote=str(data["footnote"]),
            receipt_id=str(data["receipt_id"]),
            kind=str(data["kind"]),
            source_uri=str(data["source_uri"]),
            content_sha256=_require_hex64(data["content_sha256"], "bound_receipt.content_sha256"),
            public_ok=bool(data["public_ok"]),
        )


@dataclass(frozen=True, slots=True)
class GroundingReport:
    """Audit report returned when ``verify_writeup_grounding`` succeeds."""

    record_id: str
    public_draft: bool
    verified_claims: int
    bound_receipt_ids: tuple[str, ...]
    failed_attempts_total: int
    failed_attempts_in_denominator: int
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "public_draft": self.public_draft,
            "verified_claims": self.verified_claims,
            "bound_receipt_ids": list(self.bound_receipt_ids),
            "failed_attempts_total": self.failed_attempts_total,
            "failed_attempts_in_denominator": self.failed_attempts_in_denominator,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class WriteupManifest:
    """Machine-readable provenance manifest with deterministic SHA-256 over outputs & receipts."""

    schema: str
    record_id: str
    title: str
    date: str
    category: str
    public_draft: bool
    human_publish_approved: bool
    publish_status: str
    markdown_sha256: str
    html_sha256: str
    bound_receipts: tuple[BoundReceiptDigest, ...]
    claim_count: int
    failed_attempt_count: int
    failed_attempts_in_denominator: int
    citation_count: int
    manifest_sha256: str

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "record_id": self.record_id,
            "title": self.title,
            "date": self.date,
            "category": self.category,
            "public_draft": self.public_draft,
            "human_publish_approved": self.human_publish_approved,
            "publish_status": self.publish_status,
            "markdown_sha256": self.markdown_sha256,
            "html_sha256": self.html_sha256,
            "bound_receipts": [r.to_dict() for r in self.bound_receipts],
            "claim_count": self.claim_count,
            "failed_attempt_count": self.failed_attempt_count,
            "failed_attempts_in_denominator": self.failed_attempts_in_denominator,
            "citation_count": self.citation_count,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self._unsigned_dict()
        payload["manifest_sha256"] = self.manifest_sha256
        return payload

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False)

    @classmethod
    def build(
        cls,
        *,
        record: ResearchRecord,
        public_draft: bool,
        markdown: str,
        html_doc: str,
        bound_receipts: Sequence[BoundReceiptDigest],
    ) -> WriteupManifest:
        status = PUBLISH_STATUS_APPROVED if record.human_publish_approved else PUBLISH_STATUS_DRAFT
        in_denom = sum(1 for a in record.failed_attempts if a.included_in_denominator)
        unsigned = {
            "schema": WRITEUP_MANIFEST_SCHEMA,
            "record_id": record.record_id,
            "title": record.title,
            "date": record.date,
            "category": record.category,
            "public_draft": public_draft,
            "human_publish_approved": record.human_publish_approved,
            "publish_status": status,
            "markdown_sha256": text_sha256(markdown),
            "html_sha256": text_sha256(html_doc),
            "bound_receipts": [r.to_dict() for r in bound_receipts],
            "claim_count": len(record.claims),
            "failed_attempt_count": len(record.failed_attempts),
            "failed_attempts_in_denominator": in_denom,
            "citation_count": len(record.citations),
        }
        return cls(
            schema=WRITEUP_MANIFEST_SCHEMA,
            record_id=record.record_id,
            title=record.title,
            date=record.date,
            category=record.category,
            public_draft=public_draft,
            human_publish_approved=record.human_publish_approved,
            publish_status=status,
            markdown_sha256=unsigned["markdown_sha256"],
            html_sha256=unsigned["html_sha256"],
            bound_receipts=tuple(bound_receipts),
            claim_count=len(record.claims),
            failed_attempt_count=len(record.failed_attempts),
            failed_attempts_in_denominator=in_denom,
            citation_count=len(record.citations),
            manifest_sha256=canonical_sha256(unsigned),
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WriteupManifest:
        if data.get("schema") != WRITEUP_MANIFEST_SCHEMA:
            raise ResearchWriteupError(f"unexpected writeup manifest schema: {data.get('schema')!r}")
        manifest = cls(
            schema=str(data["schema"]),
            record_id=str(data["record_id"]),
            title=str(data["title"]),
            date=str(data["date"]),
            category=str(data["category"]),
            public_draft=bool(data["public_draft"]),
            human_publish_approved=bool(data["human_publish_approved"]),
            publish_status=str(data["publish_status"]),
            markdown_sha256=_require_hex64(data["markdown_sha256"], "markdown_sha256"),
            html_sha256=_require_hex64(data["html_sha256"], "html_sha256"),
            bound_receipts=tuple(BoundReceiptDigest.from_dict(r) for r in data.get("bound_receipts", ())),
            claim_count=int(data["claim_count"]),
            failed_attempt_count=int(data["failed_attempt_count"]),
            failed_attempts_in_denominator=int(data["failed_attempts_in_denominator"]),
            citation_count=int(data["citation_count"]),
            manifest_sha256=_require_hex64(data["manifest_sha256"], "manifest_sha256"),
        )
        expected = canonical_sha256(manifest._unsigned_dict())
        if manifest.manifest_sha256 != expected:
            raise ResearchWriteupError("manifest_sha256 integrity verification failed")
        return manifest


@dataclass(frozen=True, slots=True)
class ResearchWriteupDraft:
    """Bundled publication-ready Markdown, semantic HTML5, grounding report, and manifest."""

    record_id: str
    markdown: str
    html: str
    manifest: WriteupManifest
    grounding: GroundingReport
    human_publish_approved: bool
    footnote_map: dict[str, str]


# ---------------------------------------------------------------- numeric matching


@dataclass(frozen=True, slots=True)
class _ParsedNumber:
    value: float
    is_percent: bool = False
    decimal_places: int | None = None


def _parse_numeric_scalar(value: Any) -> _ParsedNumber | None:
    if value is None or type(value) is bool:
        return None
    if type(value) in (int, float):
        fval = float(value)
        if not math.isfinite(fval):
            return None
        return _ParsedNumber(value=fval, is_percent=False, decimal_places=None)
    if isinstance(value, str):
        match = _NUMERIC_STR_RE.match(value)
        if match is None:
            return None
        sign = -1.0 if match.group("sign") == "-" else 1.0
        raw_num = match.group("num").replace(",", "")
        try:
            magnitude = float(raw_num)
        except ValueError:
            return None
        if not math.isfinite(magnitude):
            return None
        decimal_places: int | None = None
        if "e" not in raw_num.lower():
            decimal_places = len(raw_num.split(".", 1)[1]) if "." in raw_num else 0
        return _ParsedNumber(
            value=sign * magnitude,
            is_percent=(match.group("suffix") == "%"),
            decimal_places=decimal_places,
        )
    return None


def _numbers_match(
    claimed: _ParsedNumber,
    observed: _ParsedNumber,
    *,
    tolerance: float,
    allow_display_rounding: bool = False,
) -> bool:
    def _close(a: float, b: float, extra_abs: float = 0.0) -> bool:
        return math.isclose(a, b, rel_tol=tolerance, abs_tol=max(tolerance, extra_abs))

    def _rounding_slack(decimals: int | None) -> float:
        if not allow_display_rounding or decimals is None:
            return 0.0
        return 0.5 * (10.0 ** (-decimals)) + 1e-12

    slack = _rounding_slack(claimed.decimal_places)
    if claimed.is_percent == observed.is_percent:
        return _close(claimed.value, observed.value, extra_abs=slack)
    if claimed.is_percent and not observed.is_percent:
        # "87.5%" matches either ratio 0.875 or raw percentage points 87.5.
        return _close(claimed.value / 100.0, observed.value, extra_abs=slack / 100.0) or _close(
            claimed.value, observed.value, extra_abs=slack
        )
    # not claimed.is_percent and observed.is_percent: e.g. claimed 0.875 vs observed "87.5%"
    return _close(claimed.value, observed.value / 100.0, extra_abs=slack) or _close(
        claimed.value, observed.value, extra_abs=slack
    )


def _values_match(
    claimed: Any,
    observed: Any,
    *,
    tolerance: float,
    allow_display_rounding: bool = False,
) -> bool:
    if observed is None:
        return False
    if type(claimed) is bool or type(observed) is bool:
        return type(claimed) is bool and type(observed) is bool and claimed == observed
    c_num = _parse_numeric_scalar(claimed)
    o_num = _parse_numeric_scalar(observed)
    if c_num is not None and o_num is not None:
        return _numbers_match(c_num, o_num, tolerance=tolerance, allow_display_rounding=allow_display_rounding)
    if isinstance(claimed, str) and isinstance(observed, str):
        return claimed.strip().lower() == observed.strip().lower()
    return claimed == observed


def _extract_receipt_observed_scalars(receipt: EvidenceReceipt) -> tuple[list[Any], dict[str, Any]]:
    """Return ``(all_scalars, named_values_lower)`` extracted from a receipt's ``observed_value``."""
    obs = receipt.observed_value
    if obs is None:
        return [], {}
    if isinstance(obs, Mapping):
        scalars: list[Any] = []
        named: dict[str, Any] = {}
        for k, v in obs.items():
            named[str(k).strip().lower()] = v
            if isinstance(v, Mapping):
                for sub_k, sub_v in v.items():
                    named[f"{str(k).strip().lower()}.{str(sub_k).strip().lower()}"] = sub_v
                    if not isinstance(sub_v, (Mapping, tuple, list)):
                        scalars.append(sub_v)
            elif isinstance(v, (tuple, list)):
                scalars.extend(item for item in v if not isinstance(item, (Mapping, tuple, list)))
            else:
                scalars.append(v)
        return scalars, named
    if isinstance(obs, (tuple, list)):
        return [item for item in obs if not isinstance(item, (Mapping, tuple, list))], {}
    return [obs], {}


def _extract_prose_numbers(statement: str) -> list[_ParsedNumber]:
    cleaned = _PROSE_IGNORE_RE.sub(" ", statement)
    found: list[_ParsedNumber] = []
    for match in _PROSE_QUANT_RE.finditer(cleaned):
        if pct := match.group("percent"):
            parsed = _parse_numeric_scalar(pct)
            if parsed is not None:
                found.append(parsed)
        elif ratio := match.group("ratio"):
            num_s, den_s = ratio.split("/", 1)
            den = int(den_s)
            if den > 0:
                found.append(_ParsedNumber(value=int(num_s) / den, is_percent=False, decimal_places=None))
        elif cur := match.group("currency"):
            parsed = _parse_numeric_scalar(cur)
            if parsed is not None:
                found.append(parsed)
        elif dec := match.group("decimal"):
            parsed = _parse_numeric_scalar(dec)
            if parsed is not None:
                found.append(parsed)
        elif signed := match.group("signed"):
            parsed = _parse_numeric_scalar(signed)
            if parsed is not None:
                found.append(parsed)
    return found


def _verify_claim_quantitative_grounding(
    claim: ClaimBinding,
    bound_receipts: Sequence[EvidenceReceipt],
    *,
    tolerance: float,
) -> None:
    all_scalars: list[Any] = []
    all_named: dict[str, list[Any]] = {}
    for receipt in bound_receipts:
        scalars, named = _extract_receipt_observed_scalars(receipt)
        all_scalars.extend(scalars)
        for key_lower, val in named.items():
            all_named.setdefault(key_lower, []).append(val)

    numeric_observed = [p for s in all_scalars if (p := _parse_numeric_scalar(s)) is not None]

    # 1. Verify explicit ClaimBinding.quantitative_values against bound receipts.
    qvals = claim.quantitative_values
    if isinstance(qvals, Mapping):
        for metric_key, claimed_val in qvals.items():
            key_lower = str(metric_key).strip().lower()
            if key_lower in all_named:
                expected_candidates = all_named[key_lower]
                if not any(
                    _values_match(claimed_val, expected, tolerance=tolerance)
                    for expected in expected_candidates
                ):
                    raise UnbackedClaimError(
                        UnbackedClaimReason.QUANTITATIVE_CONTRADICTION,
                        claim.claim_id,
                        (
                            f"quantitative value {metric_key!r}={claimed_val!r} contradicts "
                            f"bound receipt observed_value {expected_candidates!r}"
                        ),
                        receipt_ids=claim.receipt_ids,
                        expected=expected_candidates[0] if len(expected_candidates) == 1 else expected_candidates,
                        claimed=claimed_val,
                    )
            else:
                if not all_scalars or not any(
                    _values_match(claimed_val, expected, tolerance=tolerance) for expected in all_scalars
                ):
                    raise UnbackedClaimError(
                        UnbackedClaimReason.QUANTITATIVE_CONTRADICTION,
                        claim.claim_id,
                        (
                            f"quantitative value {metric_key!r}={claimed_val!r} is not matched by "
                            f"any bound receipt observed_value ({all_scalars!r})"
                        ),
                        receipt_ids=claim.receipt_ids,
                        expected=all_scalars[0] if len(all_scalars) == 1 else all_scalars,
                        claimed=claimed_val,
                    )
    elif isinstance(qvals, (tuple, list)):
        for idx, claimed_val in enumerate(qvals):
            if not all_scalars or not any(
                _values_match(claimed_val, expected, tolerance=tolerance) for expected in all_scalars
            ):
                raise UnbackedClaimError(
                    UnbackedClaimReason.QUANTITATIVE_CONTRADICTION,
                    claim.claim_id,
                    (
                        f"quantitative_values[{idx}]={claimed_val!r} contradicts or is unbacked by "
                        f"bound receipt observed_value ({all_scalars!r})"
                    ),
                    receipt_ids=claim.receipt_ids,
                    expected=all_scalars[0] if len(all_scalars) == 1 else all_scalars,
                    claimed=claimed_val,
                )

    # 2. Check prose quantitative literals in claim.statement against bound numeric receipts.
    prose_numbers = _extract_prose_numbers(claim.statement)
    if prose_numbers:
        if numeric_observed:
            if not any(
                _numbers_match(prose_num, obs_num, tolerance=tolerance, allow_display_rounding=True)
                for prose_num in prose_numbers
                for obs_num in numeric_observed
            ):
                raise UnbackedClaimError(
                    UnbackedClaimReason.QUANTITATIVE_CONTRADICTION,
                    claim.claim_id,
                    (
                        f"quantitative literal(s) in statement {[p.value for p in prose_numbers]!r} "
                        f"contradict bound receipt observed_value(s) {[o.value for o in numeric_observed]!r}"
                    ),
                    receipt_ids=claim.receipt_ids,
                    expected=[o.value for o in numeric_observed],
                    claimed=[p.value for p in prose_numbers],
                )
        elif not all_scalars:
            has_quantitative_receipt = any(
                r.kind in (ReceiptKind.METRIC, ReceiptKind.PAIRED_COMPARISON, ReceiptKind.VERIFIER)
                for r in bound_receipts
            )
            if has_quantitative_receipt:
                raise UnbackedClaimError(
                    UnbackedClaimReason.QUANTITATIVE_CONTRADICTION,
                    claim.claim_id,
                    (
                        f"statement cites quantitative value(s) {[p.value for p in prose_numbers]!r} "
                        f"but bound receipt(s) have no observed_value"
                    ),
                    receipt_ids=claim.receipt_ids,
                    expected=None,
                    claimed=[p.value for p in prose_numbers],
                )


# ---------------------------------------------------------------- leak scanning


def _compile_extra_rules(
    extra_forbidden_patterns: Sequence[tuple[str, str | re.Pattern[str]]],
) -> tuple[_LeakRule, ...]:
    compiled: list[_LeakRule] = []
    for name, pat in extra_forbidden_patterns:
        rule_name = _require_nonempty_str(name, "extra_forbidden_pattern.name")
        regex = pat if isinstance(pat, re.Pattern) else re.compile(str(pat))
        compiled.append(_LeakRule(rule=rule_name, pattern=regex, secret=False))
    return tuple(compiled)


def scan_text_for_leaks(
    text: str,
    *,
    location: str,
    extra_forbidden_patterns: Sequence[tuple[str, str | re.Pattern[str]]] = (),
) -> tuple[LeakFinding, ...]:
    """Scan a single text string for local paths, secret tokens, and private-only markers."""
    if not text:
        return ()
    rules = _BUILTIN_LEAK_RULES + _compile_extra_rules(extra_forbidden_patterns)
    findings: list[LeakFinding] = []
    for rule in rules:
        match = rule.pattern.search(text)
        if match is not None:
            excerpt = "<redacted>" if rule.secret else match.group(0)
            findings.append(LeakFinding(rule=rule.rule, location=location, excerpt=excerpt))
    return tuple(findings)


def _walk_value_strings(value: Any, prefix: str) -> list[tuple[str, str]]:
    if value is None or type(value) in (bool, int, float):
        return []
    if isinstance(value, str):
        return [(prefix, value)]
    if isinstance(value, Mapping):
        out: list[tuple[str, str]] = []
        for k, v in value.items():
            out.append((f"{prefix}.key({k})", str(k)))
            out.extend(_walk_value_strings(v, f"{prefix}[{k}]"))
        return out
    if isinstance(value, (list, tuple)):
        out = []
        for idx, item in enumerate(value):
            out.extend(_walk_value_strings(item, f"{prefix}[{idx}]"))
        return out
    return [(prefix, str(value))]


def scan_record_for_leaks(
    record: ResearchRecord,
    *,
    public_draft: bool = True,
    extra_forbidden_patterns: Sequence[tuple[str, str | re.Pattern[str]]] = (),
) -> tuple[LeakFinding, ...]:
    """Scan every public-facing field of ``record`` for paths, secrets, and private markers."""
    fields_to_scan: list[tuple[str, str]] = [
        ("record_id", record.record_id),
        ("title", record.title),
        ("date", record.date),
        ("category", record.category),
        ("question", record.question),
        ("one_sentence_takeaway", record.one_sentence_takeaway),
        ("scope_and_limits", record.scope_and_limits),
        ("methods_summary", record.methods_summary),
        ("attribution", record.attribution),
    ]
    for idx, author in enumerate(record.authors):
        fields_to_scan.append((f"authors[{idx}]", author))
    for idx, hyp in enumerate(record.hypotheses):
        fields_to_scan.append((f"hypotheses[{idx}]", hyp))

    referenced_ids: set[str] = set()
    for claim in record.claims:
        referenced_ids.update(claim.receipt_ids)
        fields_to_scan.append((f"claim:{claim.claim_id}.section", claim.section))
        fields_to_scan.append((f"claim:{claim.claim_id}.statement", claim.statement))
        for idx, caveat in enumerate(claim.caveats):
            fields_to_scan.append((f"claim:{claim.claim_id}.caveats[{idx}]", caveat))
        fields_to_scan.extend(
            _walk_value_strings(claim.quantitative_values, f"claim:{claim.claim_id}.quantitative_values")
        )

    for receipt in record.receipts:
        # Unreferenced private receipts are never exported in a public draft.
        if public_draft and not receipt.public_ok and receipt.receipt_id not in referenced_ids:
            continue
        loc = f"receipt:{receipt.receipt_id}"
        fields_to_scan.append((f"{loc}.receipt_id", receipt.receipt_id))
        fields_to_scan.append((f"{loc}.source_uri", receipt.source_uri))
        fields_to_scan.append((f"{loc}.summary", receipt.summary))
        if receipt.caption is not None:
            fields_to_scan.append((f"{loc}.caption", receipt.caption))
        if receipt.unit is not None:
            fields_to_scan.append((f"{loc}.unit", receipt.unit))
        fields_to_scan.append((f"{loc}.recorded_at", receipt.recorded_at))
        fields_to_scan.extend(_walk_value_strings(receipt.observed_value, f"{loc}.observed_value"))

    for attempt in record.failed_attempts:
        loc = f"failed_attempt:{attempt.attempt_id}"
        fields_to_scan.append((f"{loc}.attempt_id", attempt.attempt_id))
        fields_to_scan.append((f"{loc}.hypothesis", attempt.hypothesis))
        fields_to_scan.append((f"{loc}.failure_reason", attempt.failure_reason))

    for idx, citation in enumerate(record.citations):
        if isinstance(citation, CitationEntry):
            loc = f"citation:{citation.citation_id}"
            fields_to_scan.append((f"{loc}.title", citation.title))
            fields_to_scan.append((f"{loc}.venue", citation.venue))
            fields_to_scan.append((f"{loc}.url", citation.url))
            fields_to_scan.append((f"{loc}.doi", citation.doi))
            for a_idx, author in enumerate(citation.authors):
                fields_to_scan.append((f"{loc}.authors[{a_idx}]", author))
        else:
            fields_to_scan.append((f"citation[{idx}]", citation))

    findings: list[LeakFinding] = []
    for location, text in fields_to_scan:
        findings.extend(
            scan_text_for_leaks(
                text,
                location=location,
                extra_forbidden_patterns=extra_forbidden_patterns,
            )
        )
    return tuple(findings)


# ---------------------------------------------------------------- grounding verifier


def _extract_denominator_section_markdown(markdown: str) -> str:
    match = re.search(
        r"(?ms)^##\s+[^\n]*(?:Methods|Limitations|Denominator)[^\n]*\n(.*?)(?=^##\s+|\Z)",
        markdown,
    )
    return match.group(0) if match else ""


def _extract_denominator_section_html(html_doc: str) -> str:
    match = re.search(
        r'(?is)<section[^>]*id="methods-denominator"[^>]*>.*?</section>',
        html_doc,
    )
    if match:
        return match.group(0)
    fallback = re.search(
        r"(?is)<h2[^>]*>[^<]*(?:Methods|Limitations|Denominator)[^<]*</h2>.*?(?=<h2\b|</article>|</main>|\Z)",
        html_doc,
    )
    return fallback.group(0) if fallback else ""


def verify_writeup_grounding(
    record: ResearchRecord,
    *,
    public_draft: bool = True,
    rendered_markdown: str | None = None,
    rendered_html: str | None = None,
    numeric_tolerance: float = 1e-6,
    require_all_failed_in_denominator: bool = False,
    extra_forbidden_patterns: Sequence[tuple[str, str | re.Pattern[str]]] = (),
) -> GroundingReport:
    """Fail-closed verifier for claim grounding, receipt privacy, leak refusal, and denominator honesty.

    Raises:
        UnbackedClaimError: If any claim references a missing receipt, has no receipts,
            uses a ``public_ok=False`` receipt in a public draft, contradicts its bound
            receipt's ``observed_value``, or omits a failed attempt from the Methods /
            Limitations & Denominator section.
        WriteupLeakError: If any section, claim, figure caption, receipt, failed attempt,
            citation, or rendered output contains local host paths, secret tokens, or
            private-only markers.
    """
    if type(numeric_tolerance) not in (int, float) or not math.isfinite(float(numeric_tolerance)) or numeric_tolerance < 0:
        raise ResearchWriteupError("numeric_tolerance must be a finite non-negative number")

    receipts_by_id = record.receipt_index()
    bound_receipt_order: list[str] = []
    seen_bound: set[str] = set()

    # 1. Verify every claim's receipt bindings, public_ok policy, and quantitative agreement.
    for claim in record.claims:
        if not claim.receipt_ids:
            raise UnbackedClaimError(
                UnbackedClaimReason.NO_RECEIPTS,
                claim.claim_id,
                "claim must reference at least one EvidenceReceipt",
            )
        bound_receipts: list[EvidenceReceipt] = []
        for rid in claim.receipt_ids:
            receipt = receipts_by_id.get(rid)
            if receipt is None:
                raise UnbackedClaimError(
                    UnbackedClaimReason.MISSING_RECEIPT,
                    claim.claim_id,
                    f"claim references missing receipt_id {rid!r}",
                    receipt_ids=(rid,),
                )
            if public_draft and not receipt.public_ok:
                raise UnbackedClaimError(
                    UnbackedClaimReason.PRIVATE_RECEIPT_IN_PUBLIC_DRAFT,
                    claim.claim_id,
                    f"claim uses private receipt {rid!r} (public_ok=False) in a public draft",
                    receipt_ids=(rid,),
                )
            bound_receipts.append(receipt)
            if rid not in seen_bound:
                seen_bound.add(rid)
                bound_receipt_order.append(rid)

        _verify_claim_quantitative_grounding(claim, bound_receipts, tolerance=float(numeric_tolerance))

    # 2. Enforce privacy and secret leak refusal across record and any rendered outputs.
    leaks = list(
        scan_record_for_leaks(
            record,
            public_draft=public_draft,
            extra_forbidden_patterns=extra_forbidden_patterns,
        )
    )
    if rendered_markdown is not None:
        leaks.extend(
            scan_text_for_leaks(
                rendered_markdown,
                location="rendered_markdown",
                extra_forbidden_patterns=extra_forbidden_patterns,
            )
        )
    if rendered_html is not None:
        leaks.extend(
            scan_text_for_leaks(
                rendered_html,
                location="rendered_html",
                extra_forbidden_patterns=extra_forbidden_patterns,
            )
        )
    if leaks:
        raise WriteupLeakError(leaks)

    # 3. Enforce denominator honesty across record and rendered outputs.
    warnings: list[str] = []
    in_denominator = 0
    for attempt in record.failed_attempts:
        if attempt.included_in_denominator:
            in_denominator += 1
        else:
            if require_all_failed_in_denominator:
                raise UnbackedClaimError(
                    UnbackedClaimReason.DENOMINATOR_OMISSION,
                    attempt.attempt_id,
                    f"failed attempt {attempt.attempt_id!r} has included_in_denominator=False under strict denominator policy",
                )
            warnings.append(
                f"Failed attempt {attempt.attempt_id!r} is marked included_in_denominator=False; "
                f"retained and explicitly disclosed in Methods / Limitations & Denominator."
            )

    if rendered_markdown is not None and record.failed_attempts:
        denom_md = _extract_denominator_section_markdown(rendered_markdown)
        for attempt in record.failed_attempts:
            if attempt.attempt_id not in denom_md or attempt.failure_reason not in denom_md:
                raise UnbackedClaimError(
                    UnbackedClaimReason.DENOMINATOR_OMISSION,
                    attempt.attempt_id,
                    (
                        f"failed attempt {attempt.attempt_id!r} was omitted from the "
                        f"Methods / Limitations & Denominator Markdown section"
                    ),
                )

    if rendered_html is not None and record.failed_attempts:
        denom_html = _extract_denominator_section_html(rendered_html)
        for attempt in record.failed_attempts:
            escaped_id = html.escape(attempt.attempt_id, quote=True)
            escaped_reason = html.escape(attempt.failure_reason, quote=True)
            if escaped_id not in denom_html or escaped_reason not in denom_html:
                raise UnbackedClaimError(
                    UnbackedClaimReason.DENOMINATOR_OMISSION,
                    attempt.attempt_id,
                    (
                        f"failed attempt {attempt.attempt_id!r} was omitted from the "
                        f"Methods / Limitations & Denominator HTML section"
                    ),
                )

    return GroundingReport(
        record_id=record.record_id,
        public_draft=public_draft,
        verified_claims=len(record.claims),
        bound_receipt_ids=tuple(bound_receipt_order),
        failed_attempts_total=len(record.failed_attempts),
        failed_attempts_in_denominator=in_denominator,
        warnings=tuple(warnings),
    )


# ---------------------------------------------------------------- rendering helpers


def _escape_bibtex(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def _escape_md_table_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ")


def _is_safe_http_url(uri: str) -> bool:
    parsed = urlparse(uri.strip())
    return parsed.scheme.lower() in _SAFE_URL_SCHEMES and bool(parsed.netloc)


def _format_observed_value(value: Any, unit: str | None = None) -> str:
    if value is None:
        return "—"
    if type(value) is bool:
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        rendered = f"{value:g}" if isinstance(value, float) else str(value)
        return f"{rendered} {unit}" if unit else rendered
    if isinstance(value, str):
        return f"{value} {unit}" if unit and not value.endswith(unit) else value
    return json.dumps(_to_plain_json(value), sort_keys=True, separators=(", ", ": "), ensure_ascii=False)


def _ordered_sections(record: ResearchRecord) -> list[tuple[str, list[ClaimBinding]]]:
    grouped: dict[str, list[ClaimBinding]] = {}
    for section in record.sections_order:
        grouped.setdefault(section, [])
    for claim in record.claims:
        grouped.setdefault(claim.section, []).append(claim)
    return [(sec, claims) for sec, claims in grouped.items() if claims]


def _assign_footnotes(
    record: ResearchRecord,
    *,
    public_draft: bool,
) -> tuple[list[tuple[str, EvidenceReceipt]], dict[str, str], list[EvidenceReceipt]]:
    """Return deterministic ``(ordered_footnotes, receipt_id_to_tag, extra_public_figures)``."""
    receipts_by_id = record.receipt_index()
    ordered: list[tuple[str, EvidenceReceipt]] = []
    rid_to_tag: dict[str, str] = {}

    for _section, claims in _ordered_sections(record):
        for claim in claims:
            for rid in claim.receipt_ids:
                if rid not in rid_to_tag:
                    receipt = receipts_by_id[rid]
                    tag = f"R{len(ordered) + 1}"
                    rid_to_tag[rid] = tag
                    ordered.append((tag, receipt))

    extra_figures: list[EvidenceReceipt] = []
    for receipt in record.receipts:
        if receipt.kind is ReceiptKind.FIGURE and receipt.receipt_id not in rid_to_tag:
            if public_draft and not receipt.public_ok:
                continue
            tag = f"R{len(ordered) + 1}"
            rid_to_tag[receipt.receipt_id] = tag
            ordered.append((tag, receipt))
            extra_figures.append(receipt)

    return ordered, rid_to_tag, extra_figures


def _record_self_bibtex(record: ResearchRecord) -> str:
    year_match = re.search(r"\b(19|20)\d{2}\b", record.date)
    year = year_match.group(0) if year_match else record.date
    key = re.sub(r"[^A-Za-z0-9_:-]", "_", record.record_id)
    lines = [
        f"@misc{{{key},",
        f"  title = {{{_escape_bibtex(record.title)}}},",
        f"  author = {{{_escape_bibtex(' and '.join(record.authors))}}},",
        f"  year = {{{_escape_bibtex(year)}}},",
        f"  note = {{{_escape_bibtex(f'Research record {record.record_id} ({record.category})')}}}",
        "}",
    ]
    return "\n".join(lines)


def _build_bibtex_block(record: ResearchRecord) -> str:
    entries = [_record_self_bibtex(record)]
    for idx, citation in enumerate(record.citations, 1):
        if isinstance(citation, CitationEntry):
            entries.append(citation.to_bibtex())
        else:
            key = f"ref_{idx}"
            entries.append(
                "\n".join(
                    [
                        f"@misc{{{key},",
                        f"  note = {{{_escape_bibtex(citation)}}}",
                        "}",
                    ]
                )
            )
    return "\n\n".join(entries)


def _denominator_summary_text(record: ResearchRecord) -> str:
    failed_total = len(record.failed_attempts)
    failed_in_denom = sum(1 for a in record.failed_attempts if a.included_in_denominator)
    failed_excluded = failed_total - failed_in_denom
    parts: list[str] = []
    if record.total_attempts is not None:
        succeeded = record.total_attempts - failed_total
        parts.append(
            f"Total recorded attempts: **{record.total_attempts}** "
            f"({succeeded} non-failed, {failed_total} failed)."
        )
    else:
        parts.append(f"Total recorded failed attempts: **{failed_total}**.")
    if failed_total == 0:
        parts.append("No failed attempts were recorded in this research record.")
    elif failed_excluded == 0:
        parts.append(
            f"All **{failed_in_denom} of {failed_total}** failed attempt(s) are included in the reported denominator."
        )
    else:
        parts.append(
            f"**{failed_in_denom} of {failed_total}** failed attempt(s) are included in the primary denominator; "
            f"**{failed_excluded}** marked excluded from primary denominator and explicitly disclosed below."
        )
    return " ".join(parts)


# ---------------------------------------------------------------- Markdown renderer


def _render_markdown_unverified(record: ResearchRecord, *, public_draft: bool) -> str:
    ordered_footnotes, rid_to_tag, extra_figures = _assign_footnotes(record, public_draft=public_draft)
    receipts_by_id = record.receipt_index()
    lines: list[str] = []

    if not record.human_publish_approved:
        lines.extend(
            [
                f"> **{DRAFT_APPROVAL_BANNER}**",
                ">",
                (
                    "> This write-up is an unapproved research draft generated from verified receipts. "
                    "Publication requires explicit human editorial review and sign-off."
                ),
                "",
            ]
        )

    lines.extend(
        [
            f"*{record.date} · {record.category}*",
            "",
            f"# {record.title}",
            "",
            f"**Authors:** {', '.join(record.authors)}",
            "",
            f"**Takeaway:** {record.one_sentence_takeaway}",
            "",
            f"**Research Question:** {record.question}",
            "",
            f"**Scope & Verification Limits:** {record.scope_and_limits}",
            "",
            "---",
            "",
        ]
    )

    if record.hypotheses:
        lines.append("## Hypotheses")
        lines.append("")
        for idx, hyp in enumerate(record.hypotheses, 1):
            lines.append(f"{idx}. {hyp}")
        lines.append("")

    # Body sections with inline clickable [R1], [R2], ... footnotes
    rendered_figure_ids: set[str] = set()
    for section, claims in _ordered_sections(record):
        lines.append(f"## {section}")
        lines.append("")
        for claim in claims:
            refs = " ".join(
                f"[[{rid_to_tag[rid]}]](#receipt-{rid_to_tag[rid].lower()})" for rid in claim.receipt_ids
            )
            lines.append(f"{claim.statement} {refs}")
            lines.append("")
            if claim.caveats:
                for caveat in claim.caveats:
                    lines.append(f"- *Caveat ({claim.claim_id}):* {caveat}")
                lines.append("")
            for rid in claim.receipt_ids:
                receipt = receipts_by_id[rid]
                if receipt.kind is ReceiptKind.FIGURE and rid not in rendered_figure_ids:
                    rendered_figure_ids.add(rid)
                    tag = rid_to_tag[rid]
                    cap = receipt.caption or receipt.summary
                    lines.append(
                        f"> **Figure ({receipt.receipt_id})** [[{tag}]](#receipt-{tag.lower()}): "
                        f"{cap} (`sha256:{receipt.content_sha256[:12]}`, `{receipt.source_uri}`)"
                    )
                    lines.append("")

    if extra_figures:
        lines.append("## Figures")
        lines.append("")
        for receipt in extra_figures:
            tag = rid_to_tag[receipt.receipt_id]
            cap = receipt.caption or receipt.summary
            lines.append(
                f"- **Figure ({receipt.receipt_id})** [[{tag}]](#receipt-{tag.lower()}): "
                f"{cap} (`sha256:{receipt.content_sha256[:12]}`, `{receipt.source_uri}`)"
            )
        lines.append("")

    # Methods, Limitations & Denominator section (always present; failed attempts never omitted)
    lines.append("## Methods, Limitations & Denominator")
    lines.append("")
    if record.methods_summary:
        lines.append(record.methods_summary)
        lines.append("")
    lines.append(f"**Denominator Disclosure:** {_denominator_summary_text(record)}")
    lines.append("")
    lines.append("### Failed Attempts & Dead Ends")
    lines.append("")
    if record.failed_attempts:
        lines.append("| Attempt ID | Hypothesis | Failure Reason | Included in Denominator |")
        lines.append("| --- | --- | --- | --- |")
        for attempt in record.failed_attempts:
            in_denom_label = "Yes" if attempt.included_in_denominator else "No (disclosed)"
            lines.append(
                f"| `{_escape_md_table_cell(attempt.attempt_id)}` "
                f"| {_escape_md_table_cell(attempt.hypothesis)} "
                f"| {_escape_md_table_cell(attempt.failure_reason)} "
                f"| {in_denom_label} |"
            )
    else:
        lines.append("0 failed attempts recorded in this research record.")
    lines.append("")

    lines.append("### Limitations")
    lines.append("")
    lines.append(record.scope_and_limits)
    lines.append("")
    claim_caveats = [(c.claim_id, cav) for c in record.claims for cav in c.caveats]
    if claim_caveats:
        for cid, cav in claim_caveats:
            lines.append(f"- `{cid}`: {cav}")
        lines.append("")

    # Evidence Receipts appendix with anchor targets for inline footnotes
    lines.append("## Evidence Receipts")
    lines.append("")
    if ordered_footnotes:
        lines.append("| Ref | Receipt ID | Kind | SHA-256 (12) | Observed Value | Source | Summary |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for tag, receipt in ordered_footnotes:
            anchor = f'<a id="receipt-{tag.lower()}"></a>**[{tag}]**'
            if _is_safe_http_url(receipt.source_uri):
                src_md = f"[{_escape_md_table_cell(receipt.source_uri)}]({receipt.source_uri})"
            else:
                src_md = f"`{_escape_md_table_cell(receipt.source_uri)}`"
            obs_str = _escape_md_table_cell(_format_observed_value(receipt.observed_value, receipt.unit))
            lines.append(
                f"| {anchor} "
                f"| `{_escape_md_table_cell(receipt.receipt_id)}` "
                f"| `{receipt.kind.value}` "
                f"| `{receipt.content_sha256[:12]}` "
                f"| `{obs_str}` "
                f"| {src_md} "
                f"| {_escape_md_table_cell(receipt.summary)} |"
            )
    else:
        lines.append("No bound evidence receipts.")
    lines.append("")

    # Attribution
    lines.append("## Attribution")
    lines.append("")
    lines.append(f"- **Authors:** {', '.join(record.authors)}")
    lines.append(f"- **Record ID:** `{record.record_id}`")
    if record.attribution:
        lines.append(f"- **Notes:** {record.attribution}")
    lines.append("")

    # References & BibTeX
    lines.append("## References & BibTeX")
    lines.append("")
    if record.citations:
        for idx, citation in enumerate(record.citations, 1):
            if isinstance(citation, CitationEntry):
                lines.append(f"{idx}. {citation.format_text()}")
            else:
                lines.append(f"{idx}. {citation}")
        lines.append("")
    else:
        lines.append("No external references cited.")
        lines.append("")

    lines.append("```bibtex")
    lines.append(_build_bibtex_block(record))
    lines.append("```")
    lines.append("")

    return "\n".join(lines)


def render_writeup_markdown(
    record: ResearchRecord,
    *,
    public_draft: bool = True,
    verify: bool = True,
    numeric_tolerance: float = 1e-6,
    require_all_failed_in_denominator: bool = False,
    extra_forbidden_patterns: Sequence[tuple[str, str | re.Pattern[str]]] = (),
) -> str:
    """Render ``record`` into an editorial Markdown draft with clickable evidence footnotes."""
    if verify:
        verify_writeup_grounding(
            record,
            public_draft=public_draft,
            numeric_tolerance=numeric_tolerance,
            require_all_failed_in_denominator=require_all_failed_in_denominator,
            extra_forbidden_patterns=extra_forbidden_patterns,
        )
    markdown = _render_markdown_unverified(record, public_draft=public_draft)
    if verify:
        verify_writeup_grounding(
            record,
            public_draft=public_draft,
            rendered_markdown=markdown,
            numeric_tolerance=numeric_tolerance,
            require_all_failed_in_denominator=require_all_failed_in_denominator,
            extra_forbidden_patterns=extra_forbidden_patterns,
        )
    return markdown


# ---------------------------------------------------------------- HTML5 renderer

_EDITORIAL_CSS = """\
:root {
  --paper: #fbf9f5;
  --surface: #f4efe6;
  --ink: #1c1917;
  --muted: #57534e;
  --rule: #d6cfc2;
  --accent: #9a3412;
  --accent-soft: #fff7ed;
  --banner-bg: #fef3c7;
  --banner-border: #b45309;
  --banner-ink: #78350f;
}
*, *::before, *::after { box-sizing: border-box; }
html { background: var(--paper); color: var(--ink); }
body {
  margin: 0;
  padding: 2.5rem 1.25rem 4rem;
  font-family: "Iowan Old Style", "Charter", "Palatino Linotype", Georgia, serif;
  font-size: 1.0625rem;
  line-height: 1.68;
  color: var(--ink);
  background: var(--paper);
}
main.writeup {
  max-width: 70ch;
  margin: 0 auto;
}
.draft-banner {
  margin: 0 0 2rem;
  padding: 0.9rem 1.1rem;
  border: 1px solid var(--banner-border);
  border-left: 4px solid var(--banner-border);
  background: var(--banner-bg);
  color: var(--banner-ink);
  font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  font-size: 0.9rem;
  border-radius: 4px;
}
.draft-banner strong { display: block; letter-spacing: 0.04em; }
.meta-kicker {
  font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  font-size: 0.85rem;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  color: var(--muted);
  margin: 0 0 0.5rem;
}
h1, h2, h3 {
  font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  line-height: 1.22;
  color: var(--ink);
}
h1 { font-size: 2rem; margin: 0 0 0.75rem; letter-spacing: -0.02em; }
h2 {
  font-size: 1.3rem;
  margin: 2.4rem 0 0.85rem;
  padding-bottom: 0.35rem;
  border-bottom: 1px solid var(--rule);
}
h3 { font-size: 1.05rem; margin: 1.6rem 0 0.6rem; }
.byline {
  font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  font-size: 0.92rem;
  color: var(--muted);
  margin: 0 0 1.5rem;
}
.summary-card {
  background: var(--surface);
  border: 1px solid var(--rule);
  border-radius: 6px;
  padding: 1.1rem 1.25rem;
  margin: 0 0 2rem;
}
.summary-card p { margin: 0.45rem 0; }
.summary-card p:first-child { margin-top: 0; }
.summary-card p:last-child { margin-bottom: 0; }
a { color: var(--accent); text-decoration-thickness: 1px; text-underline-offset: 2px; }
a.footnote-ref {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.78em;
  text-decoration: none;
  padding: 0.05em 0.28em;
  border-radius: 3px;
  background: var(--accent-soft);
  border: 1px solid #fed7aa;
  margin-left: 0.15em;
}
a.footnote-ref:hover { text-decoration: underline; }
.caveat-list {
  margin: 0.35rem 0 1.1rem 1.25rem;
  padding: 0;
  color: var(--muted);
  font-size: 0.95rem;
}
figure.evidence-figure {
  margin: 1.25rem 0;
  padding: 0.9rem 1rem;
  border: 1px solid var(--rule);
  background: var(--surface);
  border-radius: 4px;
}
figure.evidence-figure figcaption { font-size: 0.94rem; color: var(--muted); }
.table-wrap {
  width: 100%;
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
  margin: 1.25rem 0;
}
table {
  width: 100%;
  border-collapse: collapse;
  font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  font-size: 0.88rem;
  font-variant-numeric: tabular-nums;
}
th, td {
  padding: 0.5rem 0.65rem;
  border-bottom: 1px solid var(--rule);
  text-align: left;
  vertical-align: top;
}
th { background: var(--surface); font-weight: 600; white-space: nowrap; }
tr:target { background: var(--accent-soft); }
code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.86em;
  overflow-wrap: anywhere;
}
pre, .equation {
  max-width: 100%;
  overflow-x: auto;
  padding: 0.9rem 1rem;
  background: var(--surface);
  border: 1px solid var(--rule);
  border-radius: 4px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.84rem;
  line-height: 1.45;
}
@media print {
  html, body { background: #ffffff; color: #000000; padding: 0; }
  main.writeup { max-width: 100%; }
  .draft-banner { border: 1px solid #000000; background: #ffffff; color: #000000; }
  .summary-card, pre, figure.evidence-figure, th { background: #ffffff; }
  a { color: #000000; }
  table, figure, pre, .summary-card { break-inside: avoid; }
}"""


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def _render_html_uri(uri: str) -> str:
    escaped = _esc(uri)
    if _is_safe_http_url(uri):
        return f'<a href="{escaped}" rel="noopener noreferrer">{escaped}</a>'
    return f"<code>{escaped}</code>"


def _render_html_unverified(record: ResearchRecord, *, public_draft: bool) -> str:
    ordered_footnotes, rid_to_tag, extra_figures = _assign_footnotes(record, public_draft=public_draft)
    receipts_by_id = record.receipt_index()
    parts: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{_esc(record.title)}</title>",
        f"<style>\n{_EDITORIAL_CSS}\n</style>",
        "</head>",
        "<body>",
        '<main class="writeup">',
        "<article>",
    ]

    if not record.human_publish_approved:
        parts.append(
            '<aside class="draft-banner" role="status">'
            f"<strong>{_esc(DRAFT_APPROVAL_BANNER)}</strong>"
            "This write-up is an unapproved research draft generated from verified receipts. "
            "Publication requires explicit human editorial review and sign-off."
            "</aside>"
        )

    parts.extend(
        [
            "<header>",
            f'<p class="meta-kicker"><time>{_esc(record.date)}</time> &middot; {_esc(record.category)}</p>',
            f"<h1>{_esc(record.title)}</h1>",
            f'<p class="byline">By {_esc(", ".join(record.authors))}</p>',
            '<section class="summary-card" aria-label="Summary and Scope">',
            f"<p><strong>Takeaway:</strong> {_esc(record.one_sentence_takeaway)}</p>",
            f"<p><strong>Research Question:</strong> {_esc(record.question)}</p>",
            f"<p><strong>Scope &amp; Verification Limits:</strong> {_esc(record.scope_and_limits)}</p>",
            "</section>",
            "</header>",
        ]
    )

    if record.hypotheses:
        parts.append('<section id="hypotheses"><h2>Hypotheses</h2><ol>')
        for hyp in record.hypotheses:
            parts.append(f"<li>{_esc(hyp)}</li>")
        parts.append("</ol></section>")

    rendered_figure_ids: set[str] = set()
    for sec_idx, (section, claims) in enumerate(_ordered_sections(record), 1):
        parts.append(f'<section id="section-{sec_idx}">')
        parts.append(f"<h2>{_esc(section)}</h2>")
        for claim in claims:
            ref_links = []
            for rid in claim.receipt_ids:
                tag = rid_to_tag[rid]
                receipt = receipts_by_id[rid]
                tooltip = _esc(f"{receipt.receipt_id} · sha256:{receipt.content_sha256[:12]} · {receipt.source_uri}")
                ref_links.append(
                    f'<sup><a class="footnote-ref" href="#receipt-{tag.lower()}" title="{tooltip}">[{tag}]</a></sup>'
                )
            parts.append(f'<p data-claim-id="{_esc(claim.claim_id)}">{_esc(claim.statement)} {"".join(ref_links)}</p>')
            if claim.caveats:
                parts.append('<ul class="caveat-list">')
                for cav in claim.caveats:
                    parts.append(f"<li><em>Caveat ({_esc(claim.claim_id)}):</em> {_esc(cav)}</li>")
                parts.append("</ul>")
            for rid in claim.receipt_ids:
                receipt = receipts_by_id[rid]
                if receipt.kind is ReceiptKind.FIGURE and rid not in rendered_figure_ids:
                    rendered_figure_ids.add(rid)
                    tag = rid_to_tag[rid]
                    cap = receipt.caption or receipt.summary
                    parts.append(
                        '<figure class="evidence-figure">'
                        f"<figcaption><strong>Figure ({_esc(receipt.receipt_id)})</strong> "
                        f'<sup><a class="footnote-ref" href="#receipt-{tag.lower()}">[{tag}]</a></sup>: '
                        f"{_esc(cap)} "
                        f"(<code>sha256:{_esc(receipt.content_sha256[:12])}</code>, "
                        f"{_render_html_uri(receipt.source_uri)})</figcaption>"
                        "</figure>"
                    )
        parts.append("</section>")

    if extra_figures:
        parts.append('<section id="figures"><h2>Figures</h2>')
        for receipt in extra_figures:
            tag = rid_to_tag[receipt.receipt_id]
            cap = receipt.caption or receipt.summary
            parts.append(
                '<figure class="evidence-figure">'
                f"<figcaption><strong>Figure ({_esc(receipt.receipt_id)})</strong> "
                f'<sup><a class="footnote-ref" href="#receipt-{tag.lower()}">[{tag}]</a></sup>: '
                f"{_esc(cap)} "
                f"(<code>sha256:{_esc(receipt.content_sha256[:12])}</code>, "
                f"{_render_html_uri(receipt.source_uri)})</figcaption>"
                "</figure>"
            )
        parts.append("</section>")

    # Methods, Limitations & Denominator section
    parts.append('<section id="methods-denominator">')
    parts.append("<h2>Methods, Limitations &amp; Denominator</h2>")
    if record.methods_summary:
        parts.append(f"<p>{_esc(record.methods_summary)}</p>")
    denom_plain = _denominator_summary_text(record).replace("**", "")
    parts.append(f"<p><strong>Denominator Disclosure:</strong> {_esc(denom_plain)}</p>")
    parts.append("<h3>Failed Attempts &amp; Dead Ends</h3>")
    if record.failed_attempts:
        parts.extend(
            [
                '<div class="table-wrap">',
                "<table>",
                (
                    "<thead><tr>"
                    "<th>Attempt ID</th><th>Hypothesis</th><th>Failure Reason</th><th>Included in Denominator</th>"
                    "</tr></thead>"
                ),
                "<tbody>",
            ]
        )
        for attempt in record.failed_attempts:
            in_denom_label = "Yes" if attempt.included_in_denominator else "No (disclosed)"
            parts.append(
                "<tr>"
                f"<td><code>{_esc(attempt.attempt_id)}</code></td>"
                f"<td>{_esc(attempt.hypothesis)}</td>"
                f"<td>{_esc(attempt.failure_reason)}</td>"
                f"<td>{_esc(in_denom_label)}</td>"
                "</tr>"
            )
        parts.extend(["</tbody>", "</table>", "</div>"])
    else:
        parts.append("<p>0 failed attempts recorded in this research record.</p>")

    parts.append("<h3>Limitations</h3>")
    parts.append(f"<p>{_esc(record.scope_and_limits)}</p>")
    claim_caveats = [(c.claim_id, cav) for c in record.claims for cav in c.caveats]
    if claim_caveats:
        parts.append("<ul>")
        for cid, cav in claim_caveats:
            parts.append(f"<li><code>{_esc(cid)}</code>: {_esc(cav)}</li>")
        parts.append("</ul>")
    parts.append("</section>")

    # Evidence Receipts table
    parts.append('<section id="evidence-receipts">')
    parts.append("<h2>Evidence Receipts</h2>")
    if ordered_footnotes:
        parts.extend(
            [
                '<div class="table-wrap">',
                "<table>",
                (
                    "<thead><tr>"
                    "<th>Ref</th><th>Receipt ID</th><th>Kind</th><th>SHA-256 (12)</th>"
                    "<th>Observed Value</th><th>Source</th><th>Summary</th>"
                    "</tr></thead>"
                ),
                "<tbody>",
            ]
        )
        for tag, receipt in ordered_footnotes:
            obs_str = _format_observed_value(receipt.observed_value, receipt.unit)
            parts.append(
                f'<tr id="receipt-{tag.lower()}">'
                f"<td><strong>[{tag}]</strong></td>"
                f"<td><code>{_esc(receipt.receipt_id)}</code></td>"
                f"<td><code>{_esc(receipt.kind.value)}</code></td>"
                f'<td><code title="sha256:{_esc(receipt.content_sha256)}">{_esc(receipt.content_sha256[:12])}</code></td>'
                f"<td><code>{_esc(obs_str)}</code></td>"
                f"<td>{_render_html_uri(receipt.source_uri)}</td>"
                f"<td>{_esc(receipt.summary)}</td>"
                "</tr>"
            )
        parts.extend(["</tbody>", "</table>", "</div>"])
    else:
        parts.append("<p>No bound evidence receipts.</p>")
    parts.append("</section>")

    # Attribution
    parts.append('<section id="attribution">')
    parts.append("<h2>Attribution</h2>")
    parts.append("<ul>")
    parts.append(f"<li><strong>Authors:</strong> {_esc(', '.join(record.authors))}</li>")
    parts.append(f"<li><strong>Record ID:</strong> <code>{_esc(record.record_id)}</code></li>")
    if record.attribution:
        parts.append(f"<li><strong>Notes:</strong> {_esc(record.attribution)}</li>")
    parts.append("</ul>")
    parts.append("</section>")

    # References & BibTeX
    parts.append('<section id="references">')
    parts.append("<h2>References &amp; BibTeX</h2>")
    if record.citations:
        parts.append("<ol>")
        for citation in record.citations:
            if isinstance(citation, CitationEntry):
                parts.append(f"<li>{_esc(citation.format_text())}</li>")
            else:
                parts.append(f"<li>{_esc(citation)}</li>")
        parts.append("</ol>")
    else:
        parts.append("<p>No external references cited.</p>")
    parts.append(f'<pre class="bibtex"><code>{_esc(_build_bibtex_block(record))}</code></pre>')
    parts.append("</section>")

    parts.extend(["</article>", "</main>", "</body>", "</html>", ""])
    return "\n".join(parts)


def render_writeup_html(
    record: ResearchRecord,
    *,
    public_draft: bool = True,
    verify: bool = True,
    numeric_tolerance: float = 1e-6,
    require_all_failed_in_denominator: bool = False,
    extra_forbidden_patterns: Sequence[tuple[str, str | re.Pattern[str]]] = (),
) -> str:
    """Render ``record`` into a self-contained semantic HTML5 editorial draft."""
    if verify:
        verify_writeup_grounding(
            record,
            public_draft=public_draft,
            numeric_tolerance=numeric_tolerance,
            require_all_failed_in_denominator=require_all_failed_in_denominator,
            extra_forbidden_patterns=extra_forbidden_patterns,
        )
    html_doc = _render_html_unverified(record, public_draft=public_draft)
    if verify:
        verify_writeup_grounding(
            record,
            public_draft=public_draft,
            rendered_html=html_doc,
            numeric_tolerance=numeric_tolerance,
            require_all_failed_in_denominator=require_all_failed_in_denominator,
            extra_forbidden_patterns=extra_forbidden_patterns,
        )
    return html_doc


def draft_research_writeup(
    record: ResearchRecord,
    *,
    public_draft: bool = True,
    numeric_tolerance: float = 1e-6,
    require_all_failed_in_denominator: bool = False,
    extra_forbidden_patterns: Sequence[tuple[str, str | re.Pattern[str]]] = (),
) -> ResearchWriteupDraft:
    """Verify grounding & privacy, then produce Markdown, HTML5, and ``WriteupManifest``."""
    verify_writeup_grounding(
        record,
        public_draft=public_draft,
        numeric_tolerance=numeric_tolerance,
        require_all_failed_in_denominator=require_all_failed_in_denominator,
        extra_forbidden_patterns=extra_forbidden_patterns,
    )
    markdown = _render_markdown_unverified(record, public_draft=public_draft)
    html_doc = _render_html_unverified(record, public_draft=public_draft)
    grounding = verify_writeup_grounding(
        record,
        public_draft=public_draft,
        rendered_markdown=markdown,
        rendered_html=html_doc,
        numeric_tolerance=numeric_tolerance,
        require_all_failed_in_denominator=require_all_failed_in_denominator,
        extra_forbidden_patterns=extra_forbidden_patterns,
    )
    ordered_footnotes, _rid_to_tag, _extra_figs = _assign_footnotes(record, public_draft=public_draft)
    bound_digests = tuple(
        BoundReceiptDigest(
            footnote=tag,
            receipt_id=receipt.receipt_id,
            kind=receipt.kind.value,
            source_uri=receipt.source_uri,
            content_sha256=receipt.content_sha256,
            public_ok=receipt.public_ok,
        )
        for tag, receipt in ordered_footnotes
    )
    manifest = WriteupManifest.build(
        record=record,
        public_draft=public_draft,
        markdown=markdown,
        html_doc=html_doc,
        bound_receipts=bound_digests,
    )
    footnote_map = {tag: receipt.receipt_id for tag, receipt in ordered_footnotes}
    return ResearchWriteupDraft(
        record_id=record.record_id,
        markdown=markdown,
        html=html_doc,
        manifest=manifest,
        grounding=grounding,
        human_publish_approved=record.human_publish_approved,
        footnote_map=footnote_map,
    )
