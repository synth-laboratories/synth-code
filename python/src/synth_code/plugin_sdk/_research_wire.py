"""Bounded canonical JSON, identity and visibility."""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .contracts import Capability

__all__ = (
    "ALLOWED_CAPABILITIES",
    "KIND_PREFIX",
    "LIMITS",
    "RESEARCH_OBJECT_SCHEMA_VERSION",
    "AuthorKind",
    "ContractError",
    "ContractErrorCode",
    "ObjectRef",
    "Provenance",
    "RedactionTier",
    "ResearchObjectKind",
    "VisibilityPolicy",
    "VisibilityScope",
    "canonical_json_bytes",
    "check_exact_keys",
    "loads_strict_json",
    "new_object_id",
    "sha256_canonical",
    "to_plain_dict",
    "validate_object_id",
)

RESEARCH_OBJECT_SCHEMA_VERSION = "synth.research.object.v1"
PLUGIN_EVENT_SCHEMA_VERSION = "synth.plugin.event.v1"
ALLOWED_CAPABILITIES = frozenset(cap.value for cap in Capability)


@dataclass(frozen=True, slots=True)
class _Limits:
    max_object_bytes: int = 65_536
    max_event_bytes: int = 65_536
    max_title_len: int = 256
    max_text_len: int = 8_192
    max_slug_len: int = 128
    max_idem_key_len: int = 160
    max_locator_len: int = 512
    max_refs_per_object: int = 64
    max_metrics_per_result: int = 128
    max_tags_per_object: int = 32
    max_attributions: int = 32
    max_subscribers: int = 128
    default_queue_depth: int = 64
    max_queue_depth: int = 256
    max_dedupe_window: int = 1_024
    max_json_depth: int = 16
    max_json_nodes: int = 1_024
    max_seed_count: int = 10_000


LIMITS = _Limits()

_CROCKFORD_B32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ULID_BODY_RE = re.compile(r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SOURCE_REV_RE = re.compile(r"^(?:[0-9a-f]{7,64}|sha256:[0-9a-f]{64}|rev:[A-Za-z0-9._-]{1,96})$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


class ContractErrorCode(StrEnum):
    SCHEMA_VERSION_MISMATCH = "schema_version_mismatch"
    INVALID_JSON = "invalid_json"
    DUPLICATE_JSON_KEY = "duplicate_json_key"
    UNKNOWN_FIELDS = "unknown_fields"
    MISSING_FIELDS = "missing_fields"
    INVALID_FIELD = "invalid_field"
    INVALID_ID = "invalid_id"
    DIGEST_MISMATCH = "digest_mismatch"
    INVALID_TRANSITION = "invalid_transition"
    REVISION_CONFLICT = "revision_conflict"
    VISIBILITY_ESCALATION_DENIED = "visibility_escalation_denied"
    ANTI_WAKE_VIOLATION = "anti_wake_violation"
    PERMISSION_DENIED = "permission_denied"
    LIMIT_EXCEEDED = "limit_exceeded"
    DUPLICATE_SUBSCRIBER = "duplicate_subscriber"
    UNKNOWN_SUBSCRIBER = "unknown_subscriber"
    UNKNOWN_PROFILE = "unknown_profile"
    MISSING_MEASUREMENT_COERCION = "missing_measurement_coercion"


class ContractError(ValueError):
    """Typed fail-closed error raised at Research Object and Event Router boundaries."""

    def __init__(self, code: ContractErrorCode, field: str, detail: str) -> None:
        self.code, self.field, self.detail = code, field, detail
        super().__init__(f"[{code.value}] {field}: {detail}")


def _require(condition: bool, code: ContractErrorCode, field: str, detail: str) -> None:
    if not condition:
        raise ContractError(code, field, detail)


def _req_str(value: object, field: str, *, max_len: int, allow_newlines: bool = False) -> str:
    _require(
        isinstance(value, str) and bool(value.strip()),
        ContractErrorCode.INVALID_FIELD,
        field,
        "expected non-empty string",
    )
    assert isinstance(value, str)
    _require(
        len(value) <= max_len, ContractErrorCode.LIMIT_EXCEEDED, field, f"length {len(value)} exceeds max {max_len}"
    )
    for ch in value:
        cp = ord(ch)
        if cp == 127 or (cp < 32 and not (allow_newlines and ch in "\n\t")):
            raise ContractError(ContractErrorCode.INVALID_FIELD, field, "contains disallowed control character")
    return value


def _req_slug(value: object, field: str) -> str:
    text = _req_str(value, field, max_len=LIMITS.max_slug_len)
    _require(bool(_SLUG_RE.fullmatch(text)), ContractErrorCode.INVALID_FIELD, field, "invalid slug")
    return text


def _req_sha256(value: object, field: str) -> str:
    _require(
        isinstance(value, str) and bool(_HEX64_RE.fullmatch(value)),
        ContractErrorCode.INVALID_FIELD,
        field,
        "expected 64 lowercase hex characters",
    )
    assert isinstance(value, str)
    return value


def _req_utc(value: object, field: str) -> str:
    _require(
        isinstance(value, str) and bool(_UTC_RE.fullmatch(value)),
        ContractErrorCode.INVALID_FIELD,
        field,
        "expected RFC3339 UTC timestamp",
    )
    assert isinstance(value, str)
    return value


def _req_int(value: object, field: str, *, low: int, high: int) -> int:
    _require(type(value) is int, ContractErrorCode.INVALID_FIELD, field, "expected exact int")
    assert type(value) is int
    _require(low <= value <= high, ContractErrorCode.LIMIT_EXCEEDED, field, f"must be in [{low}, {high}]")
    return value


def _req_enum(enum_cls: type[StrEnum], value: object, field: str) -> Any:
    _require(isinstance(value, str), ContractErrorCode.INVALID_FIELD, field, f"expected {enum_cls.__name__}")
    try:
        return enum_cls(value)
    except ValueError as exc:
        raise ContractError(
            ContractErrorCode.INVALID_FIELD, field, f"unknown {enum_cls.__name__} value {value!r}"
        ) from exc


def _plain(val: Any) -> Any:
    if isinstance(val, StrEnum):
        return val.value
    if is_dataclass(val) and not isinstance(val, type):
        return {f.name: _plain(getattr(val, f.name)) for f in fields(val)}
    if isinstance(val, Mapping):
        return {k: _plain(v) for k, v in val.items()}
    if isinstance(val, (tuple, list)):
        return [_plain(v) for v in val]
    return val


def to_plain_dict(obj: Any) -> dict[str, Any]:
    return dict(_plain(obj))


def _check_json_bounds(value: object, *, field: str, max_bytes: int) -> None:
    nodes, chars = 0, 0

    def walk(node: object, depth: int) -> None:
        nonlocal nodes, chars
        nodes += 1
        if depth > LIMITS.max_json_depth or nodes > LIMITS.max_json_nodes:
            raise ContractError(ContractErrorCode.LIMIT_EXCEEDED, field, "JSON depth or node limit exceeded")
        if node is None or type(node) is bool:
            return
        if type(node) is int:
            _require(node.bit_length() <= 1024, ContractErrorCode.LIMIT_EXCEEDED, field, "integer bit length exceeded")
            return
        if type(node) is float:
            _require(math.isfinite(node), ContractErrorCode.INVALID_JSON, field, "non-finite float disallowed")
            return
        if type(node) is str:
            chars += len(node)
            _require(chars <= max_bytes, ContractErrorCode.LIMIT_EXCEEDED, field, "string budget exceeded")
            return
        if type(node) is list:
            for item in node:
                walk(item, depth + 1)
            return
        if type(node) is dict:
            for k, v in node.items():
                _require(type(k) is str, ContractErrorCode.INVALID_JSON, field, "object keys must be str")
                walk(k, depth + 1)
                walk(v, depth + 1)
            return
        raise ContractError(ContractErrorCode.INVALID_JSON, field, f"unsupported JSON type {type(node).__name__}")

    walk(value, 0)


def canonical_json_bytes(
    payload: Mapping[str, Any], *, field: str = "payload", max_bytes: int = LIMITS.max_object_bytes
) -> bytes:
    """Encode a mapping as deterministic canonical UTF-8 JSON with strict bounds."""
    _require(isinstance(payload, Mapping), ContractErrorCode.INVALID_JSON, field, "expected JSON object")
    plain = dict(payload)
    _check_json_bounds(plain, field=field, max_bytes=max_bytes)
    try:
        encoded = json.dumps(plain, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
    except (TypeError, ValueError) as exc:
        raise ContractError(ContractErrorCode.INVALID_JSON, field, str(exc)) from exc
    _require(
        len(encoded) <= max_bytes,
        ContractErrorCode.LIMIT_EXCEEDED,
        field,
        f"encoded size {len(encoded)} exceeds {max_bytes}",
    )
    return encoded


def sha256_canonical(payload: Mapping[str, Any], *, field: str = "payload") -> str:
    return hashlib.sha256(canonical_json_bytes(payload, field=field)).hexdigest()


def loads_strict_json(
    raw: str | bytes, *, field: str = "json", max_bytes: int = LIMITS.max_object_bytes
) -> dict[str, Any]:
    """Parse JSON fail-closed: rejects duplicate keys, NaN/Inf, oversized input, non-object root."""
    if isinstance(raw, bytes):
        _require(len(raw) <= max_bytes, ContractErrorCode.LIMIT_EXCEEDED, field, "input exceeds byte limit")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ContractError(ContractErrorCode.INVALID_JSON, field, "invalid UTF-8") from exc
    elif isinstance(raw, str):
        _require(
            len(raw.encode("utf-8")) <= max_bytes, ContractErrorCode.LIMIT_EXCEEDED, field, "input exceeds byte limit"
        )
        text = raw
    else:
        raise ContractError(ContractErrorCode.INVALID_JSON, field, "expected str or bytes")

    def _no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ContractError(ContractErrorCode.DUPLICATE_JSON_KEY, field, f"duplicate key {k!r}")
            out[k] = v
        return out

    def _reject_const(tok: str) -> Any:
        raise ContractError(ContractErrorCode.INVALID_JSON, field, f"non-finite JSON constant {tok!r}")

    try:
        parsed = json.loads(text, object_pairs_hook=_no_dupes, parse_constant=_reject_const)
    except ContractError:
        raise
    except json.JSONDecodeError as exc:
        raise ContractError(ContractErrorCode.INVALID_JSON, field, exc.msg) from exc
    _require(isinstance(parsed, dict), ContractErrorCode.INVALID_JSON, field, "root must be a JSON object")
    _check_json_bounds(parsed, field=field, max_bytes=max_bytes)
    return parsed


def check_exact_keys(
    raw: object, required: frozenset[str], where: str, *, optional: frozenset[str] = frozenset()
) -> Mapping[str, Any]:
    """Fail closed on unknown or missing keys (deny_unknown_fields)."""
    _require(isinstance(raw, Mapping), ContractErrorCode.INVALID_FIELD, where, "expected JSON object")
    assert isinstance(raw, Mapping)
    keys = set(raw.keys())
    unknown = sorted(keys - (required | optional))
    if unknown:
        raise ContractError(ContractErrorCode.UNKNOWN_FIELDS, where, f"unknown fields: {', '.join(unknown)}")
    missing = sorted(required - keys)
    if missing:
        raise ContractError(ContractErrorCode.MISSING_FIELDS, where, f"missing fields: {', '.join(missing)}")
    return raw


# ---------------------------------------------------------------------------
# 1. Canonical 10-Object Vocabulary, Typed ULIDs, Provenance, Visibility
# ---------------------------------------------------------------------------


class ResearchObjectKind(StrEnum):
    QUESTION = "question"
    IDEA = "idea"
    SOURCE = "source"
    EXPERIMENT = "experiment"
    RESULT = "result"
    PROOF = "proof"
    JOB = "job"
    DECISION = "decision"
    RESEARCH_NOTE = "research_note"
    CONTRIBUTION = "contribution"


KIND_PREFIX: Mapping[ResearchObjectKind, str] = MappingProxyType(
    {
        ResearchObjectKind.QUESTION: "qst",
        ResearchObjectKind.IDEA: "ida",
        ResearchObjectKind.SOURCE: "src",
        ResearchObjectKind.EXPERIMENT: "exp",
        ResearchObjectKind.RESULT: "res",
        ResearchObjectKind.PROOF: "prf",
        ResearchObjectKind.JOB: "job",
        ResearchObjectKind.DECISION: "dec",
        ResearchObjectKind.RESEARCH_NOTE: "not",
        ResearchObjectKind.CONTRIBUTION: "cnt",
    }
)
_PREFIX_TO_KIND: Mapping[str, ResearchObjectKind] = MappingProxyType({v: k for k, v in KIND_PREFIX.items()})


def _encode_crockford(value: int, length: int) -> str:
    chars = ["0"] * length
    for idx in range(length - 1, -1, -1):
        chars[idx] = _CROCKFORD_B32[value & 0x1F]
        value >>= 5
    return "".join(chars)


def new_object_id(kind: ResearchObjectKind, *, now_ms: int | None = None) -> str:
    """Generate a typed Crockford Base32 ULID: `<prefix>_<26-char-ulid>`."""
    ts_ms = int(time.time() * 1000) if now_ms is None else now_ms
    _require(
        type(ts_ms) is int and 0 <= ts_ms < (1 << 48),
        ContractErrorCode.INVALID_ID,
        "now_ms",
        "timestamp out of 48-bit range",
    )
    return f"{KIND_PREFIX[kind]}_{_encode_crockford(ts_ms, 10)}{_encode_crockford(secrets.randbits(80), 16)}"


def validate_object_id(
    object_id: object, *, expected_kind: ResearchObjectKind | None = None, field: str = "object_id"
) -> ResearchObjectKind:
    """Validate `<prefix>_<ulid>` format and optional kind match; fail closed otherwise."""
    _require(isinstance(object_id, str), ContractErrorCode.INVALID_ID, field, "expected string")
    assert isinstance(object_id, str)
    prefix, sep, body = object_id.partition("_")
    _require(
        sep == "_" and prefix in _PREFIX_TO_KIND,
        ContractErrorCode.INVALID_ID,
        field,
        f"unknown prefix in {object_id!r}",
    )
    _require(
        bool(_ULID_BODY_RE.fullmatch(body)), ContractErrorCode.INVALID_ID, field, f"invalid ULID body in {object_id!r}"
    )
    actual_kind = _PREFIX_TO_KIND[prefix]
    if expected_kind is not None:
        _require(
            actual_kind is expected_kind,
            ContractErrorCode.INVALID_ID,
            field,
            f"expected {expected_kind.value}, got {actual_kind.value}",
        )
    return actual_kind


class AuthorKind(StrEnum):
    HUMAN = "human"
    AGENT = "agent"
    PLUGIN = "plugin"
    SYSTEM = "system"


class VisibilityScope(StrEnum):
    PRIVATE_LOCAL = "private_local"
    WORKSPACE = "workspace"
    TEAM_SHARED = "team_shared"
    PUBLIC_CHQ = "public_chq"


_VISIBILITY_RANK: Mapping[VisibilityScope, int] = MappingProxyType(
    {
        VisibilityScope.PRIVATE_LOCAL: 0,
        VisibilityScope.WORKSPACE: 1,
        VisibilityScope.TEAM_SHARED: 2,
        VisibilityScope.PUBLIC_CHQ: 3,
    }
)


class RedactionTier(StrEnum):
    NONE = "none"
    METADATA_ONLY = "metadata_only"
    SECRET_REDACTED = "secret_redacted"


@dataclass(frozen=True, slots=True)
class ObjectRef:
    """Cryptographically pinned reference to a specific Research Object revision."""

    object_id: str
    kind: ResearchObjectKind
    revision: int
    content_digest_sha256: str

    def __post_init__(self) -> None:
        validate_object_id(self.object_id, expected_kind=self.kind, field="object_ref.object_id")
        _req_int(self.revision, "object_ref.revision", low=1, high=1_000_000)
        _req_sha256(self.content_digest_sha256, "object_ref.content_digest_sha256")

    def to_dict(self) -> dict[str, Any]:
        return to_plain_dict(self)

    @classmethod
    def from_dict(cls, raw: object, where: str = "object_ref") -> ObjectRef:
        d = check_exact_keys(raw, frozenset({"object_id", "kind", "revision", "content_digest_sha256"}), where)
        return cls(
            object_id=d["object_id"] if isinstance(d["object_id"], str) else "",
            kind=_req_enum(ResearchObjectKind, d["kind"], f"{where}.kind"),
            revision=_req_int(d["revision"], f"{where}.revision", low=1, high=1_000_000),
            content_digest_sha256=_req_sha256(d["content_digest_sha256"], f"{where}.content_digest_sha256"),
        )


def _decode_refs(raw: object, where: str, *, expected_kind: ResearchObjectKind | None = None) -> tuple[ObjectRef, ...]:
    _require(
        isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)),
        ContractErrorCode.INVALID_FIELD,
        where,
        "expected list of ObjectRef",
    )
    assert isinstance(raw, Sequence)
    _require(len(raw) <= LIMITS.max_refs_per_object, ContractErrorCode.LIMIT_EXCEEDED, where, "too many refs")
    refs = tuple(
        item if isinstance(item, ObjectRef) else ObjectRef.from_dict(item, f"{where}[{i}]")
        for i, item in enumerate(raw)
    )
    if expected_kind is not None:
        for i, ref in enumerate(refs):
            _require(
                ref.kind is expected_kind,
                ContractErrorCode.INVALID_ID,
                f"{where}[{i}]",
                f"expected {expected_kind.value} ref",
            )
    return refs


def _decode_str_tuple(raw: object, where: str, *, max_items: int, max_len: int, slug: bool = False) -> tuple[str, ...]:
    _require(
        isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)),
        ContractErrorCode.INVALID_FIELD,
        where,
        "expected list of strings",
    )
    assert isinstance(raw, Sequence)
    _require(len(raw) <= max_items, ContractErrorCode.LIMIT_EXCEEDED, where, f"exceeds max {max_items}")
    return tuple(
        _req_slug(v, f"{where}[{i}]") if slug else _req_str(v, f"{where}[{i}]", max_len=max_len)
        for i, v in enumerate(raw)
    )


@dataclass(frozen=True, slots=True)
class Provenance:
    """Revision-bound provenance required on every Research Object and Plugin Event."""

    source_rev: str
    author_kind: AuthorKind
    author_id: str
    thread_id: str
    plugin_id: str
    created_at_utc: str

    def __post_init__(self) -> None:
        _require(
            isinstance(self.source_rev, str) and bool(_SOURCE_REV_RE.fullmatch(self.source_rev)),
            ContractErrorCode.INVALID_FIELD,
            "provenance.source_rev",
            "invalid source_rev",
        )
        _require(
            isinstance(self.author_kind, AuthorKind),
            ContractErrorCode.INVALID_FIELD,
            "provenance.author_kind",
            "expected AuthorKind",
        )
        _req_slug(self.author_id, "provenance.author_id")
        _req_slug(self.thread_id, "provenance.thread_id")
        _req_slug(self.plugin_id, "provenance.plugin_id")
        _req_utc(self.created_at_utc, "provenance.created_at_utc")

    def to_dict(self) -> dict[str, Any]:
        return to_plain_dict(self)

    @classmethod
    def from_dict(cls, raw: object, where: str = "provenance") -> Provenance:
        d = check_exact_keys(
            raw,
            frozenset({"source_rev", "author_kind", "author_id", "thread_id", "plugin_id", "created_at_utc"}),
            where,
        )
        return cls(
            source_rev=_req_str(d["source_rev"], f"{where}.source_rev", max_len=128),
            author_kind=_req_enum(AuthorKind, d["author_kind"], f"{where}.author_kind"),
            author_id=_req_slug(d["author_id"], f"{where}.author_id"),
            thread_id=_req_slug(d["thread_id"], f"{where}.thread_id"),
            plugin_id=_req_slug(d["plugin_id"], f"{where}.plugin_id"),
            created_at_utc=_req_utc(d["created_at_utc"], f"{where}.created_at_utc"),
        )


@dataclass(frozen=True, slots=True)
class VisibilityPolicy:
    """Explicit visibility and grant scope evaluated before any projection or fan-out."""

    visibility: VisibilityScope
    owner_profile_id: str
    workspace_id: str
    required_capabilities: tuple[str, ...] = ("event_subscribe",)
    allowed_profiles: tuple[str, ...] = ()
    redaction_tier: RedactionTier = RedactionTier.SECRET_REDACTED

    def __post_init__(self) -> None:
        _require(
            isinstance(self.visibility, VisibilityScope),
            ContractErrorCode.INVALID_FIELD,
            "visibility.visibility",
            "expected VisibilityScope",
        )
        _req_slug(self.owner_profile_id, "visibility.owner_profile_id")
        _req_slug(self.workspace_id, "visibility.workspace_id")
        _require(
            isinstance(self.redaction_tier, RedactionTier),
            ContractErrorCode.INVALID_FIELD,
            "visibility.redaction_tier",
            "expected RedactionTier",
        )
        caps = tuple(sorted(set(self.required_capabilities)))
        _require(
            bool(caps),
            ContractErrorCode.INVALID_FIELD,
            "visibility.required_capabilities",
            "at least one capability required",
        )
        for cap in caps:
            _require(
                cap in ALLOWED_CAPABILITIES,
                ContractErrorCode.INVALID_FIELD,
                "visibility.required_capabilities",
                f"unknown capability {cap!r}",
            )
        object.__setattr__(self, "required_capabilities", caps)
        object.__setattr__(
            self,
            "allowed_profiles",
            tuple(sorted({_req_slug(p, "visibility.allowed_profiles") for p in self.allowed_profiles})),
        )

    def to_dict(self) -> dict[str, Any]:
        return to_plain_dict(self)

    @classmethod
    def from_dict(cls, raw: object, where: str = "visibility") -> VisibilityPolicy:
        d = check_exact_keys(
            raw,
            frozenset(
                {
                    "visibility",
                    "owner_profile_id",
                    "workspace_id",
                    "required_capabilities",
                    "allowed_profiles",
                    "redaction_tier",
                }
            ),
            where,
        )
        return cls(
            visibility=_req_enum(VisibilityScope, d["visibility"], f"{where}.visibility"),
            owner_profile_id=_req_slug(d["owner_profile_id"], f"{where}.owner_profile_id"),
            workspace_id=_req_slug(d["workspace_id"], f"{where}.workspace_id"),
            required_capabilities=_decode_str_tuple(
                d["required_capabilities"], f"{where}.required_capabilities", max_items=16, max_len=64, slug=True
            ),
            allowed_profiles=_decode_str_tuple(
                d["allowed_profiles"], f"{where}.allowed_profiles", max_items=64, max_len=128, slug=True
            ),
            redaction_tier=_req_enum(RedactionTier, d["redaction_tier"], f"{where}.redaction_tier"),
        )


# ---------------------------------------------------------------------------
# 2. Lifecycle State Machines & Typed Payloads for All 10 Research Objects
# ---------------------------------------------------------------------------
