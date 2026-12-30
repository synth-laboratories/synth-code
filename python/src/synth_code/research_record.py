"""Durable cross-session research record store (`SYN-6638`, `synth.research-record.v1`)."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields, is_dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .memory_paths import PROJECTS_DIR, RepoKey, memory_home
from .redact import SecretKind, redact

__all__ = [
    "CITED_REQUIRED_KINDS", "DEFAULT_BRIEF_BYTES", "DEFAULT_QUERY_BYTES", "DEFAULT_QUERY_RESULTS", "MAX_BRIEF_BYTES", "MAX_ENTRIES", "MAX_ENTRY_BYTES", "MAX_LOG_BYTES", "MAX_QUERY_BYTES", "MAX_QUERY_RESULTS",
    "MAX_WALKTHROUGH_BYTES", "RESEARCH_INDEX_SCHEMA", "RESEARCH_RECORD_SCHEMA", "SUBSTANTIVE_KINDS", "WALKTHROUGHS_DIR",
    "AppendReceipt", "ArtifactIntegrityCheck", "ArtifactIntegrityStatus", "BuildMatchCheck", "BuildMatchStatus", "BuildProvenance",
    "CitationCheckItem", "CitationStatus", "CitationVerificationReport", "CitedArtifactCheck", "EntryDigestCheck", "EntryDigestStatus",
    "EntryKind", "EvidenceStatus", "QueryMatch", "QueryResult", "RecordCitation", "RecordErrorCode", "RecordLifecycleStatus", "RecordSummary",
    "ResearchEntry", "ResearchRecordError", "ResearchRecordStore", "atomic_write_dir_fd", "canonical_json_bytes",
    "check_keys", "default_record_dir", "format_advisor_brief", "format_utc_timestamp", "loads_strict_json", "open_private_dir_nofollow",
    "opt_sha256", "opt_str", "redact_text", "req_artifact_ref", "req_sha256", "req_slug", "req_str", "req_walkthrough_doc_ref", "to_plain_dict", "walkthrough_doc_ref",
]
_b = MappingProxyType({
    "max_log_bytes": 16_777_216, "max_index_bytes": 8_388_608, "max_artifact_bytes": 67_108_864, "max_walkthrough_bytes": 131_072, "hash_chunk_bytes": 65_536,
    "max_entries": 4_096, "max_entry_bytes": 65_536, "max_citations": 64, "max_tags": 32, "max_entities": 32, "max_query_results": 32,
    "default_query_results": 8, "default_query_bytes": 8_192, "max_query_bytes": 65_536, "default_brief_bytes": 4_096, "max_brief_bytes": 32_768, "max_verify_ids": 128, "slug_max": 128, "title_max": 256,
    "claim_max": 8_192, "reason_max": 1_024, "ref_max": 512, "rev_max": 128, "idem_max": 160, "id_digest_chars": 16, "short_digest_chars": 12, "tmp_token_bytes": 6,
    "file_mode": 0o600, "dir_mode": 0o700, "world_w": 0o002, "ascii_min": 32, "ascii_del": 127, "weight_run": 10, "weight_entity": 8, "weight_tag": 6, "weight_term": 3, "weight_active": 4, "weight_walkthrough": 2, "min_term_len": 2,
    "rank_superseded": 1, "rank_withdrawn": 2,
})
RESEARCH_RECORD_SCHEMA, RESEARCH_INDEX_SCHEMA = "synth.research-record.v1", "synth.research-record-index.v1"
_RECORD_DIR_NAME, _LOCK_FILE, _LOG_FILE, _INDEX_FILE, WALKTHROUGHS_DIR = "research-record", "record.lock", "records.jsonl", "index.json", "walkthroughs"
MAX_LOG_BYTES, MAX_ENTRIES, MAX_ENTRY_BYTES = _b["max_log_bytes"], _b["max_entries"], _b["max_entry_bytes"]
MAX_WALKTHROUGH_BYTES = _b["max_walkthrough_bytes"]
MAX_QUERY_RESULTS, DEFAULT_QUERY_RESULTS = _b["max_query_results"], _b["default_query_results"]
DEFAULT_QUERY_BYTES, MAX_QUERY_BYTES = _b["default_query_bytes"], _b["max_query_bytes"]
DEFAULT_BRIEF_BYTES, MAX_BRIEF_BYTES = _b["default_brief_bytes"], _b["max_brief_bytes"]
_HEX64_RE, _COMMIT_RE = re.compile(r"^[0-9a-f]{64}$"), re.compile(r"^[0-9a-fA-F]{7,64}$")
_WT_DOC_REF_RE = re.compile(r"^walkthroughs/([0-9a-f]{64})\.json$")
_SLUG_RE, _IDEM_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$"), re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,159}$")
_UTC_RE, _SCHEME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"), re.compile(r"^(hc|glyph)://(.+)$")
_TOKEN_RE, _TAG_UNSAFE_RE = re.compile(r"[a-z0-9][a-z0-9_.-]+"), re.compile(r"[^a-z0-9._:-]+")
_BUILD_KEYS = frozenset({"commit_sha", "wheel_sha256"})
_CITATION_KEYS = frozenset({"run_id", "trial_id", "revision", "artifact_ref", "artifact_sha256", "excerpt_hash"})
_CITATION_OPT = _CITATION_KEYS - frozenset({"run_id", "artifact_ref"})
_ENTRY_KEYS = frozenset({
    "schema", "seq", "entry_id", "entry_digest_sha256", "created_at_utc", "project_id", "session_id",
    "kind", "author_role", "title", "claim", "tags", "entities", "build", "citations", "evidence_status",
    "supersedes_entry_id", "target_entry_id", "target_digest", "withdrawal_reason", "idempotency_key",
    "redacted_kinds", "walkthrough_digest_sha256", "walkthrough_document_ref",
})
_ENTRY_OPT = frozenset({"walkthrough_document_ref"})
_INDEX_KEYS = frozenset({"schema", "log_sha256", "entry_count", "by_id", "by_digest", "by_idempotency_key", "withdrawn_by", "superseded_by"})
_IDEM_EXCLUDED = frozenset({"seq", "entry_id", "entry_digest_sha256", "created_at_utc", "session_id"})

class EntryKind(StrEnum):
    HYPOTHESIS = "hypothesis"; FINDING = "finding"; DECISION = "decision"; DEAD_END = "dead_end"
    STANDARD_NOTE = "standard_note"; WALKTHROUGH = "walkthrough"; WITHDRAWAL = "withdrawal"
class EvidenceStatus(StrEnum):
    UNTESTED = "untested"; ONE_RUN = "one_run"; PAIRED = "paired"; REPLICATED = "replicated"
class RecordLifecycleStatus(StrEnum):
    ACTIVE = "active"; SUPERSEDED = "superseded"; WITHDRAWN = "withdrawn"
class CitationStatus(StrEnum):
    ACTIVE = "active"; SUPERSEDED = "superseded"; WITHDRAWN = "withdrawn"; MISSING = "missing"; DIGEST_MISMATCH = "digest_mismatch"
class EntryDigestStatus(StrEnum):
    VERIFIED = "verified"; MISMATCH = "mismatch"; MISSING = "missing"
class BuildMatchStatus(StrEnum):
    MATCHED = "matched"; MISMATCHED = "mismatched"; UNCHECKED = "unchecked"
class ArtifactIntegrityStatus(StrEnum):
    VERIFIED = "verified"; DRIFTED = "drifted"; MISSING = "missing"; UNCHECKED = "unchecked"
class RecordErrorCode(StrEnum):
    SCHEMA_INVALID = "record_schema_invalid"; INVALID_JSON = "record_invalid_json"
    DUPLICATE_JSON_KEY = "record_duplicate_json_key"; UNKNOWN_FIELDS = "record_unknown_fields"
    MISSING_FIELDS = "record_missing_fields"; UNCITED_ENTRY = "record_uncited_entry"
    INVALID_CITATION = "record_invalid_citation"; ENTRY_NOT_FOUND = "record_entry_not_found"
    ALREADY_WITHDRAWN = "record_already_withdrawn"; INVALID_WITHDRAWAL = "record_invalid_withdrawal"
    IDEMPOTENCY_CONFLICT = "record_idempotency_conflict"; BUDGET_EXCEEDED = "record_budget_exceeded"
    LIMIT_EXCEEDED = "record_limit_exceeded"; SYMLINK_REJECTED = "record_symlink_rejected"
    PATH_TRAVERSAL = "record_path_traversal"; WORLD_WRITABLE = "record_world_writable"
    FOREIGN_OWNER_UID = "record_foreign_owner_uid"; NOT_REGULAR_FILE = "record_not_regular_file"
    NOT_DIRECTORY = "record_not_directory"; CORRUPT_LOG = "record_corrupt_log"
    CORRUPT_INDEX = "record_corrupt_index"; IO_ERROR = "record_io_error"; LOCK_ERROR = "record_lock_error"

SUBSTANTIVE_KINDS: frozenset[EntryKind] = frozenset(k for k in EntryKind if k is not EntryKind.WITHDRAWAL)
CITED_REQUIRED_KINDS: frozenset[EntryKind] = SUBSTANTIVE_KINDS

class ResearchRecordError(ValueError):
    """Typed fail-closed error for research record validation and persistence."""
    def __init__(self, code: RecordErrorCode, detail: str = "") -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code.value}:{detail}" if detail else code.value)

def _req(cond: bool, code: RecordErrorCode, detail: str) -> None:
    if not cond:
        raise ResearchRecordError(code, detail)
def _plain(val: Any) -> Any:
    if isinstance(val, StrEnum):
        return val.value
    if is_dataclass(val) and not isinstance(val, type):
        return {f.name: _plain(getattr(val, f.name)) for f in fields(val)}
    if isinstance(val, Mapping):
        return {k: _plain(v) for k, v in val.items()}
    return [_plain(v) for v in val] if isinstance(val, (tuple, list)) else val
def to_plain_dict(obj: Any) -> dict[str, Any]: return dict(_plain(obj))
def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialize a mapping to deterministic canonical UTF-8 JSON (rejecting NaN/Inf)."""
    try:
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (TypeError, ValueError) as exc:
        raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, str(exc)) from exc
def loads_strict_json(text: str, *, error_code: RecordErrorCode = RecordErrorCode.INVALID_JSON) -> Any:
    """Parse JSON rejecting duplicate keys, NaN, and Infinity."""
    def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            _req(k not in out, RecordErrorCode.DUPLICATE_JSON_KEY, k)
            out[k] = v
        return out
    try:
        return json.loads(text, object_pairs_hook=_pairs, parse_constant=lambda t: _req(False, error_code, f"non_finite:{t}"))
    except json.JSONDecodeError as exc:
        raise ResearchRecordError(error_code, exc.msg) from exc
def check_keys(obj: Any, expected: frozenset[str], name: str, *, optional: frozenset[str] = frozenset()) -> Mapping[str, Any]:
    _req(isinstance(obj, Mapping), RecordErrorCode.SCHEMA_INVALID, f"expected_object:{name}")
    keys = set(obj.keys())
    _req(not (unk := keys - expected), RecordErrorCode.UNKNOWN_FIELDS, f"{name}:{','.join(sorted(unk))}")
    _req(not (miss := (expected - optional) - keys), RecordErrorCode.MISSING_FIELDS, f"{name}:{','.join(sorted(miss))}")
    return obj
def req_str(value: Any, name: str, *, max_len: int, allow_empty: bool = False, allow_newlines: bool = False) -> str:
    _req(isinstance(value, str) and (allow_empty or bool(value.strip())), RecordErrorCode.SCHEMA_INVALID, f"invalid_str:{name}")
    bad = any((ord(c) < _b["ascii_min"] or ord(c) == _b["ascii_del"]) and not (allow_newlines and c in "\n\t") for c in value)
    _req(len(value) <= max_len and not bad, RecordErrorCode.SCHEMA_INVALID, f"unsafe_or_long_str:{name}")
    return value
def opt_str(value: Any, name: str, *, max_len: int, allow_newlines: bool = False) -> str | None: return None if value is None else req_str(value, name, max_len=max_len, allow_newlines=allow_newlines)
def req_slug(value: Any, name: str) -> str:
    text = req_str(value, name, max_len=_b["slug_max"])
    _req(bool(_SLUG_RE.fullmatch(text)), RecordErrorCode.SCHEMA_INVALID, f"invalid_slug:{name}")
    return text
def req_sha256(value: Any, name: str) -> str:
    _req(isinstance(value, str) and bool(_HEX64_RE.fullmatch(value)), RecordErrorCode.SCHEMA_INVALID, f"invalid_sha256:{name}")
    return value
def opt_sha256(value: Any, name: str) -> str | None: return None if value is None else req_sha256(value, name)
def walkthrough_doc_ref(digest_sha256: str) -> str:
    """Return the canonical store-relative reference for a compiled walk-through blob."""
    return f"{WALKTHROUGHS_DIR}/{req_sha256(digest_sha256, 'walkthrough_digest_sha256')}.json"
def req_walkthrough_doc_ref(value: Any, name: str = "walkthrough_document_ref") -> str:
    text = req_str(value, name, max_len=_b["ref_max"])
    _req(bool(_WT_DOC_REF_RE.fullmatch(text)), RecordErrorCode.PATH_TRAVERSAL if (".." in text or text.startswith(("/", "~")) or "\\" in text) else RecordErrorCode.SCHEMA_INVALID, f"invalid_walkthrough_ref:{name}")
    return text
def req_artifact_ref(value: Any, name: str) -> str:
    text = req_str(value, name, max_len=_b["ref_max"]).strip()
    _req("\\" not in text and not text.startswith(("~", "/")), RecordErrorCode.PATH_TRAVERSAL, name)
    match = _SCHEME_RE.fullmatch(text)
    body = text if match is None else match.group(2)
    _req("://" not in body and bool(body), RecordErrorCode.INVALID_CITATION, f"invalid_ref:{name}")
    _req(not any(seg in ("", ".", "..") for seg in body.split("/")), RecordErrorCode.PATH_TRAVERSAL, name)
    return text
def redact_text(text: str, bucket: list[SecretKind]) -> str:
    cleaned, kinds = redact(text)
    bucket.extend(kinds)
    return cleaned
def _normalize_labels(values: Sequence[str], name: str, *, max_count: int, bucket: list[SecretKind]) -> list[str]:
    _req(isinstance(values, Sequence) and not isinstance(values, (str, bytes)), RecordErrorCode.SCHEMA_INVALID, f"expected_list:{name}")
    _req(len(values) <= max_count, RecordErrorCode.LIMIT_EXCEEDED, f"too_many:{name}")
    out = set()
    for item in values:
        cleaned = _TAG_UNSAFE_RE.sub("-", redact_text(req_str(item, name, max_len=_b["slug_max"]), bucket).strip().lower()).strip("-")
        _req(bool(cleaned and _SLUG_RE.fullmatch(cleaned)), RecordErrorCode.SCHEMA_INVALID, f"invalid_label:{name}")
        out.add(cleaned)
    return sorted(out)
def format_utc_timestamp(now: datetime | None = None) -> str:
    dt = datetime.now(UTC) if now is None else now
    _req(dt.tzinfo is not None, RecordErrorCode.SCHEMA_INVALID, "timestamp_missing_timezone")
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
def _req_pos_int(value: Any, name: str, *, upper: int, code: RecordErrorCode) -> int:
    _req(type(value) is int and 1 <= value <= upper, code, f"{name}:{value!r}")
    return value
def _check_stat_private(st: os.stat_result, label: str, *, expect_dir: bool) -> None:
    _req(not stat.S_ISLNK(st.st_mode), RecordErrorCode.SYMLINK_REJECTED, label)
    _req(not expect_dir or stat.S_ISDIR(st.st_mode), RecordErrorCode.NOT_DIRECTORY, label)
    _req(expect_dir or stat.S_ISREG(st.st_mode), RecordErrorCode.NOT_REGULAR_FILE, label)
    _req(not (st.st_mode & _b["world_w"]), RecordErrorCode.WORLD_WRITABLE, label)
    _req(st.st_uid == os.getuid(), RecordErrorCode.FOREIGN_OWNER_UID, label)

def _open_private_fd(target: str | Path, label: str, flags: int, *, expect_dir: bool, dir_fd: int | None = None, allow_missing: bool = False, io_code: RecordErrorCode = RecordErrorCode.IO_ERROR) -> int | None:
    kw: dict[str, Any] = {"dir_fd": dir_fd} if dir_fd is not None else {}
    if not (flags & os.O_CREAT):
        try:
            _req(not stat.S_ISLNK(os.lstat(target, **kw).st_mode), RecordErrorCode.SYMLINK_REJECTED, label)
        except FileNotFoundError:
            if allow_missing:
                return None
            raise ResearchRecordError(RecordErrorCode.ENTRY_NOT_FOUND, f"missing:{label}") from None
        except OSError as exc:
            raise ResearchRecordError(io_code, f"lstat:{label}:{exc.errno}") from exc
    try:
        fd = os.open(target, flags | os.O_NOFOLLOW | os.O_CLOEXEC, mode=_b["file_mode"], **kw)
    except OSError as exc:
        raise ResearchRecordError(RecordErrorCode.SYMLINK_REJECTED if exc.errno == errno.ELOOP else io_code, f"open:{label}:{exc.errno}") from exc
    try:
        _check_stat_private(os.fstat(fd), label, expect_dir=expect_dir)
    except Exception:
        os.close(fd); raise
    return fd

@contextmanager
def open_private_dir_nofollow(root_dir: Path, *, create: bool) -> Iterator[int]:
    """Open ``root_dir`` with ``O_NOFOLLOW``, rejecting symlinks and unsafe ownership/mode."""
    path = Path(root_dir)
    if create and not path.exists() and not path.is_symlink():
        try:
            path.mkdir(parents=True, mode=_b["dir_mode"], exist_ok=True)
        except OSError as exc:
            raise ResearchRecordError(RecordErrorCode.IO_ERROR, f"mkdir:{path.name}:{exc.errno}") from exc
    fd = _open_private_fd(path, f"dir:{path.name}", os.O_RDONLY | os.O_DIRECTORY, expect_dir=True)
    assert fd is not None
    try:
        yield fd
    finally:
        os.close(fd)

def _read_file_nofollow(dir_fd: int, filename: str, *, max_bytes: int) -> bytes | None:
    fd = _open_private_fd(filename, filename, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0), expect_dir=False, dir_fd=dir_fd, allow_missing=True)
    if fd is None:
        return None
    with os.fdopen(fd, "rb", closefd=True) as stream:
        data = stream.read(max_bytes + 1)
    _req(len(data) <= max_bytes, RecordErrorCode.LIMIT_EXCEEDED, f"{filename}>{max_bytes}")
    return data

def atomic_write_dir_fd(dir_fd: int, filename: str, data: bytes) -> None:
    """Atomically write ``filename`` inside ``dir_fd`` with mode ``0o600`` and ``fsync``."""
    try:
        _check_stat_private(os.lstat(filename, dir_fd=dir_fd), filename, expect_dir=False)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise ResearchRecordError(RecordErrorCode.IO_ERROR, f"lstat:{filename}:{exc.errno}") from exc
    tmp = f".{filename}.{secrets.token_hex(_b['tmp_token_bytes'])}.tmp"
    fd = _open_private_fd(tmp, tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, expect_dir=False, dir_fd=dir_fd)
    assert fd is not None
    replaced = False
    try:
        with os.fdopen(fd, "wb", closefd=True) as stream:
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
        os.replace(tmp, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd); replaced = True; os.fsync(dir_fd)
    except OSError as exc:
        raise ResearchRecordError(RecordErrorCode.IO_ERROR, f"replace:{filename}:{exc.errno}") from exc
    finally:
        if not replaced:
            os.unlink(tmp, dir_fd=dir_fd)

def _append_line_nofollow(dir_fd: int, filename: str, line: bytes) -> None:
    fd = _open_private_fd(filename, filename, os.O_WRONLY | os.O_CREAT | os.O_APPEND, expect_dir=False, dir_fd=dir_fd)
    assert fd is not None
    try:
        prior, view, written = os.fstat(fd).st_size, memoryview(line), 0
        try:
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd); os.fsync(dir_fd)
        except OSError as exc:
            os.ftruncate(fd, prior)
            raise ResearchRecordError(RecordErrorCode.IO_ERROR, f"append:{filename}:{exc.errno}") from exc
    finally:
        os.close(fd)

@contextmanager
def _locked_dir(root_dir: Path, *, exclusive: bool, create: bool, create_lock: bool = False) -> Iterator[int]:
    with open_private_dir_nofollow(root_dir, create=create) as dir_fd:
        make_lock = create or create_lock
        # A reader changes no file, so it also works where the record may only be read.
        flags = os.O_RDWR | os.O_CREAT if make_lock else os.O_RDWR if exclusive else os.O_RDONLY | os.O_NONBLOCK
        lock_fd = _open_private_fd(_LOCK_FILE, _LOCK_FILE, flags, expect_dir=False, dir_fd=dir_fd, allow_missing=not make_lock, io_code=RecordErrorCode.LOCK_ERROR)
        if lock_fd is None:
            yield dir_fd; return
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            try:
                yield dir_fd
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError as exc:
            raise ResearchRecordError(RecordErrorCode.LOCK_ERROR, f"flock:{exc.errno}") from exc
        finally:
            os.close(lock_fd)

def default_record_dir(repo: Path) -> Path: return memory_home(repo).root / PROJECTS_DIR / RepoKey.for_repo(repo).value / _RECORD_DIR_NAME
class _DictMixin:
    def to_dict(self) -> dict[str, Any]: return to_plain_dict(self)
@dataclass(frozen=True, slots=True)
class BuildProvenance(_DictMixin):
    commit_sha: str | None = None; wheel_sha256: str | None = None
    def __post_init__(self) -> None:
        if self.commit_sha is not None:
            _req(isinstance(self.commit_sha, str) and bool(_COMMIT_RE.fullmatch(self.commit_sha)), RecordErrorCode.SCHEMA_INVALID, "invalid_commit_sha")
            object.__setattr__(self, "commit_sha", self.commit_sha.lower())
        opt_sha256(self.wheel_sha256, "build.wheel_sha256")
    @classmethod
    def from_payload(cls, raw: Any) -> BuildProvenance:
        m = check_keys(raw, _BUILD_KEYS, "build", optional=_BUILD_KEYS)
        return cls(m.get("commit_sha"), m.get("wheel_sha256"))
@dataclass(frozen=True, slots=True)
class RecordCitation(_DictMixin):
    run_id: str; artifact_ref: str; trial_id: str | None = None
    revision: str | None = None; artifact_sha256: str | None = None; excerpt_hash: str | None = None
    def __post_init__(self) -> None:
        req_slug(self.run_id, "citation.run_id")
        object.__setattr__(self, "artifact_ref", req_artifact_ref(self.artifact_ref, "citation.artifact_ref"))
        if self.trial_id is not None:
            req_slug(self.trial_id, "citation.trial_id")
        opt_str(self.revision, "citation.revision", max_len=_b["rev_max"])
        opt_sha256(self.artifact_sha256, "citation.artifact_sha256"); opt_sha256(self.excerpt_hash, "citation.excerpt_hash")
    def redacted(self, bucket: list[SecretKind]) -> RecordCitation:
        return RecordCitation(self.run_id, redact_text(self.artifact_ref, bucket), self.trial_id, None if self.revision is None else redact_text(self.revision, bucket), self.artifact_sha256, self.excerpt_hash)
    @classmethod
    def from_payload(cls, raw: Any) -> RecordCitation:
        m = check_keys(raw, _CITATION_KEYS, "citation", optional=_CITATION_OPT)
        return cls(m["run_id"], m["artifact_ref"], m.get("trial_id"), m.get("revision"), m.get("artifact_sha256"), m.get("excerpt_hash"))
@dataclass(frozen=True, slots=True)
class ResearchEntry(_DictMixin):
    schema: str; seq: int; entry_id: str; entry_digest_sha256: str; created_at_utc: str
    project_id: str; session_id: str; kind: EntryKind; author_role: str; title: str; claim: str
    tags: tuple[str, ...]; entities: tuple[str, ...]; build: BuildProvenance; citations: tuple[RecordCitation, ...]
    evidence_status: EvidenceStatus | None = None; supersedes_entry_id: str | None = None
    target_entry_id: str | None = None; target_digest: str | None = None; withdrawal_reason: str | None = None
    idempotency_key: str | None = None; redacted_kinds: tuple[SecretKind, ...] = (); walkthrough_digest_sha256: str | None = None
    walkthrough_document_ref: str | None = None
    def to_dict(self) -> dict[str, Any]:
        out = to_plain_dict(self)
        if out["walkthrough_document_ref"] is None:
            out.pop("walkthrough_document_ref")
        return out
    @classmethod
    def from_stored(cls, raw: Any, *, expected_seq: int) -> ResearchEntry:
        try:
            m = check_keys(raw, _ENTRY_KEYS, "entry", optional=_ENTRY_OPT)
            created = req_str(m["created_at_utc"], "created_at_utc", max_len=_b["slug_max"])
            _req(m["schema"] == RESEARCH_RECORD_SCHEMA and type(m["seq"]) is int and m["seq"] == expected_seq and bool(_UTC_RE.fullmatch(created)) and isinstance(m["citations"], list), RecordErrorCode.CORRUPT_LOG, f"header_invalid:{expected_seq}")
            kind, citations = EntryKind(m["kind"]), tuple(RecordCitation.from_payload(c) for c in m["citations"])
            wt_digest = opt_sha256(m["walkthrough_digest_sha256"], "walkthrough_digest_sha256")
            wt_ref: str | None = None
            if "walkthrough_document_ref" in m:
                wt_ref = req_walkthrough_doc_ref(m["walkthrough_document_ref"])
                _req(kind is EntryKind.WALKTHROUGH and wt_digest is not None and wt_ref == walkthrough_doc_ref(wt_digest), RecordErrorCode.CORRUPT_LOG, f"walkthrough_ref_invariant:{expected_seq}")
            _req((kind not in CITED_REQUIRED_KINDS or bool(citations)) and (kind is not EntryKind.WITHDRAWAL or None not in (m["target_entry_id"], m["target_digest"], m["withdrawal_reason"])), RecordErrorCode.CORRUPT_LOG, f"kind_invariant:{expected_seq}")
            entry = cls(
                RESEARCH_RECORD_SCHEMA, expected_seq, req_slug(m["entry_id"], "entry_id"), req_sha256(m["entry_digest_sha256"], "entry_digest_sha256"),
                created, req_slug(m["project_id"], "project_id"), req_slug(m["session_id"], "session_id"), kind, req_slug(m["author_role"], "author_role"),
                req_str(m["title"], "title", max_len=_b["title_max"]), req_str(m["claim"], "claim", max_len=_b["claim_max"], allow_newlines=True),
                tuple(req_slug(t, "tag") for t in m["tags"]), tuple(req_slug(e, "entity") for e in m["entities"]),
                BuildProvenance.from_payload(m["build"]), citations, None if m["evidence_status"] is None else EvidenceStatus(m["evidence_status"]),
                None if m["supersedes_entry_id"] is None else req_slug(m["supersedes_entry_id"], "supersedes_entry_id"),
                None if m["target_entry_id"] is None else req_slug(m["target_entry_id"], "target_entry_id"),
                opt_sha256(m["target_digest"], "target_digest"), opt_str(m["withdrawal_reason"], "withdrawal_reason", max_len=_b["reason_max"]),
                opt_str(m["idempotency_key"], "idempotency_key", max_len=_b["idem_max"]), tuple(SecretKind(k) for k in m["redacted_kinds"]),
                wt_digest, wt_ref,
            )
        except (ValueError, TypeError, KeyError) as exc:
            raise ResearchRecordError(RecordErrorCode.CORRUPT_LOG, str(exc)) from exc
        unsigned = {k: v for k, v in entry.to_dict().items() if k not in ("entry_id", "entry_digest_sha256")}
        _req(hmac.compare_digest(hashlib.sha256(canonical_json_bytes(unsigned)).hexdigest(), entry.entry_digest_sha256), RecordErrorCode.CORRUPT_LOG, f"digest_mismatch:{entry.entry_id}")
        return entry
@dataclass(frozen=True, slots=True)
class AppendReceipt(_DictMixin):
    entry: ResearchEntry; replayed: bool; redacted_kinds: tuple[SecretKind, ...]
@dataclass(frozen=True, slots=True)
class QueryMatch(_DictMixin):
    entry: ResearchEntry; score: int; status: RecordLifecycleStatus; superseded: bool; withdrawn: bool; withdrawn_by: str | None; withdrawal_reason: str | None
    superseded_by: tuple[str, ...]; matched_tags: tuple[str, ...]; matched_entities: tuple[str, ...]; matched_runs: tuple[str, ...]; matched_terms: tuple[str, ...]
@dataclass(frozen=True, slots=True)
class QueryResult(_DictMixin):
    matches: tuple[QueryMatch, ...]; total_entries: int; active_count: int; superseded_count: int; withdrawn_count: int
    omitted_by_limit: int; omitted_by_budget: int; bytes_used: int; truncated: bool; record_revision: int; log_sha256: str
@dataclass(frozen=True, slots=True)
class EntryDigestCheck(_DictMixin):
    status: EntryDigestStatus; pinned: bool; stored_digest: str | None; expected_digest: str | None
@dataclass(frozen=True, slots=True)
class BuildMatchCheck(_DictMixin):
    status: BuildMatchStatus; matches: bool | None; commit_matches: bool | None; wheel_matches: bool | None
    entry_build: BuildProvenance | None; current_build: BuildProvenance
@dataclass(frozen=True, slots=True)
class CitedArtifactCheck(_DictMixin):
    artifact_ref: str; status: ArtifactIntegrityStatus; expected_sha256: str | None; actual_sha256: str | None; detail: str
@dataclass(frozen=True, slots=True)
class ArtifactIntegrityCheck(_DictMixin):
    status: ArtifactIntegrityStatus; checked_count: int; verified_count: int; drifted_count: int; missing_count: int; unchecked_count: int
    artifacts: tuple[CitedArtifactCheck, ...]
@dataclass(frozen=True, slots=True)
class CitationCheckItem(_DictMixin):
    entry_id: str; status: CitationStatus; lifecycle_status: RecordLifecycleStatus | None
    stored_digest: str | None; expected_digest: str | None; build_matches: bool | None
    entry_build: BuildProvenance | None; withdrawn_by: str | None; withdrawal_reason: str | None; superseded_by: tuple[str, ...]
    entry_digest: EntryDigestCheck; build_match: BuildMatchCheck; artifact_integrity: ArtifactIntegrityCheck; detail: str
@dataclass(frozen=True, slots=True)
class CitationVerificationReport(_DictMixin):
    ok: bool; current_build: BuildProvenance; items: tuple[CitationCheckItem, ...]
    missing_count: int; mismatch_count: int; withdrawn_count: int; superseded_count: int; build_drift_count: int
    artifact_drift_count: int; artifact_missing_count: int; record_revision: int; log_sha256: str
@dataclass(frozen=True, slots=True)
class RecordSummary(_DictMixin):
    total_entries: int; active_count: int; withdrawn_count: int; superseded_count: int; counts_by_kind: Mapping[str, int]
    sessions: tuple[str, ...]; latest_entry_id: str | None; latest_created_at_utc: str | None; record_revision: int; log_sha256: str
@dataclass(frozen=True, slots=True)
class _LoadedState:
    entries: tuple[ResearchEntry, ...]; by_id: dict[str, ResearchEntry]; by_digest: dict[str, ResearchEntry]
    by_idem: dict[str, tuple[str, str]]; withdrawn_by: dict[str, ResearchEntry]; superseded_by: dict[str, list[str]]; log_bytes: int; log_sha256: str
    log_hasher: Any


_FileSig = tuple[int, int, int, int, int] | None


@dataclass(frozen=True, slots=True)
class _StateCache:
    log_sig: _FileSig
    index_sig: _FileSig
    state: _LoadedState


def _stat_sig_private(dir_fd: int, filename: str) -> _FileSig:
    try:
        st = os.lstat(filename, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ResearchRecordError(RecordErrorCode.IO_ERROR, f"lstat:{filename}:{exc.errno}") from exc
    _check_stat_private(st, filename, expect_dir=False)
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _advance_state(state: _LoadedState, entry: ResearchEntry, line: bytes) -> _LoadedState:
    next_hasher = state.log_hasher.copy()
    next_hasher.update(line)
    by_id = dict(state.by_id)
    by_id[entry.entry_id] = entry
    by_digest = dict(state.by_digest)
    by_digest[entry.entry_digest_sha256] = entry
    by_idem = dict(state.by_idem)
    if entry.idempotency_key is not None:
        by_idem[entry.idempotency_key] = (entry.entry_id, _idem_digest(entry.to_dict()))
    withdrawn_by = dict(state.withdrawn_by)
    if entry.kind is EntryKind.WITHDRAWAL and entry.target_entry_id is not None:
        withdrawn_by[entry.target_entry_id] = entry
    superseded_by = {k: list(v) for k, v in state.superseded_by.items()}
    if entry.supersedes_entry_id is not None:
        superseded_by.setdefault(entry.supersedes_entry_id, []).append(entry.entry_id)
    return _LoadedState(
        (*state.entries, entry), by_id, by_digest, by_idem, withdrawn_by, superseded_by,
        state.log_bytes + len(line), next_hasher.hexdigest(), next_hasher,
    )

def _idem_digest(body: Mapping[str, Any]) -> str: return hashlib.sha256(canonical_json_bytes({k: v for k, v in body.items() if k not in _IDEM_EXCLUDED})).hexdigest()
def _tokenize(text: str) -> frozenset[str]: return frozenset(t for t in _TOKEN_RE.findall(text.lower()) if len(t) >= _b["min_term_len"])
def _entry_lifecycle(state: _LoadedState, entry_id: str) -> RecordLifecycleStatus:
    if entry_id in state.withdrawn_by:
        return RecordLifecycleStatus.WITHDRAWN
    return RecordLifecycleStatus.SUPERSEDED if state.superseded_by.get(entry_id) else RecordLifecycleStatus.ACTIVE
def _check_build(entry_b: BuildProvenance, cur_b: BuildProvenance) -> BuildMatchCheck:
    if cur_b.commit_sha is None and cur_b.wheel_sha256 is None:
        return BuildMatchCheck(BuildMatchStatus.UNCHECKED, None, None, None, entry_b, cur_b)
    cm = None if cur_b.commit_sha is None else (entry_b.commit_sha is not None and hmac.compare_digest(entry_b.commit_sha, cur_b.commit_sha))
    wm = None if cur_b.wheel_sha256 is None else (entry_b.wheel_sha256 is not None and hmac.compare_digest(entry_b.wheel_sha256, cur_b.wheel_sha256))
    matched = cm is not False and wm is not False
    return BuildMatchCheck(BuildMatchStatus.MATCHED if matched else BuildMatchStatus.MISMATCHED, matched, cm, wm, entry_b, cur_b)
def _hash_fd_bounded(fd: int, expected: str, artifact_ref: str) -> CitedArtifactCheck:
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.DRIFTED, expected, None, "not_regular_file")
        if st.st_size > _b["max_artifact_bytes"]:
            return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.DRIFTED, expected, None, "artifact_size_exceeded")
        hasher, total, chunk_sz, cap = hashlib.sha256(), 0, _b["hash_chunk_bytes"], _b["max_artifact_bytes"]
        with os.fdopen(fd, "rb", closefd=True) as stream:
            fd = -1
            while chunk := stream.read(chunk_sz):
                total += len(chunk)
                if total > cap:
                    return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.DRIFTED, expected, None, "artifact_size_exceeded")
                hasher.update(chunk)
        actual = hasher.hexdigest()
        ok = hmac.compare_digest(actual, expected)
        return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.VERIFIED if ok else ArtifactIntegrityStatus.DRIFTED, expected, actual, "verified" if ok else "digest_mismatch")
    except OSError as exc:
        return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.DRIFTED, expected, None, f"io_error:{exc.errno}")
    finally:
        if fd >= 0:
            os.close(fd)
def _verify_workspace_artifact(root_fd: int, artifact_ref: str, expected: str) -> CitedArtifactCheck:
    if "\\" in artifact_ref or artifact_ref.startswith(("~", "/")) or "://" in artifact_ref:
        return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.DRIFTED, expected, None, "path_traversal")
    parts = artifact_ref.split("/")
    if any(seg in ("", ".", "..") for seg in parts):
        return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.DRIFTED, expected, None, "path_traversal")
    cur_fd, owned_fd = root_fd, False
    try:
        for seg in parts[:-1]:
            try:
                if stat.S_ISLNK(os.lstat(seg, dir_fd=cur_fd).st_mode):
                    return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.DRIFTED, expected, None, "symlink_rejected")
                nxt = os.open(seg, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=cur_fd)
            except FileNotFoundError:
                return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.MISSING, expected, None, "artifact_missing")
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.DRIFTED, expected, None, "symlink_rejected")
                if exc.errno == errno.ENOTDIR:
                    return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.MISSING, expected, None, "artifact_missing")
                return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.DRIFTED, expected, None, f"io_error:{exc.errno}")
            if owned_fd:
                os.close(cur_fd)
            cur_fd, owned_fd = nxt, True
        leaf = parts[-1]
        try:
            if stat.S_ISLNK(os.lstat(leaf, dir_fd=cur_fd).st_mode):
                return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.DRIFTED, expected, None, "symlink_rejected")
            file_fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, "O_NONBLOCK", 0), dir_fd=cur_fd)
        except FileNotFoundError:
            return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.MISSING, expected, None, "artifact_missing")
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.DRIFTED, expected, None, "symlink_rejected")
            if exc.errno == errno.ENOTDIR:
                return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.MISSING, expected, None, "artifact_missing")
            return CitedArtifactCheck(artifact_ref, ArtifactIntegrityStatus.DRIFTED, expected, None, f"io_error:{exc.errno}")
        return _hash_fd_bounded(file_fd, expected, artifact_ref)
    finally:
        if owned_fd:
            os.close(cur_fd)
def _verify_walkthrough_blob_in_dir(dir_fd: int | None, doc_ref: str, expected_digest: str) -> CitedArtifactCheck:
    if dir_fd is None:
        return CitedArtifactCheck(doc_ref, ArtifactIntegrityStatus.MISSING, expected_digest, None, "store_missing")
    try:
        wt_fd = _open_private_fd(WALKTHROUGHS_DIR, f"dir:{WALKTHROUGHS_DIR}", os.O_RDONLY | os.O_DIRECTORY, expect_dir=True, dir_fd=dir_fd, allow_missing=True)
    except ResearchRecordError as exc:
        return CitedArtifactCheck(doc_ref, ArtifactIntegrityStatus.DRIFTED, expected_digest, None, exc.code.value)
    if wt_fd is None:
        return CitedArtifactCheck(doc_ref, ArtifactIntegrityStatus.MISSING, expected_digest, None, "walkthrough_missing")
    try:
        raw = _read_file_nofollow(wt_fd, f"{expected_digest}.json", max_bytes=_b["max_walkthrough_bytes"])
    except ResearchRecordError as exc:
        return CitedArtifactCheck(doc_ref, ArtifactIntegrityStatus.DRIFTED, expected_digest, None, exc.code.value)
    finally:
        os.close(wt_fd)
    if raw is None:
        return CitedArtifactCheck(doc_ref, ArtifactIntegrityStatus.MISSING, expected_digest, None, "walkthrough_missing")
    try:
        obj = loads_strict_json(raw.decode(), error_code=RecordErrorCode.CORRUPT_LOG)
        _req(isinstance(obj, Mapping) and obj.get("walkthrough_digest_sha256") == expected_digest and raw == canonical_json_bytes(obj), RecordErrorCode.CORRUPT_LOG, "digest_mismatch")
        actual = hashlib.sha256(canonical_json_bytes({k: v for k, v in obj.items() if k != "walkthrough_digest_sha256"})).hexdigest()
    except (UnicodeDecodeError, ResearchRecordError):
        return CitedArtifactCheck(doc_ref, ArtifactIntegrityStatus.DRIFTED, expected_digest, hashlib.sha256(raw).hexdigest(), "digest_mismatch")
    ok = hmac.compare_digest(actual, expected_digest)
    return CitedArtifactCheck(doc_ref, ArtifactIntegrityStatus.VERIFIED if ok else ArtifactIntegrityStatus.DRIFTED, expected_digest, actual, "verified" if ok else "digest_mismatch")
def _aggregate_artifact_checks(checks: Sequence[CitedArtifactCheck]) -> ArtifactIntegrityCheck:
    verified = sum(1 for c in checks if c.status is ArtifactIntegrityStatus.VERIFIED)
    drifted = sum(1 for c in checks if c.status is ArtifactIntegrityStatus.DRIFTED)
    missing = sum(1 for c in checks if c.status is ArtifactIntegrityStatus.MISSING)
    unchecked = sum(1 for c in checks if c.status is ArtifactIntegrityStatus.UNCHECKED)
    if drifted:
        status = ArtifactIntegrityStatus.DRIFTED
    elif missing:
        status = ArtifactIntegrityStatus.MISSING
    elif verified:
        status = ArtifactIntegrityStatus.VERIFIED
    else:
        status = ArtifactIntegrityStatus.UNCHECKED
    return ArtifactIntegrityCheck(status, verified + drifted + missing, verified, drifted, missing, unchecked, tuple(checks))
def _verify_entry_artifacts(entry: ResearchEntry, *, store_dir_fd: int | None, artifact_root_fd: int | None, root_missing: bool) -> ArtifactIntegrityCheck:
    checks: list[CitedArtifactCheck] = []
    for cite in entry.citations:
        if cite.artifact_sha256 is None:
            checks.append(CitedArtifactCheck(cite.artifact_ref, ArtifactIntegrityStatus.UNCHECKED, None, None, "no_expected_sha256"))
        elif _SCHEME_RE.fullmatch(cite.artifact_ref) is not None:
            checks.append(CitedArtifactCheck(cite.artifact_ref, ArtifactIntegrityStatus.UNCHECKED, cite.artifact_sha256, None, "non_file_artifact_ref"))
        elif root_missing:
            checks.append(CitedArtifactCheck(cite.artifact_ref, ArtifactIntegrityStatus.MISSING, cite.artifact_sha256, None, "artifact_root_missing"))
        elif artifact_root_fd is None:
            checks.append(CitedArtifactCheck(cite.artifact_ref, ArtifactIntegrityStatus.UNCHECKED, cite.artifact_sha256, None, "no_artifact_root"))
        else:
            checks.append(_verify_workspace_artifact(artifact_root_fd, cite.artifact_ref, cite.artifact_sha256))
    if entry.walkthrough_document_ref is not None and entry.walkthrough_digest_sha256 is not None:
        checks.append(_verify_walkthrough_blob_in_dir(store_dir_fd, entry.walkthrough_document_ref, entry.walkthrough_digest_sha256))
    return _aggregate_artifact_checks(checks)
@contextmanager
def _open_artifact_root(artifact_root: Path | None) -> Iterator[tuple[int | None, bool]]:
    if artifact_root is None:
        yield None, False; return
    try:
        resolved = Path(artifact_root).resolve(strict=True)
        fd = os.open(resolved, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except FileNotFoundError:
        yield None, True; return
    except OSError as exc:
        raise ResearchRecordError(RecordErrorCode.IO_ERROR, f"open_artifact_root:{exc.errno}") from exc
    try:
        yield fd, False
    finally:
        os.close(fd)
def _check_idem(key: str | None) -> str | None:
    if key is None:
        return None
    checked = req_str(key, "idempotency_key", max_len=_b["idem_max"])
    _req(bool(_IDEM_RE.fullmatch(checked)), RecordErrorCode.SCHEMA_INVALID, "invalid_idempotency_key")
    return checked
def _build_index(state: _LoadedState) -> dict[str, Any]:
    return {
        "schema": RESEARCH_INDEX_SCHEMA, "log_sha256": state.log_sha256, "entry_count": len(state.entries),
        "by_id": {e.entry_id: {"seq": e.seq, "digest_sha256": e.entry_digest_sha256, "kind": e.kind.value, "project_id": e.project_id, "session_id": e.session_id, "created_at_utc": e.created_at_utc} for e in state.entries},
        "by_digest": {d: e.entry_id for d, e in state.by_digest.items()},
        "by_idempotency_key": {k: {"entry_id": eid, "idempotency_digest_sha256": dig} for k, (eid, dig) in state.by_idem.items()},
        "withdrawn_by": {tid: w.entry_id for tid, w in state.withdrawn_by.items()},
        "superseded_by": {eid: list(ch) for eid, ch in state.superseded_by.items()},
    }
def _state_from_entries(entries: Sequence[ResearchEntry], raw: bytes) -> _LoadedState:
    by_id: dict[str, ResearchEntry] = {}
    by_digest: dict[str, ResearchEntry] = {}
    by_idem: dict[str, tuple[str, str]] = {}
    withdrawn_by: dict[str, ResearchEntry] = {}
    superseded_by: dict[str, list[str]] = {}
    for e in entries:
        if e.idempotency_key is not None:
            by_idem[e.idempotency_key] = (e.entry_id, _idem_digest(e.to_dict()))
        if e.kind is EntryKind.WITHDRAWAL and e.target_entry_id is not None:
            withdrawn_by[e.target_entry_id] = e
        if e.supersedes_entry_id is not None:
            superseded_by.setdefault(e.supersedes_entry_id, []).append(e.entry_id)
        by_id[e.entry_id] = by_digest[e.entry_digest_sha256] = e
    hasher = hashlib.sha256(raw)
    return _LoadedState(tuple(entries), by_id, by_digest, by_idem, withdrawn_by, superseded_by, len(raw), hasher.hexdigest(), hasher)
def _truncate_log_nofollow(dir_fd: int, size: int) -> None:
    fd = _open_private_fd(_LOG_FILE, _LOG_FILE, os.O_WRONLY, expect_dir=False, dir_fd=dir_fd)
    assert fd is not None
    try:
        os.ftruncate(fd, size)
        os.fsync(fd)
        os.fsync(dir_fd)
    except OSError as exc:
        raise ResearchRecordError(RecordErrorCode.IO_ERROR, f"truncate:{_LOG_FILE}:{exc.errno}") from exc
    finally:
        os.close(fd)


def _load_state(dir_fd: int, *, verify_index: bool) -> tuple[_LoadedState, bool, int | None]:
    raw = _read_file_nofollow(dir_fd, _LOG_FILE, max_bytes=_b["max_log_bytes"]) or b""
    entries, by_id, by_digest, by_idem, withdrawn_by, superseded_by, line_ends = [], {}, {}, {}, {}, {}, []
    truncate_to: int | None = None
    if raw and not raw.endswith(b"\n"):
        # Recover cleanly from a mid-append SIGKILL torn tail by discarding only the incomplete trailing line.
        last_nl = raw.rfind(b"\n")
        raw = b"" if last_nl < 0 else raw[: last_nl + 1]
        truncate_to = len(raw)
    if raw:
        chunks, offset = raw[:-1].split(b"\n"), 0
        _req(len(chunks) <= _b["max_entries"], RecordErrorCode.LIMIT_EXCEEDED, "entry_cap_exceeded")
        for idx, chunk in enumerate(chunks, start=1):
            _req(b"\r" not in chunk, RecordErrorCode.CORRUPT_LOG, f"cr_in_jsonl_line:{idx}")
            offset += len(chunk) + 1
            line_ends.append(offset)
            try:
                line = chunk.decode()
            except UnicodeDecodeError as exc:
                raise ResearchRecordError(RecordErrorCode.CORRUPT_LOG, "invalid_utf8") from exc
            _req(bool(line.strip()), RecordErrorCode.CORRUPT_LOG, f"blank_line:{idx}")
            e = ResearchEntry.from_stored(loads_strict_json(line, error_code=RecordErrorCode.CORRUPT_LOG), expected_seq=idx)
            _req(e.entry_id not in by_id and e.entry_digest_sha256 not in by_digest, RecordErrorCode.CORRUPT_LOG, f"duplicate_id:{e.entry_id}")
            if e.idempotency_key is not None:
                by_idem[e.idempotency_key] = (e.entry_id, _idem_digest(e.to_dict()))
            if e.kind is EntryKind.WITHDRAWAL:
                target = by_id.get(e.target_entry_id or "")
                _req(target is not None and hmac.compare_digest(target.entry_digest_sha256, e.target_digest or ""), RecordErrorCode.CORRUPT_LOG, f"dangling_withdrawal:{e.entry_id}")
                assert target is not None
                withdrawn_by[target.entry_id] = e
            if e.supersedes_entry_id is not None:
                _req(e.supersedes_entry_id in by_id, RecordErrorCode.CORRUPT_LOG, f"dangling_supersedes:{e.entry_id}")
                superseded_by.setdefault(e.supersedes_entry_id, []).append(e.entry_id)
            entries.append(e); by_id[e.entry_id] = by_digest[e.entry_digest_sha256] = e
    hasher = hashlib.sha256(raw)
    state = _LoadedState(tuple(entries), by_id, by_digest, by_idem, withdrawn_by, superseded_by, len(raw), hasher.hexdigest(), hasher)
    needs_rebuild = False
    if verify_index and (raw_idx := _read_file_nofollow(dir_fd, _INDEX_FILE, max_bytes=_b["max_index_bytes"])) is not None:
        try:
            idx_obj = check_keys(loads_strict_json(raw_idx.decode(), error_code=RecordErrorCode.CORRUPT_INDEX), _INDEX_KEYS, "index")
        except (UnicodeDecodeError, ResearchRecordError) as exc:
            raise ResearchRecordError(RecordErrorCode.CORRUPT_INDEX, str(exc)) from exc
        if idx_obj != _build_index(state):
            prefix_n = idx_obj["entry_count"]
            prefix_ok = type(prefix_n) is int and 0 <= prefix_n < len(entries)
            if prefix_ok:
                prefix_raw = b"" if prefix_n == 0 else raw[:line_ends[prefix_n - 1]]
                prefix_ok = idx_obj == _build_index(_state_from_entries(entries[:prefix_n], prefix_raw))
            _req(prefix_ok, RecordErrorCode.CORRUPT_INDEX, "index_diverged_from_log")
            needs_rebuild = True
    return state, needs_rebuild, truncate_to
def _load_and_repair(dir_fd: int) -> _LoadedState:
    state, needs_rebuild, truncate_to = _load_state(dir_fd, verify_index=True)
    if truncate_to is not None:
        _truncate_log_nofollow(dir_fd, truncate_to)
    if needs_rebuild:
        atomic_write_dir_fd(dir_fd, _INDEX_FILE, canonical_json_bytes(_build_index(state)))
    return state
def _open_walkthroughs_dir(dir_fd: int, *, create: bool) -> int | None:
    created = False
    if create:
        try:
            st = os.lstat(WALKTHROUGHS_DIR, dir_fd=dir_fd)
            _check_stat_private(st, f"dir:{WALKTHROUGHS_DIR}", expect_dir=True)
        except FileNotFoundError:
            try:
                os.mkdir(WALKTHROUGHS_DIR, mode=_b["dir_mode"], dir_fd=dir_fd); created = True
            except OSError as exc:
                raise ResearchRecordError(RecordErrorCode.IO_ERROR, f"mkdir:{WALKTHROUGHS_DIR}:{exc.errno}") from exc
        except OSError as exc:
            raise ResearchRecordError(RecordErrorCode.IO_ERROR, f"lstat:{WALKTHROUGHS_DIR}:{exc.errno}") from exc
    wt_fd = _open_private_fd(WALKTHROUGHS_DIR, f"dir:{WALKTHROUGHS_DIR}", os.O_RDONLY | os.O_DIRECTORY, expect_dir=True, dir_fd=dir_fd, allow_missing=not create)
    if created:
        os.fsync(dir_fd)
    return wt_fd
def _write_walkthrough_blob(dir_fd: int, digest_sha256: str, data: bytes) -> None:
    _req(isinstance(data, (bytes, bytearray)) and len(data) <= _b["max_walkthrough_bytes"], RecordErrorCode.LIMIT_EXCEEDED, f"walkthrough>{_b['max_walkthrough_bytes']}")
    raw, filename = bytes(data), f"{req_sha256(digest_sha256, 'walkthrough_digest_sha256')}.json"
    wt_fd = _open_walkthroughs_dir(dir_fd, create=True)
    assert wt_fd is not None
    try:
        existing = _read_file_nofollow(wt_fd, filename, max_bytes=_b["max_walkthrough_bytes"])
        if existing is not None:
            _req(hmac.compare_digest(existing, raw), RecordErrorCode.CORRUPT_LOG, f"walkthrough_blob_digest_mismatch:{digest_sha256}")
            return
        atomic_write_dir_fd(wt_fd, filename, raw)
    finally:
        os.close(wt_fd)
def _walkthrough_matches_run(dir_fd: int, entry: ResearchEntry, run_id: str) -> bool:
    if entry.walkthrough_document_ref is None or entry.walkthrough_digest_sha256 is None:
        return any(c.run_id == run_id for c in entry.citations)
    wt_fd = _open_walkthroughs_dir(dir_fd, create=False)
    _req(wt_fd is not None, RecordErrorCode.CORRUPT_LOG, f"missing_walkthrough_document:{entry.walkthrough_digest_sha256}")
    assert wt_fd is not None
    try:
        raw = _read_file_nofollow(wt_fd, f"{entry.walkthrough_digest_sha256}.json", max_bytes=_b["max_walkthrough_bytes"])
    finally:
        os.close(wt_fd)
    _req(raw is not None, RecordErrorCode.CORRUPT_LOG, f"missing_walkthrough_document:{entry.walkthrough_digest_sha256}")
    assert raw is not None
    try:
        obj = loads_strict_json(raw.decode(), error_code=RecordErrorCode.CORRUPT_LOG)
    except UnicodeDecodeError as exc:
        raise ResearchRecordError(RecordErrorCode.CORRUPT_LOG, "invalid_walkthrough_utf8") from exc
    _req(isinstance(obj, Mapping) and isinstance(obj.get("run_id"), str), RecordErrorCode.CORRUPT_LOG, f"invalid_walkthrough_run_id:{entry.entry_id}")
    return obj["run_id"] == run_id
def _make_body(*, now: datetime | None, project_id: str, session_id: str, kind: EntryKind, author_role: str, title: str, claim: str, tags: list[str], entities: list[str], build: BuildProvenance | None, citations: list[dict[str, str | None]], evidence_status: EvidenceStatus | None = None, supersedes_entry_id: str | None = None, target_entry_id: str | None = None, target_digest: str | None = None, withdrawal_reason: str | None = None, idempotency_key: str | None = None, redacted: tuple[SecretKind, ...] = (), walkthrough_digest_sha256: str | None = None, walkthrough_document_ref: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": RESEARCH_RECORD_SCHEMA, "created_at_utc": format_utc_timestamp(now),
        "project_id": req_slug(project_id, "project_id"), "session_id": req_slug(session_id, "session_id"),
        "kind": kind.value, "author_role": req_slug(author_role, "author_role"), "title": title, "claim": claim,
        "tags": tags, "entities": entities, "build": (BuildProvenance() if build is None else build).to_dict(),
        "citations": citations, "evidence_status": None if evidence_status is None else evidence_status.value,
        "supersedes_entry_id": supersedes_entry_id, "target_entry_id": target_entry_id, "target_digest": target_digest,
        "withdrawal_reason": withdrawal_reason, "idempotency_key": idempotency_key,
        "redacted_kinds": [k.value for k in redacted], "walkthrough_digest_sha256": walkthrough_digest_sha256,
    }
    if walkthrough_document_ref is not None:
        body["walkthrough_document_ref"] = walkthrough_document_ref
    return body

class ResearchRecordStore:
    """Append-only durable cross-session store backed by JSONL + atomic derived JSON index."""
    def __init__(self, root_dir: Path, *, artifact_root: Path | None = None) -> None:
        self.root_dir = Path(root_dir)
        self.artifact_root = None if artifact_root is None else Path(artifact_root)
        self._state_cache: _StateCache | None = None
    @staticmethod
    def _empty_state() -> _LoadedState:
        hasher = hashlib.sha256()
        return _LoadedState((), {}, {}, {}, {}, {}, 0, hasher.hexdigest(), hasher)
    def _cached_if_fresh(self, dir_fd: int) -> tuple[_LoadedState | None, _FileSig, _FileSig]:
        log_sig = _stat_sig_private(dir_fd, _LOG_FILE)
        idx_sig = _stat_sig_private(dir_fd, _INDEX_FILE)
        cache = self._state_cache
        if cache is not None and cache.log_sig == log_sig and cache.index_sig == idx_sig:
            return cache.state, log_sig, idx_sig
        return None, log_sig, idx_sig
    def _store_cache(self, dir_fd: int, state: _LoadedState) -> None:
        self._state_cache = _StateCache(_stat_sig_private(dir_fd, _LOG_FILE), _stat_sig_private(dir_fd, _INDEX_FILE), state)
    def _load_for_write(self, dir_fd: int) -> _LoadedState:
        cached, log_sig, idx_sig = self._cached_if_fresh(dir_fd)
        if cached is not None and (log_sig is None or idx_sig is not None):
            return cached
        state = _load_and_repair(dir_fd)
        self._store_cache(dir_fd, state)
        return state
    def _read_state(self) -> _LoadedState:
        try:
            with _locked_dir(self.root_dir, exclusive=False, create=False) as dir_fd:
                cached, log_sig, idx_sig = self._cached_if_fresh(dir_fd)
                if cached is not None and (log_sig is None or idx_sig is not None):
                    return cached
                state, needs_rebuild, truncate_to = _load_state(dir_fd, verify_index=True)
                if not needs_rebuild and truncate_to is None:
                    self._state_cache = _StateCache(log_sig, idx_sig, state)
                    return state
        except ResearchRecordError as exc:
            if exc.code is RecordErrorCode.ENTRY_NOT_FOUND and exc.detail.startswith("missing:dir:"):
                self._state_cache = None
                return self._empty_state()
            raise
        try:
            with _locked_dir(self.root_dir, exclusive=True, create=False, create_lock=True) as dir_fd:
                state = _load_and_repair(dir_fd)
                self._store_cache(dir_fd, state)
                return state
        except ResearchRecordError as exc:
            # The index only repeats the log. Whoever may not write it still read the whole record.
            if isinstance(exc.__cause__, OSError) and exc.__cause__.errno in (errno.EPERM, errno.EACCES, errno.EROFS):
                return state
            raise
    @staticmethod
    def _check_replay(state: _LoadedState, body: Mapping[str, Any]) -> AppendReceipt | None:
        idem_key = body["idempotency_key"]
        if idem_key is None or idem_key not in state.by_idem:
            return None
        eid, existing_idem = state.by_idem[idem_key]
        _req(hmac.compare_digest(existing_idem, _idem_digest(body)), RecordErrorCode.IDEMPOTENCY_CONFLICT, idem_key)
        existing = state.by_id[eid]
        return AppendReceipt(existing, True, existing.redacted_kinds)
    def _commit(self, dir_fd: int, state: _LoadedState, body: dict[str, Any], redacted: tuple[SecretKind, ...], *, walkthrough_blob: bytes | None = None) -> AppendReceipt:
        if (replay := self._check_replay(state, body)) is not None:
            return replay
        _req(len(state.entries) < _b["max_entries"], RecordErrorCode.LIMIT_EXCEEDED, "max_entries_reached")
        unsigned = {"seq": len(state.entries) + 1, **body}
        digest = hashlib.sha256(canonical_json_bytes(unsigned)).hexdigest()
        stored = {**unsigned, "entry_id": f"rr-{digest[:_b['id_digest_chars']]}", "entry_digest_sha256": digest}
        line = canonical_json_bytes(stored) + b"\n"
        _req(len(line) <= _b["max_entry_bytes"] and state.log_bytes + len(line) <= _b["max_log_bytes"], RecordErrorCode.LIMIT_EXCEEDED, "log_size_cap_exceeded")
        entry = ResearchEntry.from_stored(stored, expected_seq=unsigned["seq"])
        if walkthrough_blob is not None:
            assert entry.walkthrough_digest_sha256 is not None
            _write_walkthrough_blob(dir_fd, entry.walkthrough_digest_sha256, walkthrough_blob)
        _append_line_nofollow(dir_fd, _LOG_FILE, line)
        next_state = _advance_state(state, entry, line)
        atomic_write_dir_fd(dir_fd, _INDEX_FILE, canonical_json_bytes(_build_index(next_state)))
        self._store_cache(dir_fd, next_state)
        return AppendReceipt(entry, False, redacted)
    def append_entry(self, *, project_id: str, session_id: str, kind: EntryKind, title: str, claim: str, citations: Sequence[RecordCitation], author_role: str = "advisor", tags: Sequence[str] = (), entities: Sequence[str] = (), build: BuildProvenance | None = None, evidence_status: EvidenceStatus | None = None, supersedes_entry_id: str | None = None, idempotency_key: str | None = None, walkthrough_digest_sha256: str | None = None, walkthrough_document_ref: str | None = None, walkthrough_blob: bytes | None = None, walkthrough_run_id: str | None = None, now: datetime | None = None) -> AppendReceipt:
        _req(isinstance(kind, EntryKind) and kind is not EntryKind.WITHDRAWAL, RecordErrorCode.SCHEMA_INVALID, f"invalid_append_kind:{kind!r}")
        _req(evidence_status is None or isinstance(evidence_status, EvidenceStatus), RecordErrorCode.SCHEMA_INVALID, "invalid_evidence_status")
        _req(isinstance(citations, Sequence) and not isinstance(citations, (str, bytes)) and bool(citations), RecordErrorCode.UNCITED_ENTRY, f"{kind.value}:requires_citations")
        _req(len(citations) <= _b["max_citations"], RecordErrorCode.LIMIT_EXCEEDED, "too_many_citations")
        wt_digest = opt_sha256(walkthrough_digest_sha256, "walkthrough_digest_sha256")
        wt_ref = None if walkthrough_document_ref is None else req_walkthrough_doc_ref(walkthrough_document_ref)
        if wt_ref is not None or walkthrough_blob is not None:
            _req(kind is EntryKind.WALKTHROUGH and wt_digest is not None and wt_ref == walkthrough_doc_ref(wt_digest) and walkthrough_blob is not None, RecordErrorCode.SCHEMA_INVALID, "walkthrough_document_binding_invalid")
        wt_run = None if walkthrough_run_id is None else req_slug(walkthrough_run_id, "walkthrough_run_id")
        bucket: list[SecretKind] = []
        c_title = req_str(redact_text(req_str(title, "title", max_len=_b["title_max"]), bucket), "title", max_len=_b["title_max"])
        c_claim = req_str(redact_text(req_str(claim, "claim", max_len=_b["claim_max"], allow_newlines=True), bucket), "claim", max_len=_b["claim_max"], allow_newlines=True)
        cites = [c.redacted(bucket).to_dict() for c in citations]
        c_tags, c_ents = _normalize_labels(tags, "tags", max_count=_b["max_tags"], bucket=bucket), _normalize_labels(entities, "entities", max_count=_b["max_entities"], bucket=bucket)
        redacted, sup_id = tuple(dict.fromkeys(bucket)), (None if supersedes_entry_id is None else req_slug(supersedes_entry_id, "supersedes_entry_id"))
        body = _make_body(now=now, project_id=project_id, session_id=session_id, kind=kind, author_role=author_role, title=c_title, claim=c_claim, tags=c_tags, entities=c_ents, build=build, citations=cites, evidence_status=evidence_status, supersedes_entry_id=sup_id, idempotency_key=_check_idem(idempotency_key), redacted=redacted, walkthrough_digest_sha256=wt_digest, walkthrough_document_ref=wt_ref)
        with _locked_dir(self.root_dir, exclusive=True, create=True) as dir_fd:
            state = self._load_for_write(dir_fd)
            if (replay := self._check_replay(state, body)) is not None:
                return replay
            if sup_id is not None:
                target = state.by_id.get(sup_id)
                _req(target is not None and target.project_id == body["project_id"], RecordErrorCode.ENTRY_NOT_FOUND, str(sup_id))
                assert target is not None
                _req(target.kind is not EntryKind.WITHDRAWAL, RecordErrorCode.INVALID_WITHDRAWAL, f"cannot_supersede_withdrawal:{sup_id}")
                _req(sup_id not in state.withdrawn_by, RecordErrorCode.ALREADY_WITHDRAWN, f"cannot_supersede_withdrawn:{sup_id}")
                if wt_run is not None:
                    _req(target.kind is EntryKind.WALKTHROUGH, RecordErrorCode.SCHEMA_INVALID, f"supersede_target_not_walkthrough:{sup_id}")
                    _req(_walkthrough_matches_run(dir_fd, target, wt_run), RecordErrorCode.SCHEMA_INVALID, f"supersede_target_run_mismatch:{sup_id}")
                    _req(sup_id not in state.superseded_by, RecordErrorCode.IDEMPOTENCY_CONFLICT, f"already_superseded:{sup_id}")
            elif wt_run is not None:
                for existing in state.entries:
                    if existing.kind is EntryKind.WALKTHROUGH and existing.project_id == body["project_id"] and _entry_lifecycle(state, existing.entry_id) is RecordLifecycleStatus.ACTIVE and _walkthrough_matches_run(dir_fd, existing, wt_run):
                        raise ResearchRecordError(RecordErrorCode.IDEMPOTENCY_CONFLICT, f"active_walkthrough_exists:{existing.entry_id}:specify_supersedes_entry_id")
            return self._commit(dir_fd, state, body, redacted, walkthrough_blob=walkthrough_blob)
    def withdraw_entry(self, entry_id: str, reason: str, session_id: str, *, author_role: str = "advisor", citations: Sequence[RecordCitation] = (), build: BuildProvenance | None = None, idempotency_key: str | None = None, now: datetime | None = None) -> AppendReceipt:
        target_id, idem_key = req_slug(entry_id, "entry_id"), _check_idem(idempotency_key)
        _req(len(citations) <= _b["max_citations"], RecordErrorCode.LIMIT_EXCEEDED, "too_many_citations")
        bucket: list[SecretKind] = []
        c_reason = req_str(redact_text(req_str(reason, "reason", max_len=_b["reason_max"]), bucket), "reason", max_len=_b["reason_max"])
        cites, redacted = [c.redacted(bucket).to_dict() for c in citations], tuple(dict.fromkeys(bucket))
        with _locked_dir(self.root_dir, exclusive=True, create=True) as dir_fd:
            state = self._load_for_write(dir_fd)
            target = state.by_id.get(target_id)
            _req(target is not None, RecordErrorCode.ENTRY_NOT_FOUND, target_id)
            assert target is not None
            _req(target.kind is not EntryKind.WITHDRAWAL, RecordErrorCode.INVALID_WITHDRAWAL, target_id)
            _req(target_id not in state.withdrawn_by or (idem_key is not None and idem_key in state.by_idem), RecordErrorCode.ALREADY_WITHDRAWN, target_id)
            body = _make_body(now=now, project_id=target.project_id, session_id=session_id, kind=EntryKind.WITHDRAWAL, author_role=author_role, title=f"Withdraw {target.entry_id}", claim=c_reason, tags=[], entities=[], build=build, citations=cites, target_entry_id=target.entry_id, target_digest=target.entry_digest_sha256, withdrawal_reason=c_reason, idempotency_key=idem_key, redacted=redacted)
            return self._commit(dir_fd, state, body, redacted)
    def read_walkthrough_blob(self, *, entry_id: str | None = None, walkthrough_digest_sha256: str | None = None, document_ref: str | None = None, project_id: str | None = None) -> tuple[ResearchEntry, RecordLifecycleStatus, tuple[str, ...], str | None, str | None, bytes, int, str]:
        eid = None if entry_id is None else req_slug(entry_id, "entry_id")
        wt_dig = opt_sha256(walkthrough_digest_sha256, "walkthrough_digest_sha256")
        doc_ref = None if document_ref is None else req_walkthrough_doc_ref(document_ref)
        proj = None if project_id is None else req_slug(project_id, "project_id")
        _req(any(v is not None for v in (eid, wt_dig, doc_ref)), RecordErrorCode.MISSING_FIELDS, "walkthrough_selector_required")
        if doc_ref is not None:
            ref_match = _WT_DOC_REF_RE.fullmatch(doc_ref)
            assert ref_match is not None
            ref_dig = ref_match.group(1)
            _req(wt_dig is None or hmac.compare_digest(wt_dig, ref_dig), RecordErrorCode.SCHEMA_INVALID, "conflicting_walkthrough_selectors")
            wt_dig = ref_dig
        state = self._read_state()
        entry: ResearchEntry | None = None
        if eid is not None:
            cand = state.by_id.get(eid)
            _req(cand is not None and (proj is None or cand.project_id == proj), RecordErrorCode.ENTRY_NOT_FOUND, eid)
            assert cand is not None
            _req(cand.kind is EntryKind.WALKTHROUGH, RecordErrorCode.SCHEMA_INVALID, f"not_walkthrough_entry:{eid}")
            _req(wt_dig is None or cand.walkthrough_digest_sha256 == wt_dig, RecordErrorCode.SCHEMA_INVALID, "conflicting_walkthrough_selectors")
            entry = cand
        else:
            for cand in reversed(state.entries):
                if cand.kind is EntryKind.WALKTHROUGH and cand.walkthrough_digest_sha256 == wt_dig and (proj is None or cand.project_id == proj):
                    entry = cand; break
            _req(entry is not None, RecordErrorCode.ENTRY_NOT_FOUND, str(wt_dig))
        assert entry is not None
        _req(entry.walkthrough_digest_sha256 is not None and entry.walkthrough_document_ref is not None, RecordErrorCode.ENTRY_NOT_FOUND, f"no_walkthrough_document:{entry.entry_id}")
        assert entry.walkthrough_digest_sha256 is not None
        with _locked_dir(self.root_dir, exclusive=False, create=False) as dir_fd:
            wt_fd = _open_walkthroughs_dir(dir_fd, create=False)
            _req(wt_fd is not None, RecordErrorCode.ENTRY_NOT_FOUND, f"missing_walkthrough_document:{entry.walkthrough_digest_sha256}")
            assert wt_fd is not None
            try:
                raw = _read_file_nofollow(wt_fd, f"{entry.walkthrough_digest_sha256}.json", max_bytes=_b["max_walkthrough_bytes"])
            finally:
                os.close(wt_fd)
        _req(raw is not None, RecordErrorCode.ENTRY_NOT_FOUND, f"missing_walkthrough_document:{entry.walkthrough_digest_sha256}")
        assert raw is not None
        tomb = state.withdrawn_by.get(entry.entry_id)
        return entry, _entry_lifecycle(state, entry.entry_id), tuple(state.superseded_by.get(entry.entry_id, ())), None if tomb is None else tomb.entry_id, None if tomb is None else tomb.withdrawal_reason, raw, len(state.entries), state.log_sha256
    def _point_read(self, *, entry_id: str | None = None, digest_sha256: str | None = None) -> tuple[bool, ResearchEntry | None]:
        """Fast single-line lookup using a fresh verified `index.json`; returns `(handled, entry)`."""
        try:
            with _locked_dir(self.root_dir, exclusive=False, create=False) as dir_fd:
                cached, log_sig, idx_sig = self._cached_if_fresh(dir_fd)
                if cached is not None and (log_sig is None or idx_sig is not None):
                    found = cached.by_id.get(entry_id) if entry_id is not None else cached.by_digest.get(digest_sha256 or "")
                    return True, found
                if log_sig is None and idx_sig is None:
                    return True, None
                if log_sig is None or idx_sig is None:
                    return False, None
                raw_log = _read_file_nofollow(dir_fd, _LOG_FILE, max_bytes=_b["max_log_bytes"])
                raw_idx = _read_file_nofollow(dir_fd, _INDEX_FILE, max_bytes=_b["max_index_bytes"])
                if not raw_log or not raw_log.endswith(b"\n") or raw_idx is None:
                    return False, None
                try:
                    idx_obj = check_keys(loads_strict_json(raw_idx.decode(), error_code=RecordErrorCode.CORRUPT_INDEX), _INDEX_KEYS, "index")
                except (UnicodeDecodeError, ResearchRecordError) as exc:
                    raise ResearchRecordError(RecordErrorCode.CORRUPT_INDEX, str(exc)) from exc
                if (
                    idx_obj.get("schema") != RESEARCH_INDEX_SCHEMA
                    or not isinstance(idx_obj.get("log_sha256"), str)
                    or not hmac.compare_digest(idx_obj["log_sha256"], hashlib.sha256(raw_log).hexdigest())
                ):
                    return False, None
                chunks = raw_log[:-1].split(b"\n")
                by_id, by_digest = idx_obj.get("by_id"), idx_obj.get("by_digest")
                if (
                    type(idx_obj.get("entry_count")) is not int
                    or idx_obj["entry_count"] != len(chunks)
                    or not isinstance(by_id, Mapping)
                    or not isinstance(by_digest, Mapping)
                    or len(by_id) != len(chunks)
                    or len(by_digest) != len(chunks)
                ):
                    return False, None
                eid = entry_id
                if eid is None:
                    resolved = by_digest.get(digest_sha256 or "")
                    if resolved is None:
                        return True, None
                    if not isinstance(resolved, str):
                        return False, None
                    eid = resolved
                meta = by_id.get(eid)
                if meta is None:
                    return True, None
                if (
                    not isinstance(meta, Mapping)
                    or type(meta.get("seq")) is not int
                    or not (1 <= meta["seq"] <= len(chunks))
                    or not isinstance(meta.get("digest_sha256"), str)
                ):
                    return False, None
                seq = meta["seq"]
                chunk = chunks[seq - 1]
                if b"\r" in chunk:
                    return False, None
                try:
                    line = chunk.decode()
                except UnicodeDecodeError:
                    return False, None
                if not line.strip():
                    return False, None
                entry = ResearchEntry.from_stored(loads_strict_json(line, error_code=RecordErrorCode.CORRUPT_LOG), expected_seq=seq)
                expected_meta = {
                    "seq": entry.seq, "digest_sha256": entry.entry_digest_sha256, "kind": entry.kind.value,
                    "project_id": entry.project_id, "session_id": entry.session_id, "created_at_utc": entry.created_at_utc,
                }
                if entry.entry_id != eid or meta != expected_meta:
                    return False, None
                if digest_sha256 is not None and not hmac.compare_digest(entry.entry_digest_sha256, digest_sha256):
                    return False, None
                return True, entry
        except ResearchRecordError as exc:
            if exc.code is RecordErrorCode.ENTRY_NOT_FOUND and exc.detail.startswith("missing:dir:"):
                self._state_cache = None
                return True, None
            raise
    def get_entry(self, entry_id: str) -> ResearchEntry | None:
        eid = req_slug(entry_id, "entry_id")
        handled, entry = self._point_read(entry_id=eid)
        return entry if handled else self._read_state().by_id.get(eid)
    def get_by_digest(self, digest_sha256: str) -> ResearchEntry | None:
        dig = req_sha256(digest_sha256, "digest_sha256")
        handled, entry = self._point_read(digest_sha256=dig)
        return entry if handled else self._read_state().by_digest.get(dig)
    def list_entries(self, *, project_id: str | None = None, include_withdrawals: bool = False) -> tuple[ResearchEntry, ...]:
        proj = None if project_id is None else req_slug(project_id, "project_id")
        return tuple(e for e in self._read_state().entries if (proj is None or e.project_id == proj) and (include_withdrawals or e.kind is not EntryKind.WITHDRAWAL))
    def rebuild_index(self) -> RecordSummary:
        with _locked_dir(self.root_dir, exclusive=True, create=True) as dir_fd:
            state, _, truncate_to = _load_state(dir_fd, verify_index=False)
            if truncate_to is not None:
                _truncate_log_nofollow(dir_fd, truncate_to)
            atomic_write_dir_fd(dir_fd, _INDEX_FILE, canonical_json_bytes(_build_index(state)))
            self._store_cache(dir_fd, state)
        return self.summarize()
    def query_record(self, *, project_id: str | None = None, session_id: str | None = None, exclude_session_id: str | None = None, kinds: Sequence[EntryKind] = (), tags: Sequence[str] = (), entities: Sequence[str] = (), run_ids: Sequence[str] = (), text_query: str = "", include_withdrawn: bool = False, include_superseded: bool = False, limit: int = DEFAULT_QUERY_RESULTS, max_bytes: int = DEFAULT_QUERY_BYTES) -> QueryResult:
        cap, budget = _req_pos_int(limit, "limit", upper=_b["max_query_results"], code=RecordErrorCode.LIMIT_EXCEEDED), _req_pos_int(max_bytes, "max_bytes", upper=_b["max_query_bytes"], code=RecordErrorCode.BUDGET_EXCEEDED)
        proj, sess, excl = (None if v is None else req_slug(v, n) for v, n in ((project_id, "project_id"), (session_id, "session_id"), (exclude_session_id, "exclude_session_id")))
        kind_set = frozenset(EntryKind(k) for k in kinds) if kinds else SUBSTANTIVE_KINDS
        qt, qe, qr = frozenset(t.strip().lower() for t in tags if t.strip()), frozenset(e.strip().lower() for e in entities if e.strip()), frozenset(r.strip() for r in run_ids if r.strip())
        qw = _tokenize(req_str(text_query, "text_query", max_len=_b["reason_max"], allow_empty=True))
        state, has_signal = self._read_state(), bool(qt or qe or qr or qw)
        scoped = [e for e in state.entries if (proj is None or e.project_id == proj) and (sess is None or e.session_id == sess) and (excl is None or e.session_id != excl) and e.kind in kind_set]
        w_total, s_total, scored = 0, 0, []
        for e in scoped:
            lifecycle = _entry_lifecycle(state, e.entry_id)
            if lifecycle is RecordLifecycleStatus.WITHDRAWN:
                w_total += 1
                if not include_withdrawn:
                    continue
            elif lifecycle is RecordLifecycleStatus.SUPERSEDED:
                s_total += 1
                if not include_superseded:
                    continue
            tomb = state.withdrawn_by.get(e.entry_id)
            sup_by = tuple(state.superseded_by.get(e.entry_id, ()))
            mt, me, mr = tuple(sorted(qt & set(e.tags))), tuple(sorted(qe & set(e.entities))), tuple(sorted(qr & {c.run_id for c in e.citations}))
            mw = tuple(sorted(qw & (_tokenize(f"{e.title} {e.claim}") | set(e.tags) | set(e.entities))))
            overlap = len(mr) * _b["weight_run"] + len(me) * _b["weight_entity"] + len(mt) * _b["weight_tag"] + len(mw) * _b["weight_term"]
            if has_signal and overlap == 0:
                continue
            score = overlap + (_b["weight_active"] if lifecycle is RecordLifecycleStatus.ACTIVE else 0) + (_b["weight_walkthrough"] if e.kind is EntryKind.WALKTHROUGH else 0)
            scored.append(QueryMatch(e, score, lifecycle, lifecycle is RecordLifecycleStatus.SUPERSEDED, tomb is not None, None if tomb is None else tomb.entry_id, None if tomb is None else tomb.withdrawal_reason, sup_by, mt, me, mr, mw))
        rank_map = {RecordLifecycleStatus.ACTIVE: 0, RecordLifecycleStatus.SUPERSEDED: _b["rank_superseded"], RecordLifecycleStatus.WITHDRAWN: _b["rank_withdrawn"]}
        scored.sort(key=lambda m: (-m.score, rank_map[m.status], -m.entry.seq, m.entry.entry_id))
        limited, kept, used, omit_b = scored[:cap], [], 0, 0
        for idx, match in enumerate(limited):
            size = len(canonical_json_bytes(match.to_dict()))
            if used + size > budget:
                omit_b = len(limited) - idx; break
            kept.append(match); used += size
        omit_l = len(scored) - len(limited)
        return QueryResult(tuple(kept), len(scoped), len(scoped) - w_total - s_total, s_total, w_total, omit_l, omit_b, used, bool(omit_l or omit_b), len(state.entries), state.log_sha256)
    def verify_citations(self, cited_entry_ids: Sequence[str], *, expected_digests: Mapping[str, str] | None = None, current_build: BuildProvenance | None = None, artifact_root: Path | None = None) -> CitationVerificationReport:
        _req(isinstance(cited_entry_ids, Sequence) and not isinstance(cited_entry_ids, (str, bytes)), RecordErrorCode.INVALID_CITATION, "cited_entry_ids_must_be_list")
        unique_ids = tuple(dict.fromkeys(req_slug(eid, "cited_entry_id") for eid in cited_entry_ids))
        _req(len(unique_ids) <= _b["max_verify_ids"], RecordErrorCode.LIMIT_EXCEEDED, "too_many_cited_ids")
        pinned: dict[str, str] = {}
        for key, val in (expected_digests or {}).items():
            eid = req_slug(key, "expected_digests.key")
            _req(eid in unique_ids, RecordErrorCode.INVALID_CITATION, f"unreferenced_expected_digest:{eid}")
            pinned[eid] = req_sha256(val, f"expected_digests.{eid}")
        cur_b = BuildProvenance() if current_build is None else current_build
        eff_root = self.artifact_root if artifact_root is None else Path(artifact_root)
        state = self._read_state()
        items, missing, mismatch, withdrawn, superseded, drift, art_drift, art_missing = [], 0, 0, 0, 0, 0, 0, 0
        empty_art = _aggregate_artifact_checks(())
        @contextmanager
        def _maybe_store_fd() -> Iterator[int | None]:
            try:
                with _locked_dir(self.root_dir, exclusive=False, create=False) as fd:
                    yield fd
            except ResearchRecordError as exc:
                if exc.code is RecordErrorCode.ENTRY_NOT_FOUND and exc.detail.startswith("missing:dir:"):
                    yield None; return
                raise
        with _maybe_store_fd() as store_fd, _open_artifact_root(eff_root) as (root_fd, root_missing):
            for eid in unique_ids:
                exp, entry = pinned.get(eid), state.by_id.get(eid)
                if entry is None:
                    missing += 1
                    ed = EntryDigestCheck(EntryDigestStatus.MISSING, exp is not None, None, exp)
                    bm = BuildMatchCheck(BuildMatchStatus.UNCHECKED, None, None, None, None, cur_b)
                    items.append(CitationCheckItem(eid, CitationStatus.MISSING, None, None, exp, None, None, None, None, (), ed, bm, empty_art, "entry_not_found"))
                    continue
                digest_ok = exp is None or hmac.compare_digest(exp, entry.entry_digest_sha256)
                ed = EntryDigestCheck(EntryDigestStatus.VERIFIED if digest_ok else EntryDigestStatus.MISMATCH, exp is not None, entry.entry_digest_sha256, exp)
                bm = _check_build(entry.build, cur_b)
                ai = _verify_entry_artifacts(entry, store_dir_fd=store_fd, artifact_root_fd=root_fd, root_missing=root_missing)
                lifecycle = _entry_lifecycle(state, eid)
                tomb, sup = state.withdrawn_by.get(eid), tuple(state.superseded_by.get(eid, ()))
                drift += int(bm.status is BuildMatchStatus.MISMATCHED)
                art_drift += int(ai.status is ArtifactIntegrityStatus.DRIFTED)
                art_missing += int(ai.status is ArtifactIntegrityStatus.MISSING)
                tid, trea = (None, None) if tomb is None else (tomb.entry_id, tomb.withdrawal_reason)
                if not digest_ok:
                    mismatch += 1; st, detail = CitationStatus.DIGEST_MISMATCH, "digest_mismatch"
                elif lifecycle is RecordLifecycleStatus.WITHDRAWN:
                    withdrawn += 1; st, detail = CitationStatus.WITHDRAWN, "entry_withdrawn"
                elif lifecycle is RecordLifecycleStatus.SUPERSEDED:
                    superseded += 1; st, detail = CitationStatus.SUPERSEDED, "entry_superseded"
                elif ai.status is ArtifactIntegrityStatus.DRIFTED:
                    st, detail = CitationStatus.ACTIVE, "artifact_drift"
                elif ai.status is ArtifactIntegrityStatus.MISSING:
                    st, detail = CitationStatus.ACTIVE, "artifact_missing"
                elif bm.status is BuildMatchStatus.MISMATCHED:
                    st, detail = CitationStatus.ACTIVE, "build_drift"
                else:
                    st, detail = CitationStatus.ACTIVE, "verified"
                items.append(CitationCheckItem(eid, st, lifecycle, entry.entry_digest_sha256, exp, bm.matches, entry.build, tid, trea, sup, ed, bm, ai, detail))
        all_ok = missing == mismatch == withdrawn == superseded == drift == art_drift == art_missing == 0
        return CitationVerificationReport(all_ok, cur_b, tuple(items), missing, mismatch, withdrawn, superseded, drift, art_drift, art_missing, len(state.entries), state.log_sha256)
    def summarize(self, *, project_id: str | None = None) -> RecordSummary:
        proj, state = (None if project_id is None else req_slug(project_id, "project_id")), self._read_state()
        scoped = [e for e in state.entries if proj is None or e.project_id == proj]
        subst, counts = [e for e in scoped if e.kind is not EntryKind.WITHDRAWAL], {k.value: 0 for k in EntryKind}
        for e in scoped:
            counts[e.kind.value] += 1
        w_cnt = sum(1 for e in subst if _entry_lifecycle(state, e.entry_id) is RecordLifecycleStatus.WITHDRAWN)
        s_cnt = sum(1 for e in subst if _entry_lifecycle(state, e.entry_id) is RecordLifecycleStatus.SUPERSEDED)
        latest = scoped[-1] if scoped else None
        return RecordSummary(len(subst), len(subst) - w_cnt - s_cnt, w_cnt, s_cnt, counts, tuple(sorted({e.session_id for e in scoped})), None if latest is None else latest.entry_id, None if latest is None else latest.created_at_utc, len(state.entries), state.log_sha256)

def format_advisor_brief(entries: Sequence[ResearchEntry | QueryMatch], *, max_bytes: int = DEFAULT_BRIEF_BYTES, withdrawn_count: int = 0, superseded_count: int = 0, record_revision: int | None = None, log_sha256: str | None = None) -> str:
    """Render a deterministic, byte-bounded citation-tagged Advisor prompt digest."""
    budget = _req_pos_int(max_bytes, "max_bytes", upper=_b["max_brief_bytes"], code=RecordErrorCode.BUDGET_EXCEEDED)
    _req(type(withdrawn_count) is int and withdrawn_count >= 0, RecordErrorCode.SCHEMA_INVALID, "invalid_withdrawn_count")
    _req(type(superseded_count) is int and superseded_count >= 0, RecordErrorCode.SCHEMA_INVALID, "invalid_superseded_count")
    short = _b["short_digest_chars"]
    rev_part = ""
    if record_revision is not None or log_sha256 is not None:
        _req(type(record_revision) is int and record_revision >= 0 and log_sha256 is not None, RecordErrorCode.SCHEMA_INVALID, "invalid_record_revision")
        assert log_sha256 is not None
        rev_part = f", rev={record_revision}:{req_sha256(log_sha256, 'log_sha256')[:short]}"
    header = f"# Research Record Brief (shown={{shown}}/{len(entries)}, withdrawn_count={withdrawn_count}, superseded_count={superseded_count}{rev_part})\n"
    if not entries:
        empty = header.format(shown=0) + "_No active prior research record entries. Do not invent priors._\n"
        _req(len(empty.encode()) <= budget, RecordErrorCode.BUDGET_EXCEEDED, f"brief_header>{budget}")
        return empty
    lines, chosen = [], []
    for item in entries:
        e = item.entry if isinstance(item, QueryMatch) else item
        st = item.status.value if isinstance(item, QueryMatch) else RecordLifecycleStatus.ACTIVE.value
        refs = ", ".join(f"{c.run_id}:{c.artifact_ref}" for c in e.citations) or "none"
        commit = "unverified" if e.build.commit_sha is None else e.build.commit_sha[:short]
        lines.append(f"- [{e.entry_id} sha256:{e.entry_digest_sha256[:short]} kind:{e.kind.value} session:{e.session_id} status:{st} commit:{commit}] {e.title}: {' '.join(e.claim.split())} (refs: {refs})\n")
    for idx, line in enumerate(lines):
        rem = len(lines) - (idx + 1)
        foot = f"_omitted_entries={rem} (max_bytes={budget})_\n" if rem else ""
        if len((header.format(shown=idx + 1) + "".join(chosen) + line + foot).encode()) > budget:
            break
        chosen.append(line)
    omitted = len(lines) - len(chosen)
    out = header.format(shown=len(chosen)) + "".join(chosen) + (f"_omitted_entries={omitted} (max_bytes={budget})_\n" if omitted else "")
    _req(len(out.encode()) <= budget, RecordErrorCode.BUDGET_EXCEEDED, f"brief_header>{budget}")
    return out
