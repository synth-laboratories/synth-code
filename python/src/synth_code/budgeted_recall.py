"""Permission-filtered budgeted recall with deterministic ranking and lifecycle semantics (SUB-302).

Key guarantees:

* **Explicit workspace opt-in**: when ``recall_opt_in=False`` (the default,
  including for external profiles), ``select()`` returns an empty
  ``RecallSelection`` immediately before reading or ranking any entries.
* **Permission filtering strictly before ranking or reading**: entries whose
  ``workspace_id != target_workspace_id``, ``source_id not in permitted_sources``,
  or ``status != "active"`` are rejected purely on metadata before any entry
  content, summary, tags, or ranking score is read.
* **Deterministic ranking**: permitted active entries are ranked by
  ``(task_match_score, version_match, is_failure_or_conflict_bonus,
  walkthrough_bonus, created_ts, entry_id)`` so relevant dead ends and
  conflicts are surfaced alongside decisions.
* **Strict byte and token budgets**: enforces both ``max_bytes`` and
  ``max_tokens`` and reports ``omitted_count``, ``bytes_used``, ``tokens_used``,
  ``cache_key``, and ``per_item_reasons``.
* **Immediate cache invalidation**: ``cache_key`` hashes
  ``(grant_generation, workspace_id, task_id, sorted(permitted_sources),
  policy_hash, max_bytes, log_digest)`` (plus token budget and query filters),
  so any grant, source, policy, or entry lifecycle change invalidates derived
  caches immediately.
* **Distinct lifecycle operations**:
  - ``supersede(old_id, new_entry)`` replaces an entry while keeping lineage.
  - ``withdraw(entry_id)`` excludes an entry from retrieval without pretending erasure.
  - ``forget_optional(entry_id)`` purges ``optional_content`` and ``summary``
    and invalidates caches while preserving the immutable ``audit_receipt_id``.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import math
import os
import re
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

__all__ = [
    "RECALL_STORE_SCHEMA",
    "VALID_RECALL_KINDS",
    "VALID_RECALL_STATUSES",
    "BudgetedRecallStore",
    "RecallEntry",
    "RecallError",
    "RecallKind",
    "RecallSelection",
    "RecallStatus",
    "canonical_json_bytes",
    "canonical_sha256",
    "create_recall_entry",
    "entry_recall_bytes",
    "estimate_tokens",
    "ranking_key",
    "resolve_profile_recall_opt_in",
]

from .limits import LIMITS

RECALL_STORE_SCHEMA = "synth.budgeted-recall.v1"

_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_MAX_STORE_BYTES = LIMITS.recall_store_bytes


class RecallKind(StrEnum):
    """Supported recall entry categories."""

    DECISION = "decision"
    DEAD_END = "dead_end"
    CONFLICT = "conflict"
    FINDING = "finding"
    WALKTHROUGH = "walkthrough"


class RecallStatus(StrEnum):
    """Lifecycle states for recall entries."""

    ACTIVE = "active"
    SUPERSEDED = "superseded"
    WITHDRAWN = "withdrawn"
    FORGOTTEN = "forgotten"


VALID_RECALL_KINDS: frozenset[str] = frozenset(kind.value for kind in RecallKind)
VALID_RECALL_STATUSES: frozenset[str] = frozenset(status.value for status in RecallStatus)
_FAILURE_OR_CONFLICT_KINDS: frozenset[str] = frozenset({RecallKind.DEAD_END.value, RecallKind.CONFLICT.value})


class RecallError(ValueError):
    """Typed error for budgeted recall validation, lifecycle, and storage operations."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


# ---------------------------------------------------------------- helpers


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize ``payload`` deterministically as canonical UTF-8 JSON."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def canonical_sha256(payload: Any) -> str:
    """Compute lowercase 64-character SHA-256 hex digest of canonical JSON ``payload``."""
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def _require_nonempty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise RecallError("invalid_field", f"{field} must be a non-empty string")
    return value.strip()


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise RecallError("invalid_field", f"{field} must be a string without NUL bytes")
    return value


def _require_hex64(value: Any, field: str) -> str:
    if not isinstance(value, str) or _HEX64_RE.fullmatch(value) is None:
        raise RecallError("invalid_digest", f"{field} must be a 64-character lowercase SHA-256 hex digest")
    return value


def _require_finite_ts(value: Any, field: str = "created_ts") -> float:
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise RecallError("invalid_timestamp", f"{field} must be a finite number")
    return float(value)


def _normalize_tags(tags: Sequence[str]) -> tuple[str, ...]:
    if isinstance(tags, str):
        raise RecallError("invalid_tags", "task_tags must be a sequence of strings, not a bare string")
    cleaned: list[str] = []
    seen: set[str] = set()
    for tag in tags:
        norm = _require_nonempty_str(tag, "task_tag")
        key = norm.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(norm)
    return tuple(cleaned)


def _reject_json_constant(token: str) -> Any:
    raise RecallError("store_corrupt", f"disallowed JSON constant {token!r}")


def _fsync_directory(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    dir_fd = os.open(directory, flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _validate_parent_dir(directory: Path) -> Path:
    try:
        info = os.lstat(directory)
    except FileNotFoundError:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = os.lstat(directory)
    except OSError as error:
        raise RecallError("store_unreadable", f"unable to inspect storage directory: {error}") from error
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise RecallError("store_path_invalid", "storage parent must be a real directory")
    return directory


def _read_regular_json(path: Path) -> dict[str, Any] | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise RecallError("store_symlink_refused", "storage path must not be a symlink") from error
        raise RecallError("store_unreadable", f"unable to open recall store: {error}") from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RecallError("store_not_regular", "storage path must be a regular file")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(_MAX_STORE_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _MAX_STORE_BYTES:
        raise RecallError("store_corrupt", "recall store exceeds maximum byte limit")
    try:
        parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RecallError("store_corrupt", f"invalid JSON in recall store: {error}") from error
    if not isinstance(parsed, dict):
        raise RecallError("store_corrupt", "recall store root must be a JSON object")
    return parsed


def _atomic_write_json_0600(path: Path, payload: Mapping[str, Any]) -> None:
    parent = _validate_parent_dir(path.parent)
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    except OSError as error:
        raise RecallError("store_unreadable", f"unable to inspect storage path: {error}") from error
    if existing is not None:
        if stat.S_ISLNK(existing.st_mode):
            raise RecallError("store_symlink_refused", "storage path must not be a symlink")
        if not stat.S_ISREG(existing.st_mode):
            raise RecallError("store_not_regular", "storage path must be a regular file")
    encoded = (json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    tmp_path = parent / f".{path.name}.{uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(tmp_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
        _fsync_directory(parent)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_path)
        raise


def resolve_profile_recall_opt_in(profile: Mapping[str, Any] | None) -> bool:
    """Resolve explicit workspace recall opt-in from a profile (defaults to ``False``)."""
    if not isinstance(profile, Mapping):
        return False
    return profile.get("recall_opt_in") is True


# ---------------------------------------------------------------- models


@dataclass(frozen=True, slots=True)
class RecallEntry:
    """Workspace-scoped memory recall record with provenance and lifecycle metadata."""

    entry_id: str
    workspace_id: str
    source_id: str
    kind: str
    task_tags: tuple[str, ...]
    version_tag: str
    summary: str
    evidence_ref: str
    created_ts: float
    content_sha256: str
    optional_content: str | None = None
    status: str = RecallStatus.ACTIVE.value
    superseded_by: str | None = None
    audit_receipt_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "entry_id", _require_nonempty_str(self.entry_id, "entry_id"))
        object.__setattr__(self, "workspace_id", _require_nonempty_str(self.workspace_id, "workspace_id"))
        object.__setattr__(self, "source_id", _require_nonempty_str(self.source_id, "source_id"))
        kind_val = self.kind.value if isinstance(self.kind, RecallKind) else self.kind
        if not isinstance(kind_val, str) or kind_val not in VALID_RECALL_KINDS:
            raise RecallError(
                "invalid_kind",
                f"kind must be one of {sorted(VALID_RECALL_KINDS)}, got {kind_val!r}",
            )
        object.__setattr__(self, "kind", kind_val)
        object.__setattr__(self, "task_tags", _normalize_tags(self.task_tags))
        object.__setattr__(self, "version_tag", _require_str(self.version_tag, "version_tag"))
        status_val = self.status.value if isinstance(self.status, RecallStatus) else self.status
        if not isinstance(status_val, str) or status_val not in VALID_RECALL_STATUSES:
            raise RecallError(
                "invalid_status",
                f"status must be one of {sorted(VALID_RECALL_STATUSES)}, got {status_val!r}",
            )
        object.__setattr__(self, "status", status_val)
        summary_val = _require_str(self.summary, "summary")
        if status_val != RecallStatus.FORGOTTEN.value and not summary_val.strip():
            raise RecallError("invalid_summary", "active/superseded/withdrawn entries require a non-empty summary")
        object.__setattr__(self, "summary", summary_val)
        object.__setattr__(self, "evidence_ref", _require_nonempty_str(self.evidence_ref, "evidence_ref"))
        object.__setattr__(self, "created_ts", _require_finite_ts(self.created_ts, "created_ts"))
        # A forgotten entry keeps no hash of its text: it would confirm a guess of what was forgotten (12B).
        if status_val == RecallStatus.FORGOTTEN.value and self.content_sha256 == "":
            pass
        else:
            object.__setattr__(self, "content_sha256", _require_hex64(self.content_sha256, "content_sha256"))
        if self.optional_content is not None:
            object.__setattr__(self, "optional_content", _require_str(self.optional_content, "optional_content"))
        if self.superseded_by is not None:
            object.__setattr__(self, "superseded_by", _require_nonempty_str(self.superseded_by, "superseded_by"))
        object.__setattr__(
            self,
            "audit_receipt_id",
            _require_nonempty_str(self.audit_receipt_id, "audit_receipt_id"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "workspace_id": self.workspace_id,
            "source_id": self.source_id,
            "kind": self.kind,
            "task_tags": list(self.task_tags),
            "version_tag": self.version_tag,
            "summary": self.summary,
            "evidence_ref": self.evidence_ref,
            "created_ts": self.created_ts,
            "content_sha256": self.content_sha256,
            "optional_content": self.optional_content,
            "status": self.status,
            "superseded_by": self.superseded_by,
            "audit_receipt_id": self.audit_receipt_id,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> RecallEntry:
        return cls(
            entry_id=str(raw["entry_id"]),
            workspace_id=str(raw["workspace_id"]),
            source_id=str(raw["source_id"]),
            kind=str(raw["kind"]),
            task_tags=tuple(raw.get("task_tags", ())),
            version_tag=str(raw.get("version_tag", "")),
            summary=str(raw.get("summary", "")),
            evidence_ref=str(raw["evidence_ref"]),
            created_ts=float(raw["created_ts"]),
            content_sha256=str(raw["content_sha256"]),
            optional_content=None if raw.get("optional_content") is None else str(raw["optional_content"]),
            status=str(raw.get("status", RecallStatus.ACTIVE.value)),
            superseded_by=None if raw.get("superseded_by") is None else str(raw["superseded_by"]),
            audit_receipt_id=str(raw["audit_receipt_id"]),
        )


def recall_receipt_id(entry_id: str, workspace_id: str, source_id: str, created_ts: float) -> str:
    """The entry's audit receipt, from its identity only: nothing derived from its text (12B)."""
    identity = {"entry_id": entry_id, "workspace_id": workspace_id, "source_id": source_id,
                "created_ts": float(created_ts)}
    return "rcpt-" + canonical_sha256(identity)[:16]


def _receipt_without_text(entry: RecallEntry) -> str:
    """An older derived receipt hashed the content too: re-derive it from the identity alone.

    A receipt given by the caller (not derived) names no text and is kept as it is.
    """
    identity = {"entry_id": entry.entry_id, "workspace_id": entry.workspace_id, "source_id": entry.source_id,
                "created_ts": float(entry.created_ts)}
    legacy = "rcpt-" + canonical_sha256({**identity, "content_sha256": entry.content_sha256})[:16]
    if entry.audit_receipt_id != legacy:
        return entry.audit_receipt_id
    return recall_receipt_id(entry.entry_id, entry.workspace_id, entry.source_id, entry.created_ts)


def create_recall_entry(
    *,
    entry_id: str,
    workspace_id: str,
    source_id: str,
    kind: RecallKind | str,
    task_tags: Sequence[str],
    version_tag: str,
    summary: str,
    evidence_ref: str,
    created_ts: float,
    optional_content: str | None = None,
    audit_receipt_id: str | None = None,
    status: RecallStatus | str = RecallStatus.ACTIVE,
    superseded_by: str | None = None,
) -> RecallEntry:
    """Create a ``RecallEntry`` with deterministic ``content_sha256`` and ``audit_receipt_id``."""
    kind_val = kind.value if isinstance(kind, RecallKind) else str(kind)
    content_sha256 = canonical_sha256(
        {
            "summary": summary,
            "optional_content": optional_content,
            "evidence_ref": evidence_ref,
            "kind": kind_val,
        }
    )
    receipt_id = audit_receipt_id or recall_receipt_id(entry_id, workspace_id, source_id, created_ts)
    return RecallEntry(
        entry_id=entry_id,
        workspace_id=workspace_id,
        source_id=source_id,
        kind=kind_val,
        task_tags=tuple(task_tags),
        version_tag=version_tag,
        summary=summary,
        evidence_ref=evidence_ref,
        created_ts=created_ts,
        content_sha256=content_sha256,
        optional_content=optional_content,
        status=status.value if isinstance(status, RecallStatus) else str(status),
        superseded_by=superseded_by,
        audit_receipt_id=receipt_id,
    )


def _recall_payload(entry: RecallEntry) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "entry_id": entry.entry_id,
        "kind": entry.kind,
        "version_tag": entry.version_tag,
        "task_tags": list(entry.task_tags),
        "summary": entry.summary,
        "evidence_ref": entry.evidence_ref,
        "content_sha256": entry.content_sha256,
    }
    if entry.optional_content is not None:
        payload["optional_content"] = entry.optional_content
    return payload


def entry_recall_bytes(entry: RecallEntry) -> int:
    """Return deterministic serialized UTF-8 byte footprint of a recalled entry."""
    return len(canonical_json_bytes(_recall_payload(entry)))


def estimate_tokens(byte_count: int) -> int:
    """Deterministic token budget estimate (ceiling of 4 UTF-8 bytes per token)."""
    if byte_count <= 0:
        return 0
    return max(1, math.ceil(byte_count / 4))


def ranking_key(
    entry: RecallEntry,
    *,
    task_id: str,
    task_tags: Sequence[str] = (),
    version_tag: str = "",
) -> tuple[int, int, int, int, float, str]:
    """Compute the deterministic ranking tuple for a permitted active entry.

    Returns ``(task_match_score, version_match, is_failure_or_conflict_bonus,
    walkthrough_bonus, created_ts, entry_id)``.
    """
    norm_task_id = task_id.strip().lower()
    query_tags = {tag.strip().lower() for tag in task_tags if isinstance(tag, str) and tag.strip()}
    query_tokens = {tok for tok in _TOKEN_SPLIT_RE.split(norm_task_id) if len(tok) >= 2}

    entry_tags = {tag.strip().lower() for tag in entry.task_tags if tag.strip()}
    exact_id_match = 1 if norm_task_id and norm_task_id in entry_tags else 0
    explicit_tag_overlap = len(entry_tags & (query_tags - {norm_task_id}))
    token_overlap = len(entry_tags & (query_tokens - query_tags - {norm_task_id}))
    task_match_score = exact_id_match * 4 + explicit_tag_overlap * 2 + token_overlap

    norm_version = version_tag.strip()
    version_match = 1 if norm_version and entry.version_tag.strip() == norm_version else 0
    is_failure_or_conflict_bonus = 1 if entry.kind in _FAILURE_OR_CONFLICT_KINDS else 0
    walkthrough_bonus = 1 if entry.kind == RecallKind.WALKTHROUGH.value else 0

    return (
        task_match_score,
        version_match,
        is_failure_or_conflict_bonus,
        walkthrough_bonus,
        entry.created_ts,
        entry.entry_id,
    )


@dataclass(frozen=True, slots=True)
class RecallSelection:
    """Bounded, auditable result of a permission-filtered budgeted recall query."""

    selected: tuple[RecallEntry, ...]
    omitted_count: int
    bytes_used: int
    tokens_used: int
    cache_key: str
    per_item_reasons: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "selected": [entry.to_dict() for entry in self.selected],
            "omitted_count": self.omitted_count,
            "bytes_used": self.bytes_used,
            "tokens_used": self.tokens_used,
            "cache_key": self.cache_key,
            "per_item_reasons": dict(self.per_item_reasons),
        }


# ---------------------------------------------------------------- store


class BudgetedRecallStore:
    """Permission-filtered, budget-enforced recall store with immediate cache invalidation."""

    def __init__(self, storage_path: Path | str | None = None) -> None:
        self._storage_path: Path | None = None if storage_path is None else Path(storage_path)
        self._entries: dict[str, RecallEntry] = {}
        self._workspace_opt_in: dict[str, bool] = {}
        self._grant_generations: dict[str, int] = {}
        self._mutation_seq: int = 0
        self._derived_cache: dict[str, RecallSelection] = {}
        self._cache_hits: int = 0
        self._cache_misses: int = 0
        if self._storage_path is not None:
            self._load()

    @property
    def storage_path(self) -> Path | None:
        return self._storage_path

    @property
    def cache_hits(self) -> int:
        return self._cache_hits

    @property
    def cache_misses(self) -> int:
        return self._cache_misses

    @property
    def derived_cache_size(self) -> int:
        return len(self._derived_cache)

    def _invalidate_caches(self) -> None:
        self._mutation_seq += 1
        self._derived_cache.clear()

    def _load(self) -> None:
        assert self._storage_path is not None
        raw = _read_regular_json(self._storage_path)
        if raw is None:
            return
        if raw.get("schema") != RECALL_STORE_SCHEMA:
            raise RecallError(
                "store_schema_mismatch",
                f"expected schema {RECALL_STORE_SCHEMA!r}, got {raw.get('schema')!r}",
            )
        raw_entries = raw.get("entries", [])
        if not isinstance(raw_entries, list):
            raise RecallError("store_corrupt", "entries must be a JSON array")
        self._entries = {}
        for item in raw_entries:
            entry = RecallEntry.from_dict(item)
            self._entries[entry.entry_id] = entry
        raw_opt = raw.get("workspace_opt_in", {})
        if not isinstance(raw_opt, Mapping):
            raise RecallError("store_corrupt", "workspace_opt_in must be a JSON object")
        self._workspace_opt_in = {str(k): bool(v) for k, v in raw_opt.items()}
        raw_gens = raw.get("grant_generations", {})
        if not isinstance(raw_gens, Mapping):
            raise RecallError("store_corrupt", "grant_generations must be a JSON object")
        self._grant_generations = {str(k): int(v) for k, v in raw_gens.items()}
        self._mutation_seq = int(raw.get("mutation_seq", 0))

    def _save(self) -> None:
        if self._storage_path is None:
            return
        payload = {
            "schema": RECALL_STORE_SCHEMA,
            "mutation_seq": self._mutation_seq,
            "workspace_opt_in": dict(sorted(self._workspace_opt_in.items())),
            "grant_generations": dict(sorted(self._grant_generations.items())),
            "entries": [self._entries[eid].to_dict() for eid in sorted(self._entries)],
        }
        _atomic_write_json_0600(self._storage_path, payload)

    def log_digest(self) -> str:
        """Compute canonical SHA-256 digest of the store's entry metadata and lifecycle state."""
        state = {
            "mutation_seq": self._mutation_seq,
            "entries": [
                {
                    "entry_id": entry.entry_id,
                    "workspace_id": entry.workspace_id,
                    "source_id": entry.source_id,
                    "status": entry.status,
                    "superseded_by": entry.superseded_by,
                    "content_sha256": entry.content_sha256,
                    "has_optional": entry.optional_content is not None,
                    "summary_len": len(entry.summary),
                    "audit_receipt_id": entry.audit_receipt_id,
                }
                for _, entry in sorted(self._entries.items())
            ],
        }
        return canonical_sha256(state)

    def set_workspace_opt_in(self, workspace_id: str, opt_in: bool) -> None:
        """Explicitly set workspace recall opt-in (default is ``False``)."""
        if type(opt_in) is not bool:
            raise RecallError("invalid_flag", "opt_in must be a boolean")
        ws = _require_nonempty_str(workspace_id, "workspace_id")
        self._workspace_opt_in[ws] = opt_in
        self._invalidate_caches()
        self._save()

    def is_workspace_opted_in(self, workspace_id: str) -> bool:
        """Return whether ``workspace_id`` has explicitly opted in to recall."""
        ws = _require_nonempty_str(workspace_id, "workspace_id")
        return self._workspace_opt_in.get(ws, False)

    def grant_generation(self, workspace_id: str) -> int:
        """Return current grant generation for ``workspace_id``."""
        ws = _require_nonempty_str(workspace_id, "workspace_id")
        return self._grant_generations.get(ws, 0)

    def bump_grant_generation(self, workspace_id: str) -> int:
        """Increment ``workspace_id`` grant generation and immediately invalidate derived caches."""
        ws = _require_nonempty_str(workspace_id, "workspace_id")
        next_gen = self._grant_generations.get(ws, 0) + 1
        self._grant_generations[ws] = next_gen
        self._invalidate_caches()
        self._save()
        return next_gen

    def add_entry(self, entry: RecallEntry) -> RecallEntry:
        """Insert a new ``RecallEntry`` and invalidate derived caches."""
        if not isinstance(entry, RecallEntry):
            raise RecallError("invalid_entry", "entry must be a RecallEntry")
        if entry.entry_id in self._entries:
            raise RecallError("duplicate_entry_id", f"entry {entry.entry_id!r} already exists")
        self._entries[entry.entry_id] = entry
        self._invalidate_caches()
        self._save()
        return entry

    @property
    def mutation_seq(self) -> int:
        """The store's monotonic mutation counter: the revision of the latest change."""
        return self._mutation_seq

    def active_entries(self, workspace_id: str) -> tuple[RecallEntry, ...]:
        """Active entries of ``workspace_id`` in id order (never another workspace's)."""
        ws = _require_nonempty_str(workspace_id, "workspace_id")
        return tuple(
            entry
            for _, entry in sorted(self._entries.items())
            if entry.workspace_id == ws and entry.status == RecallStatus.ACTIVE.value
        )

    def get_entry(self, entry_id: str) -> RecallEntry | None:
        """Retrieve an entry by ``entry_id`` (for audit/lifecycle inspection)."""
        eid = _require_nonempty_str(entry_id, "entry_id")
        return self._entries.get(eid)

    def supersede(self, old_id: str, new_entry: RecallEntry) -> tuple[RecallEntry, RecallEntry]:
        """Mark ``old_id`` superseded by ``new_entry`` and insert ``new_entry`` atomically."""
        eid = _require_nonempty_str(old_id, "old_id")
        if not isinstance(new_entry, RecallEntry):
            raise RecallError("invalid_entry", "new_entry must be a RecallEntry")
        old_entry = self._entries.get(eid)
        if old_entry is None:
            raise RecallError("entry_not_found", f"entry {eid!r} not found")
        if old_entry.status == RecallStatus.FORGOTTEN.value:
            raise RecallError("entry_forgotten", f"cannot supersede forgotten entry {eid!r}")
        if new_entry.entry_id == eid:
            raise RecallError("invalid_supersede", "new_entry must have a distinct entry_id")
        if new_entry.entry_id in self._entries:
            raise RecallError("duplicate_entry_id", f"entry {new_entry.entry_id!r} already exists")
        if new_entry.workspace_id != old_entry.workspace_id:
            raise RecallError(
                "workspace_mismatch",
                f"superseding entry workspace {new_entry.workspace_id!r} != {old_entry.workspace_id!r}",
            )
        if new_entry.status != RecallStatus.ACTIVE.value:
            raise RecallError("invalid_status", "superseding entry must have status 'active'")

        updated_old = replace(
            old_entry,
            status=RecallStatus.SUPERSEDED.value,
            superseded_by=new_entry.entry_id,
        )
        self._entries[eid] = updated_old
        self._entries[new_entry.entry_id] = new_entry
        self._invalidate_caches()
        self._save()
        return updated_old, new_entry

    def withdraw(self, entry_id: str) -> RecallEntry:
        """Withdraw an entry from future retrieval without pretending erasure."""
        eid = _require_nonempty_str(entry_id, "entry_id")
        existing = self._entries.get(eid)
        if existing is None:
            raise RecallError("entry_not_found", f"entry {eid!r} not found")
        if existing.status == RecallStatus.FORGOTTEN.value:
            raise RecallError("entry_forgotten", f"entry {eid!r} is already forgotten")

        withdrawn = replace(existing, status=RecallStatus.WITHDRAWN.value)
        self._entries[eid] = withdrawn
        self._invalidate_caches()
        self._save()
        return withdrawn

    def forget_optional(self, entry_id: str) -> RecallEntry:
        """Purge ``optional_content``, ``summary`` and every hash of them; keep the id and the forgotten state."""
        eid = _require_nonempty_str(entry_id, "entry_id")
        existing = self._entries.get(eid)
        if existing is None:
            raise RecallError("entry_not_found", f"entry {eid!r} not found")

        forgotten = replace(
            existing,
            summary="",
            optional_content=None,
            task_tags=(),
            content_sha256="",
            audit_receipt_id=_receipt_without_text(existing),
            status=RecallStatus.FORGOTTEN.value,
        )
        self._entries[eid] = forgotten
        self._invalidate_caches()
        self._save()
        return forgotten

    def compute_cache_key(
        self,
        *,
        grant_generation: int,
        workspace_id: str,
        task_id: str,
        permitted_sources: Sequence[str] | set[str] | frozenset[str],
        policy_hash: str,
        max_bytes: int,
        max_tokens: int,
        task_tags: Sequence[str] = (),
        version_tag: str = "",
        recall_opt_in: bool = True,
    ) -> str:
        """Compute deterministic cache key over grants, workspace, task, sources, policy, budget, and log."""
        return canonical_sha256(
            {
                "grant_generation": grant_generation,
                "workspace_id": workspace_id,
                "task_id": task_id,
                "permitted_sources": sorted(permitted_sources),
                "policy_hash": policy_hash,
                "max_bytes": max_bytes,
                "max_tokens": max_tokens,
                "task_tags": sorted(tag.strip().lower() for tag in task_tags if tag.strip()),
                "version_tag": version_tag.strip(),
                "recall_opt_in": recall_opt_in,
                "log_digest": self.log_digest(),
            }
        )

    def _filter_permitted_active(
        self,
        *,
        target_workspace_id: str,
        permitted_sources: frozenset[str],
    ) -> list[RecallEntry]:
        """Stage 1: filter strictly on metadata BEFORE any content reading or ranking."""
        permitted: list[RecallEntry] = []
        for entry in self._entries.values():
            if entry.workspace_id != target_workspace_id:
                continue
            if entry.source_id not in permitted_sources:
                continue
            if entry.status != RecallStatus.ACTIVE.value:
                continue
            permitted.append(entry)
        return permitted

    def select(
        self,
        *,
        workspace_id: str,
        task_id: str,
        permitted_sources: Sequence[str] | set[str] | frozenset[str],
        max_bytes: int,
        max_tokens: int,
        task_tags: Sequence[str] = (),
        version_tag: str = "",
        policy_hash: str = "default",
        grant_generation: int | None = None,
        recall_opt_in: bool | None = None,
        on_entry_read: Callable[[RecallEntry], None] | None = None,
    ) -> RecallSelection:
        """Select permission-filtered recall entries within strict byte and token budgets."""
        ws = _require_nonempty_str(workspace_id, "workspace_id")
        tid = _require_nonempty_str(task_id, "task_id")
        p_hash = _require_nonempty_str(policy_hash, "policy_hash")
        if type(max_bytes) is not int or max_bytes < 0:
            raise RecallError("invalid_budget", "max_bytes must be a non-negative integer")
        if type(max_tokens) is not int or max_tokens < 0:
            raise RecallError("invalid_budget", "max_tokens must be a non-negative integer")
        if grant_generation is not None and (type(grant_generation) is not int or grant_generation < 0):
            raise RecallError("invalid_grant_generation", "grant_generation must be a non-negative integer")
        if recall_opt_in is not None and type(recall_opt_in) is not bool:
            raise RecallError("invalid_flag", "recall_opt_in must be a boolean or None")

        effective_gen = self.grant_generation(ws) if grant_generation is None else grant_generation
        effective_opt_in = self.is_workspace_opted_in(ws) if recall_opt_in is None else recall_opt_in
        sources_set = frozenset(_require_nonempty_str(s, "source_id") for s in permitted_sources)

        cache_key = self.compute_cache_key(
            grant_generation=effective_gen,
            workspace_id=ws,
            task_id=tid,
            permitted_sources=sources_set,
            policy_hash=p_hash,
            max_bytes=max_bytes,
            max_tokens=max_tokens,
            task_tags=task_tags,
            version_tag=version_tag,
            recall_opt_in=effective_opt_in,
        )

        # Explicit opt-out gate: return empty immediately before reading or ranking anything.
        if not effective_opt_in:
            return RecallSelection(
                selected=(),
                omitted_count=0,
                bytes_used=0,
                tokens_used=0,
                cache_key=cache_key,
                per_item_reasons={},
            )

        cached = self._derived_cache.get(cache_key)
        if cached is not None:
            self._cache_hits += 1
            return cached
        self._cache_misses += 1

        # Stage 1: strict metadata-only permission & lifecycle filter BEFORE reading or ranking.
        permitted_entries = self._filter_permitted_active(
            target_workspace_id=ws,
            permitted_sources=sources_set,
        )

        # Stage 2: deterministic ranking ONLY over permitted active entries.
        ranked_with_keys: list[tuple[tuple[int, int, int, int, float, str], RecallEntry]] = []
        for entry in permitted_entries:
            if on_entry_read is not None:
                on_entry_read(entry)
            rk = ranking_key(entry, task_id=tid, task_tags=task_tags, version_tag=version_tag)
            ranked_with_keys.append((rk, entry))

        ranked_with_keys.sort(
            key=lambda pair: (
                -pair[0][0],  # task_match_score desc
                -pair[0][1],  # version_match desc
                -pair[0][2],  # is_failure_or_conflict_bonus desc
                -pair[0][3],  # walkthrough_bonus desc
                -pair[0][4],  # created_ts desc
                pair[0][5],   # entry_id asc tie-break
            )
        )

        # Stage 3: strict byte & token budget packing with per-item reasons.
        selected: list[RecallEntry] = []
        omitted_count = 0
        bytes_used = 0
        tokens_used = 0
        per_item_reasons: dict[str, str] = {}

        for rank_idx, (rk, entry) in enumerate(ranked_with_keys, start=1):
            item_bytes = entry_recall_bytes(entry)
            item_tokens = estimate_tokens(item_bytes)
            over_bytes = bytes_used + item_bytes > max_bytes
            over_tokens = tokens_used + item_tokens > max_tokens
            if over_bytes or over_tokens:
                omitted_count += 1
                limits_hit: list[str] = []
                if over_bytes:
                    limits_hit.append("max_bytes")
                if over_tokens:
                    limits_hit.append("max_tokens")
                per_item_reasons[entry.entry_id] = (
                    f"omitted:budget_exceeded({'+'.join(limits_hit)}),"
                    f"rank={rank_idx},score={rk[0]},bytes={item_bytes},tokens={item_tokens},kind={entry.kind}"
                )
                continue

            selected.append(entry)
            bytes_used += item_bytes
            tokens_used += item_tokens
            per_item_reasons[entry.entry_id] = (
                f"selected:rank={rank_idx},score={rk[0]},version_match={rk[1]},"
                f"failure_or_conflict={rk[2]},walkthrough={rk[3]},"
                f"bytes={item_bytes},tokens={item_tokens},kind={entry.kind}"
            )

        selection = RecallSelection(
            selected=tuple(selected),
            omitted_count=omitted_count,
            bytes_used=bytes_used,
            tokens_used=tokens_used,
            cache_key=cache_key,
            per_item_reasons=per_item_reasons,
        )
        self._derived_cache[cache_key] = selection
        return selection
