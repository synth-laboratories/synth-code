"""Host-agnostic SurfaceGraph core, Scene presets, and durable 0o600 store.

Provides the single daemon-owned source of truth uniting Rex floating layers /
splits / detached blocks, Mac Pill visual popup panels, embedded Rune apps, and
plain TUI fallback cards under one typed graph with:
- closed enums and immutable (frozen) records,
- atomic ``0o600`` JSON persistence guarded by ``fcntl.flock`` and symlink refusal,
- strict live-surface cap enforcement (``SIDE_PANELS_LIVE_MAX``),
- non-focus-stealing / typing-aware interruption scheduling (``BADGE_IF_TYPING``),
- unilateral trust-promotion refusal (``TrustPromotionForbiddenError``),
- exact target SHA-256 invalidation cascading across dependent surfaces,
- named ``SceneSpec`` apply and owned-only rollback, and
- layered secret redaction on titles, summaries, diagnostics, and payloads.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import threading
import urllib.parse
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final
from uuid import uuid4

from .cells import sanitize_text
from .limits import LIMITS
from .limits_python import LIMITS as PY_LIMITS
from .panel_pill import PillMalformed, PillPlace, place_from, place_json
from .redact import redact as redact_secrets
from .rex_layers import Bounds, RexLayerError

__all__ = [
    "DEFAULT_MAX_LIVE_SURFACES",
    "SIDE_PANELS_LIVE_MAX",
    "SURFACE_GRAPH_SCHEMA",
    "ActorKind",
    "FocusPolicy",
    "SceneApplyResult",
    "SceneNotFoundError",
    "SceneRollbackResult",
    "SceneSpec",
    "SceneSurfacePlacement",
    "SurfaceAlreadyExistsError",
    "SurfaceEvidence",
    "SurfaceGraphError",
    "SurfaceGraphStore",
    "SurfaceIntent",
    "SurfaceKind",
    "SurfaceLimitExceededError",
    "SurfaceNotFoundError",
    "SurfaceRecord",
    "SurfaceRole",
    "SurfaceStorageError",
    "SurfaceValidationError",
    "SurfaceVisibility",
    "TargetDigest",
    "TrustPromotionForbiddenError",
    "TrustState",
    "compute_file_sha256",
]

SURFACE_GRAPH_SCHEMA: Final[str] = "synth.surface-graph.v1"
# Mirrors `engine_core::limits::SIDE_PANELS_LIVE_MAX`.
SIDE_PANELS_LIVE_MAX: Final[int] = int("4")
DEFAULT_MAX_LIVE_SURFACES: Final[int] = SIDE_PANELS_LIVE_MAX

_MAX_STORE_BYTES: Final[int] = LIMITS.image_attachment_bytes_max
_MAX_RETIRED_RECORDS: Final[int] = PY_LIMITS.surface_retired_records
_MAX_ID_CHARS: Final[int] = LIMITS.plugin_host_identity_chars_max
_MAX_TITLE_CHARS: Final[int] = LIMITS.rex_pick_choice_chars_max
_MAX_SUMMARY_CHARS: Final[int] = LIMITS.feedback_message_bytes_max
_SHORT_SHA_CHARS: Final[int] = LIMITS.approval_hash_chars_shown
_MAX_DIAGNOSTICS: Final[int] = LIMITS.paste_message_parts_max
_MAX_TARGETS: Final[int] = LIMITS.paste_message_parts_max

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_EPHEMERAL_POSITION_ID_RE = re.compile(
    r"^(?:\d+|row[:#_-]?\d+|\(\s*\d+\s*,\s*\d+\s*\)|\d+\s*,\s*\d+|x=\d+[,;]y=\d+)$",
    re.IGNORECASE,
)


class SurfaceKind(StrEnum):
    """Rendering/backing runtime kind of a surface."""

    GLYPH = "glyph"
    LOCAL_APP = "local_app"
    RUNE_APP = "rune_app"
    TERMINAL = "terminal"


class SurfaceVisibility(StrEnum):
    """Lifecycle visibility state of a surface."""

    VISIBLE = "visible"
    HIDDEN_WARM = "hidden_warm"
    MINIMIZED = "minimized"
    RETIRED = "retired"


class SurfaceRole(StrEnum):
    """Semantic role determining how host adapters place and project a surface."""

    POPUP = "popup"
    INSPECTOR = "inspector"
    COMPANION = "companion"
    WORKSPACE_PANE = "workspace_pane"
    BACKGROUND_JOB = "background_job"


class FocusPolicy(StrEnum):
    """Focus and interruption policy when showing or updating a surface."""

    NEVER_STEAL = "never_steal"
    REQUEST = "request"
    BADGE_IF_TYPING = "badge_if_typing"


class TrustState(StrEnum):
    """Closed verification/approval state separating compilation from truth and approval."""

    COMPILED_ONLY = "compiled_only"
    SEMANTICALLY_VERIFIED = "semantically_verified"
    PROVISIONAL_UNDERSTANDING = "provisional_understanding"
    TIMED_CREDIT = "timed_credit"
    HUMAN_APPROVED = "human_approved"


class ActorKind(StrEnum):
    """Caller identity category used to enforce trust-promotion guardrails."""

    AGENT = "agent"
    LUA_HOOK = "lua_hook"
    VERIFIER = "verifier"
    HUMAN = "human"
    SYSTEM = "system"


_PRIVILEGED_TRUST_STATES: Final[frozenset[TrustState]] = frozenset(
    {TrustState.SEMANTICALLY_VERIFIED, TrustState.HUMAN_APPROVED}
)


# ---------------------------------------------------------------------------
# Typed Error Hierarchy
# ---------------------------------------------------------------------------


class SurfaceGraphError(RuntimeError):
    """Base typed error for SurfaceGraph operations."""

    def __init__(self, code: str, stage: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.stage = stage
        self.detail = detail

    def payload(self) -> dict[str, Any]:
        return {
            "service": "surface_graph",
            "stage": self.stage,
            "code": self.code,
            "detail": self.detail,
        }


class SurfaceValidationError(SurfaceGraphError, ValueError):
    """Raised when surface fields, digests, intents, or scene specs are invalid."""


class SurfaceStorageError(SurfaceGraphError):
    """Raised when atomic 0o600 persistence encounters corruption or symlink refusal."""


class SurfaceNotFoundError(SurfaceGraphError):
    """Raised when a requested surface_id does not exist in the store."""

    def __init__(self, surface_id: str) -> None:
        self.surface_id = surface_id
        super().__init__(
            "surface_not_found",
            "store",
            f"Surface {surface_id!r} was not found.",
        )

    def payload(self) -> dict[str, Any]:
        body = super().payload()
        body["surface_id"] = self.surface_id
        return body


class SurfaceAlreadyExistsError(SurfaceGraphError):
    """Raised when attempting to register a duplicate live surface_id."""

    def __init__(self, surface_id: str) -> None:
        self.surface_id = surface_id
        super().__init__(
            "surface_already_exists",
            "register",
            f"Live surface {surface_id!r} is already registered.",
        )

    def payload(self) -> dict[str, Any]:
        body = super().payload()
        body["surface_id"] = self.surface_id
        return body


class SurfaceLimitExceededError(SurfaceGraphError):
    """Raised when registering another live surface would exceed max_live_surfaces."""

    def __init__(
        self,
        *,
        surface_id: str,
        current_live: int,
        max_live_surfaces: int,
    ) -> None:
        self.surface_id = surface_id
        self.current_live = current_live
        self.max_live_surfaces = max_live_surfaces
        super().__init__(
            "surface_limit_exceeded",
            "policy",
            f"Cannot register surface {surface_id!r}: live surface cap "
            f"({current_live}/{max_live_surfaces}) reached.",
        )

    def payload(self) -> dict[str, Any]:
        body = super().payload()
        body["surface_id"] = self.surface_id
        body["current_live"] = self.current_live
        body["max_live_surfaces"] = self.max_live_surfaces
        return body


class TrustPromotionForbiddenError(SurfaceGraphError):
    """Raised when an unauthorized actor attempts to promote a surface's TrustState."""

    def __init__(
        self,
        *,
        actor_kind: ActorKind | str,
        current_trust: TrustState | None,
        requested_trust: TrustState,
        reason: str,
    ) -> None:
        self.actor_kind = str(actor_kind)
        self.current_trust = current_trust
        self.requested_trust = requested_trust
        self.reason = reason
        super().__init__(
            "trust_promotion_forbidden",
            "trust_policy",
            f"Actor {self.actor_kind!r} cannot set trust_state={requested_trust.value!r}: {reason}",
        )

    def payload(self) -> dict[str, Any]:
        body = super().payload()
        body["actor_kind"] = self.actor_kind
        body["current_trust"] = self.current_trust.value if self.current_trust is not None else None
        body["requested_trust"] = self.requested_trust.value
        body["reason"] = self.reason
        return body


class SceneNotFoundError(SurfaceGraphError):
    """Raised when rolling back a scene that has no active checkpoint."""

    def __init__(self, scene_name: str) -> None:
        self.scene_name = scene_name
        super().__init__(
            "scene_not_found",
            "scene",
            f"No active scene checkpoint found for {scene_name!r}.",
        )

    def payload(self) -> dict[str, Any]:
        body = super().payload()
        body["scene_name"] = self.scene_name
        return body


# ---------------------------------------------------------------------------
# Validation, Redaction & Immutability Helpers
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _strip_control_chars(value: str) -> str:
    return _CONTROL_CHAR_RE.sub("", value)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value)


def _normalize_enum(value: object, enum_cls: type[StrEnum], field_name: str) -> Any:
    if isinstance(value, enum_cls):
        return value
    if type(value) is str:
        try:
            return enum_cls(value)
        except ValueError:
            pass
    valid = [member.value for member in enum_cls]
    raise SurfaceValidationError(
        f"invalid_{field_name}",
        "validation",
        f"{field_name} must be one of {valid} (got {value!r}).",
    )


def _validate_semantic_id(
    value: object,
    field_name: str,
    *,
    reject_ephemeral_position: bool = True,
    max_chars: int = _MAX_ID_CHARS,
) -> str:
    if type(value) is not str:
        raise SurfaceValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must be a non-empty string (got {type(value).__name__}).",
        )
    if not value or any(ch.isspace() for ch in value) or _has_control_chars(value):
        raise SurfaceValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must be non-empty without whitespace or control characters.",
        )
    if len(value) > max_chars:
        raise SurfaceValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} exceeds {max_chars} characters.",
        )
    if reject_ephemeral_position and _EPHEMERAL_POSITION_ID_RE.fullmatch(value):
        raise SurfaceValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must be a stable semantic identifier, not a row number or coordinate.",
        )
    return value


def _validate_target_path(value: object, field_name: str = "target.path") -> str:
    if type(value) is not str:
        raise SurfaceValidationError(
            "invalid_target_path",
            "validation",
            f"{field_name} must be a non-empty path string.",
        )
    cleaned = value.strip()
    if not cleaned or "\x00" in cleaned or _has_control_chars(cleaned):
        raise SurfaceValidationError(
            "invalid_target_path",
            "validation",
            f"{field_name} must be non-empty without NUL or control characters.",
        )
    return cleaned


def _validate_sha256(value: object, field_name: str = "sha256") -> str:
    if type(value) is not str or not _SHA256_HEX_RE.fullmatch(value):
        raise SurfaceValidationError(
            "invalid_sha256",
            "validation",
            f"{field_name} must be a 64-character lowercase hexadecimal SHA-256 digest.",
        )
    return value


def compute_file_sha256(path: str | Path) -> str:
    """Compute lowercase SHA-256 hex digest for a local file."""
    file_path = Path(path)
    hasher = hashlib.sha256()
    with file_path.open("rb") as stream:
        while chunk := stream.read(LIMITS.blob_read_page_bytes):
            hasher.update(chunk)
    return hasher.hexdigest()


def _redact_text(
    value: object,
    field_name: str,
    *,
    allow_empty: bool = False,
    max_chars: int = _MAX_SUMMARY_CHARS,
) -> tuple[str, tuple[str, ...]]:
    if type(value) is not str:
        raise SurfaceValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must be a string (got {type(value).__name__}).",
        )
    cleaned = _strip_control_chars(sanitize_text(value)).strip()
    redacted, kinds = redact_secrets(cleaned)
    if not allow_empty and not redacted:
        raise SurfaceValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must not be empty.",
        )
    if len(redacted) > max_chars:
        redacted = redacted[:max_chars]
    return redacted, tuple(kind.value for kind in kinds)


def _redact_json_value(value: Any, found_kinds: list[str]) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise SurfaceValidationError(
                "invalid_payload",
                "validation",
                "Payload numbers must be finite JSON values.",
            )
        return value
    if isinstance(value, str):
        cleaned = _strip_control_chars(sanitize_text(value))
        redacted, kinds = redact_secrets(cleaned)
        for kind in kinds:
            if kind.value not in found_kinds:
                found_kinds.append(kind.value)
        return redacted
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for raw_key, raw_val in value.items():
            if type(raw_key) is not str or _has_control_chars(raw_key):
                raise SurfaceValidationError(
                    "invalid_payload",
                    "validation",
                    "Payload mapping keys must be strings without control characters.",
                )
            key_redacted, key_kinds = redact_secrets(sanitize_text(raw_key))
            for kind in key_kinds:
                if kind.value not in found_kinds:
                    found_kinds.append(kind.value)
            out[key_redacted] = _redact_json_value(raw_val, found_kinds)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact_json_value(item, found_kinds) for item in value]
    raise SurfaceValidationError(
        "invalid_payload",
        "validation",
        f"Unsupported payload value type: {type(value).__name__}.",
    )


def _freeze_json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze_json_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json_value(item) for item in value)
    return value


def _thaw_json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _thaw_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw_json_value(item) for item in value]
    return value


def _validate_command(command: object) -> tuple[str, ...]:
    if command is None:
        return ()
    if isinstance(command, (str, bytes)) or not isinstance(command, Sequence):
        raise SurfaceValidationError(
            "invalid_command",
            "validation",
            "command must be a sequence of argv strings.",
        )
    argv: list[str] = []
    for idx, token in enumerate(command):
        if type(token) is not str or not token or "\x00" in token:
            raise SurfaceValidationError(
                "invalid_command",
                "validation",
                f"command[{idx}] must be a non-empty string without NUL bytes.",
            )
        argv.append(token)
    return tuple(argv)


def _validate_local_url(url: object) -> str | None:
    if url is None:
        return None
    if type(url) is not str or not url.strip() or _has_control_chars(url):
        raise SurfaceValidationError(
            "invalid_local_url",
            "validation",
            "local_url must be a non-empty string without control characters.",
        )
    cleaned = url.strip()
    try:
        parsed = urllib.parse.urlsplit(cleaned)
        port = parsed.port
    except ValueError as exc:
        raise SurfaceValidationError(
            "invalid_local_url",
            "validation",
            f"local_url is malformed: {exc}",
        ) from exc
    host = (parsed.hostname or "").lower()
    allowed_scheme_host = (
        (parsed.scheme == "http" and host in {"127.0.0.1", "localhost", "::1"})
        or (parsed.scheme == "https" and host == "127.0.0.1")
    )
    if (
        not allowed_scheme_host
        or port is None
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise SurfaceValidationError(
            "invalid_local_url",
            "validation",
            "local_url must bind strictly to loopback (127.0.0.1 / localhost / [::1]).",
        )
    return cleaned


def _merge_redacted_kinds(*groups: Sequence[str]) -> tuple[str, ...]:
    seen: list[str] = []
    for group in groups:
        for item in group:
            if item not in seen:
                seen.append(item)
    return tuple(seen)


# ---------------------------------------------------------------------------
# Frozen Domain Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TargetDigest:
    """Exact SHA-256 digest binding a surface or approval to a specific target file."""

    path: str
    sha256: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", _validate_target_path(self.path))
        object.__setattr__(self, "sha256", _validate_sha256(self.sha256))

    @property
    def short_sha256(self) -> str:
        return self.sha256[:_SHORT_SHA_CHARS]

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "sha256": self.sha256}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> TargetDigest:
        if not isinstance(raw, Mapping):
            raise SurfaceValidationError(
                "invalid_target_digest", "validation", "TargetDigest must be a mapping."
            )
        required = {"path", "sha256"}
        extra = set(raw.keys()) - required
        missing = required - set(raw.keys())
        if missing or extra:
            raise SurfaceValidationError(
                "invalid_target_digest",
                "validation",
                f"TargetDigest requires exact keys 'path' and 'sha256' (got {sorted(raw.keys())}).",
            )
        return cls(path=raw["path"], sha256=raw["sha256"])


def _normalize_target_digests(
    targets: Sequence[TargetDigest | Mapping[str, Any]] | Mapping[str, str] | None,
) -> tuple[TargetDigest, ...]:
    if targets is None:
        return ()
    items: list[TargetDigest] = []
    if isinstance(targets, Mapping):
        for path, digest in sorted(targets.items()):
            items.append(TargetDigest(path=path, sha256=digest))
    elif isinstance(targets, Sequence) and not isinstance(targets, (str, bytes, bytearray)):
        for entry in targets:
            if isinstance(entry, TargetDigest):
                items.append(entry)
            elif isinstance(entry, Mapping):
                items.append(TargetDigest.from_dict(entry))
            else:
                raise SurfaceValidationError(
                    "invalid_target_digest",
                    "validation",
                    f"Unsupported target digest type: {type(entry).__name__}.",
                )
    else:
        raise SurfaceValidationError(
            "invalid_target_digest",
            "validation",
            "targets must be a sequence of TargetDigest or mapping of path -> sha256.",
        )
    if len(items) > _MAX_TARGETS:
        raise SurfaceValidationError(
            "too_many_targets",
            "validation",
            f"targets exceeds maximum of {_MAX_TARGETS} entries.",
        )
    seen_paths: set[str] = set()
    for item in items:
        if item.path in seen_paths:
            raise SurfaceValidationError(
                "duplicate_target_path",
                "validation",
                f"Duplicate target path in digests: {item.path!r}.",
            )
        seen_paths.add(item.path)
    return tuple(items)


@dataclass(frozen=True, slots=True)
class SurfaceEvidence:
    """Immutable evidence provenance binding a surface to a run, cursor, and target digests."""

    run_id: str
    cursor: str | None = None
    targets: tuple[TargetDigest, ...] = ()
    source_label: str = ""

    def __post_init__(self) -> None:
        clean_run = _validate_semantic_id(
            self.run_id, "evidence.run_id", reject_ephemeral_position=False
        )
        clean_cursor: str | None = None
        if self.cursor is not None:
            clean_cursor = _validate_semantic_id(
                self.cursor, "evidence.cursor", reject_ephemeral_position=False
            )
        clean_targets = _normalize_target_digests(self.targets)
        clean_label, _ = _redact_text(
            self.source_label,
            "evidence.source_label",
            allow_empty=True,
            max_chars=_MAX_TITLE_CHARS,
        )
        object.__setattr__(self, "run_id", clean_run)
        object.__setattr__(self, "cursor", clean_cursor)
        object.__setattr__(self, "targets", clean_targets)
        object.__setattr__(self, "source_label", clean_label)

    def targets_by_path(self) -> dict[str, str]:
        return {item.path: item.sha256 for item in self.targets}

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "cursor": self.cursor,
            "targets": [item.to_dict() for item in self.targets],
            "source_label": self.source_label,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SurfaceEvidence:
        if not isinstance(raw, Mapping):
            raise SurfaceValidationError(
                "invalid_evidence", "validation", "SurfaceEvidence must be a mapping."
            )
        allowed = {"run_id", "cursor", "targets", "source_label"}
        extra = set(raw.keys()) - allowed
        if extra:
            raise SurfaceValidationError(
                "invalid_evidence",
                "validation",
                f"SurfaceEvidence received unknown fields: {sorted(extra)}.",
            )
        if "run_id" not in raw:
            raise SurfaceValidationError(
                "invalid_evidence", "validation", "SurfaceEvidence requires 'run_id'."
            )
        return cls(
            run_id=raw["run_id"],
            cursor=raw.get("cursor"),
            targets=_normalize_target_digests(raw.get("targets", ())),
            source_label=raw.get("source_label", ""),
        )


@dataclass(frozen=True, slots=True)
class SurfaceIntent:
    """Host-agnostic placement, visibility, and focus intent for a surface."""

    visibility: SurfaceVisibility
    role: SurfaceRole
    anchor: str = "beside_pill"
    focus_policy: FocusPolicy = FocusPolicy.NEVER_STEAL
    bounds: Bounds | None = None
    pinned: bool = False
    z_order: int = 0

    def __post_init__(self) -> None:
        clean_vis = _normalize_enum(self.visibility, SurfaceVisibility, "visibility")
        clean_role = _normalize_enum(self.role, SurfaceRole, "role")
        clean_anchor = _validate_semantic_id(
            self.anchor, "anchor", reject_ephemeral_position=False
        )
        clean_focus = _normalize_enum(self.focus_policy, FocusPolicy, "focus_policy")
        clean_bounds: Bounds | None = None
        if self.bounds is not None:
            try:
                clean_bounds = Bounds.from_any(self.bounds)
            except RexLayerError as exc:
                raise SurfaceValidationError(exc.code, "validation", exc.detail) from exc
        if type(self.pinned) is not bool:
            raise SurfaceValidationError(
                "invalid_pinned", "validation", "pinned must be a boolean."
            )
        if type(self.z_order) is not int:
            raise SurfaceValidationError(
                "invalid_z_order", "validation", "z_order must be an integer."
            )
        object.__setattr__(self, "visibility", clean_vis)
        object.__setattr__(self, "role", clean_role)
        object.__setattr__(self, "anchor", clean_anchor)
        object.__setattr__(self, "focus_policy", clean_focus)
        object.__setattr__(self, "bounds", clean_bounds)

    def to_dict(self) -> dict[str, Any]:
        return {
            "visibility": self.visibility.value,
            "role": self.role.value,
            "anchor": self.anchor,
            "focus_policy": self.focus_policy.value,
            "bounds": self.bounds.to_list() if self.bounds is not None else None,
            "pinned": self.pinned,
            "z_order": self.z_order,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SurfaceIntent:
        if not isinstance(raw, Mapping):
            raise SurfaceValidationError(
                "invalid_intent", "validation", "SurfaceIntent must be a mapping."
            )
        allowed = {"visibility", "role", "anchor", "focus_policy", "bounds", "pinned", "z_order"}
        extra = set(raw.keys()) - allowed
        if extra:
            raise SurfaceValidationError(
                "invalid_intent",
                "validation",
                f"SurfaceIntent received unknown fields: {sorted(extra)}.",
            )
        if "visibility" not in raw or "role" not in raw:
            raise SurfaceValidationError(
                "invalid_intent",
                "validation",
                "SurfaceIntent requires 'visibility' and 'role'.",
            )
        return cls(
            visibility=raw["visibility"],
            role=raw["role"],
            anchor=raw.get("anchor", "beside_pill"),
            focus_policy=raw.get("focus_policy", FocusPolicy.NEVER_STEAL),
            bounds=raw.get("bounds"),
            pinned=raw.get("pinned", False),
            z_order=raw.get("z_order", 0),
        )


def _saved_place(raw: object) -> PillPlace:
    """A place that cannot be read is the row in the window. It must not make the whole graph unreadable."""
    try:
        return place_from(raw)
    except PillMalformed:
        return None


@dataclass(frozen=True, slots=True)
class SurfaceRecord:
    """Canonical immutable record for a surface in the daemon SurfaceGraph."""

    surface_id: str
    title: str
    kind: SurfaceKind
    owner_role: str
    intent: SurfaceIntent
    trust_state: TrustState = TrustState.COMPILED_ONLY
    evidence: SurfaceEvidence | None = None
    summary: str = ""
    diagnostics: tuple[str, ...] = ()
    # __post_init__ freezes each value. Python 3.11 rejects an unhashable proxy as a default.
    payload: Mapping[str, Any] = field(default_factory=dict)
    command: tuple[str, ...] = ()
    local_url: str | None = None
    stale: bool = False
    invalidated_reason: str | None = None
    badged: bool = False
    badge_reason: str | None = None
    active_host: str | None = None
    approved_targets: tuple[TargetDigest, ...] = ()
    redacted_kinds: tuple[str, ...] = ()
    version: int = 1
    created_at: str = ""
    updated_at: str = ""
    # Where the person put the panel's pill. Only their own action sets it: no payload and no scene can.
    pill_place: PillPlace = None

    def __post_init__(self) -> None:
        clean_id = _validate_semantic_id(self.surface_id, "surface_id")
        clean_title, title_kinds = _redact_text(
            self.title, "title", allow_empty=False, max_chars=_MAX_TITLE_CHARS
        )
        clean_kind = _normalize_enum(self.kind, SurfaceKind, "kind")
        clean_owner = _validate_semantic_id(
            self.owner_role, "owner_role", reject_ephemeral_position=False
        )
        if isinstance(self.intent, SurfaceIntent):
            clean_intent = self.intent
        elif isinstance(self.intent, Mapping):
            clean_intent = SurfaceIntent.from_dict(self.intent)
        else:
            raise SurfaceValidationError(
                "invalid_intent", "validation", "intent must be a SurfaceIntent."
            )
        clean_trust = _normalize_enum(self.trust_state, TrustState, "trust_state")
        if self.evidence is None:
            clean_evidence: SurfaceEvidence | None = None
            evidence_kinds: tuple[str, ...] = ()
        elif isinstance(self.evidence, SurfaceEvidence):
            clean_evidence = self.evidence
            _, evidence_kinds = _redact_text(
                self.evidence.source_label,
                "evidence.source_label",
                allow_empty=True,
                max_chars=_MAX_TITLE_CHARS,
            )
        elif isinstance(self.evidence, Mapping):
            clean_evidence = SurfaceEvidence.from_dict(self.evidence)
            _, evidence_kinds = _redact_text(
                clean_evidence.source_label,
                "evidence.source_label",
                allow_empty=True,
                max_chars=_MAX_TITLE_CHARS,
            )
        else:
            raise SurfaceValidationError(
                "invalid_evidence", "validation", "evidence must be a SurfaceEvidence or None."
            )
        clean_summary, summary_kinds = _redact_text(
            self.summary, "summary", allow_empty=True, max_chars=_MAX_SUMMARY_CHARS
        )
        if isinstance(self.diagnostics, (str, bytes)) or not isinstance(self.diagnostics, Sequence):
            raise SurfaceValidationError(
                "invalid_diagnostics", "validation", "diagnostics must be a sequence of strings."
            )
        if len(self.diagnostics) > _MAX_DIAGNOSTICS:
            raise SurfaceValidationError(
                "invalid_diagnostics",
                "validation",
                f"diagnostics exceeds {_MAX_DIAGNOSTICS} entries.",
            )
        clean_diags: list[str] = []
        diag_kinds: list[str] = []
        for idx, diag in enumerate(self.diagnostics):
            redacted_diag, kinds = _redact_text(
                diag, f"diagnostics[{idx}]", allow_empty=False, max_chars=_MAX_SUMMARY_CHARS
            )
            clean_diags.append(redacted_diag)
            diag_kinds.extend(kinds)

        if not isinstance(self.payload, Mapping):
            raise SurfaceValidationError(
                "invalid_payload", "validation", "payload must be a mapping."
            )
        payload_kinds: list[str] = []
        redacted_payload = _redact_json_value(dict(self.payload), payload_kinds)
        frozen_payload = _freeze_json_value(redacted_payload)

        clean_command = _validate_command(self.command)
        clean_url = _validate_local_url(self.local_url)
        if type(self.stale) is not bool:
            raise SurfaceValidationError("invalid_stale", "validation", "stale must be a boolean.")
        clean_inv_reason: str | None = None
        inv_kinds: tuple[str, ...] = ()
        if self.invalidated_reason is not None:
            clean_inv_reason, inv_kinds = _redact_text(
                self.invalidated_reason,
                "invalidated_reason",
                allow_empty=False,
                max_chars=_MAX_SUMMARY_CHARS,
            )
        if type(self.badged) is not bool:
            raise SurfaceValidationError(
                "invalid_badged", "validation", "badged must be a boolean."
            )
        clean_badge_reason: str | None = None
        if self.badge_reason is not None:
            clean_badge_reason, _ = _redact_text(
                self.badge_reason,
                "badge_reason",
                allow_empty=False,
                max_chars=_MAX_TITLE_CHARS,
            )
        clean_host: str | None = None
        if self.active_host is not None:
            clean_host = _validate_semantic_id(
                self.active_host, "active_host", reject_ephemeral_position=False
            )
        clean_approved = _normalize_target_digests(self.approved_targets)
        if type(self.version) is not int or self.version < 1:
            raise SurfaceValidationError(
                "invalid_version", "validation", "version must be a positive integer."
            )
        now = _utc_now()
        created = self.created_at if isinstance(self.created_at, str) and self.created_at else now
        updated = self.updated_at if isinstance(self.updated_at, str) and self.updated_at else created

        merged_kinds = _merge_redacted_kinds(
            self.redacted_kinds,
            title_kinds,
            evidence_kinds,
            summary_kinds,
            diag_kinds,
            payload_kinds,
            inv_kinds,
        )

        object.__setattr__(self, "surface_id", clean_id)
        object.__setattr__(self, "title", clean_title)
        object.__setattr__(self, "kind", clean_kind)
        object.__setattr__(self, "owner_role", clean_owner)
        object.__setattr__(self, "intent", clean_intent)
        object.__setattr__(self, "trust_state", clean_trust)
        object.__setattr__(self, "evidence", clean_evidence)
        object.__setattr__(self, "summary", clean_summary)
        object.__setattr__(self, "diagnostics", tuple(clean_diags))
        object.__setattr__(self, "payload", frozen_payload)
        object.__setattr__(self, "command", clean_command)
        object.__setattr__(self, "local_url", clean_url)
        object.__setattr__(self, "invalidated_reason", clean_inv_reason)
        object.__setattr__(self, "badge_reason", clean_badge_reason)
        object.__setattr__(self, "active_host", clean_host)
        object.__setattr__(self, "approved_targets", clean_approved)
        object.__setattr__(self, "redacted_kinds", merged_kinds)
        object.__setattr__(self, "created_at", created)
        object.__setattr__(self, "updated_at", updated)

    @property
    def is_live(self) -> bool:
        return self.intent.visibility is not SurfaceVisibility.RETIRED

    def to_dict(self) -> dict[str, Any]:
        return {
            "surface_id": self.surface_id,
            "title": self.title,
            "kind": self.kind.value,
            "owner_role": self.owner_role,
            "intent": self.intent.to_dict(),
            "trust_state": self.trust_state.value,
            "evidence": self.evidence.to_dict() if self.evidence is not None else None,
            "summary": self.summary,
            "diagnostics": list(self.diagnostics),
            "payload": _thaw_json_value(self.payload),
            "command": list(self.command),
            "local_url": self.local_url,
            "stale": self.stale,
            "invalidated_reason": self.invalidated_reason,
            "badged": self.badged,
            "badge_reason": self.badge_reason,
            "active_host": self.active_host,
            "approved_targets": [item.to_dict() for item in self.approved_targets],
            "redacted_kinds": list(self.redacted_kinds),
            "version": self.version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            # A client older than 0.0.8 reads past it, and puts the pill's panel among the hidden ones.
            **({} if self.pill_place is None else {"pill_place": place_json(self.pill_place)}),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SurfaceRecord:
        if not isinstance(raw, Mapping):
            raise SurfaceValidationError(
                "invalid_surface", "validation", "SurfaceRecord must be a mapping."
            )
        raw_diags = raw.get("diagnostics", ())
        if isinstance(raw_diags, (str, bytes)) or not isinstance(raw_diags, Sequence):
            raise SurfaceValidationError(
                "invalid_diagnostics", "validation", "diagnostics must be a sequence of strings."
            )
        raw_cmd = raw.get("command", ())
        if isinstance(raw_cmd, (str, bytes)) or not isinstance(raw_cmd, Sequence):
            raise SurfaceValidationError(
                "invalid_command", "validation", "command must be a sequence of argv strings."
            )
        raw_redacted = raw.get("redacted_kinds", ())
        if isinstance(raw_redacted, (str, bytes)) or not isinstance(raw_redacted, Sequence):
            raise SurfaceValidationError(
                "invalid_redacted_kinds",
                "validation",
                "redacted_kinds must be a sequence of strings.",
            )
        return cls(
            surface_id=raw["surface_id"],
            title=raw["title"],
            kind=raw["kind"],
            owner_role=raw["owner_role"],
            intent=SurfaceIntent.from_dict(raw["intent"]),
            trust_state=raw.get("trust_state", TrustState.COMPILED_ONLY),
            evidence=(
                SurfaceEvidence.from_dict(raw["evidence"])
                if raw.get("evidence") is not None
                else None
            ),
            summary=raw.get("summary", ""),
            diagnostics=tuple(raw_diags),
            payload=raw.get("payload", {}),
            command=tuple(raw_cmd),
            local_url=raw.get("local_url"),
            stale=raw.get("stale", False),
            invalidated_reason=raw.get("invalidated_reason"),
            badged=raw.get("badged", False),
            badge_reason=raw.get("badge_reason"),
            active_host=raw.get("active_host"),
            approved_targets=_normalize_target_digests(raw.get("approved_targets", ())),
            redacted_kinds=tuple(raw_redacted),
            version=raw.get("version", 1),
            created_at=raw.get("created_at", ""),
            updated_at=raw.get("updated_at", ""),
            pill_place=_saved_place(raw.get("pill_place")),
        )


@dataclass(frozen=True, slots=True)
class SceneSurfacePlacement:
    """Optional placement override for a surface shown by a ``SceneSpec``."""

    surface_id: str
    role: SurfaceRole | None = None
    anchor: str | None = None
    focus_policy: FocusPolicy | None = None
    bounds: Bounds | None = None
    pinned: bool | None = None
    z_order: int | None = None

    def __post_init__(self) -> None:
        clean_id = _validate_semantic_id(self.surface_id, "scene.surface_id")
        clean_role = (
            _normalize_enum(self.role, SurfaceRole, "role") if self.role is not None else None
        )
        clean_anchor = (
            _validate_semantic_id(self.anchor, "anchor", reject_ephemeral_position=False)
            if self.anchor is not None
            else None
        )
        clean_focus = (
            _normalize_enum(self.focus_policy, FocusPolicy, "focus_policy")
            if self.focus_policy is not None
            else None
        )
        clean_bounds: Bounds | None = None
        if self.bounds is not None:
            try:
                clean_bounds = Bounds.from_any(self.bounds)
            except RexLayerError as exc:
                raise SurfaceValidationError(exc.code, "validation", exc.detail) from exc
        if self.pinned is not None and type(self.pinned) is not bool:
            raise SurfaceValidationError(
                "invalid_pinned", "validation", "pinned must be a boolean or None."
            )
        if self.z_order is not None and type(self.z_order) is not int:
            raise SurfaceValidationError(
                "invalid_z_order", "validation", "z_order must be an integer or None."
            )
        object.__setattr__(self, "surface_id", clean_id)
        object.__setattr__(self, "role", clean_role)
        object.__setattr__(self, "anchor", clean_anchor)
        object.__setattr__(self, "focus_policy", clean_focus)
        object.__setattr__(self, "bounds", clean_bounds)

    def to_dict(self) -> dict[str, Any]:
        return {
            "surface_id": self.surface_id,
            "role": self.role.value if self.role is not None else None,
            "anchor": self.anchor,
            "focus_policy": self.focus_policy.value if self.focus_policy is not None else None,
            "bounds": self.bounds.to_list() if self.bounds is not None else None,
            "pinned": self.pinned,
            "z_order": self.z_order,
        }


@dataclass(frozen=True, slots=True)
class SceneSpec:
    """Named layout preset selecting visible and warm-hidden surfaces with owned-only rollback."""

    name: str
    show: tuple[str | SceneSurfacePlacement, ...] = ()
    warm_hidden: tuple[str, ...] = ()
    owned_only: bool = True

    def __post_init__(self) -> None:
        clean_name = _validate_semantic_id(
            self.name, "scene.name", reject_ephemeral_position=False
        )
        if type(self.owned_only) is not bool:
            raise SurfaceValidationError(
                "invalid_owned_only", "validation", "owned_only must be a boolean."
            )
        if isinstance(self.show, (str, bytes)) or not isinstance(self.show, Sequence):
            raise SurfaceValidationError(
                "invalid_scene_show", "validation", "scene.show must be a sequence."
            )
        if isinstance(self.warm_hidden, (str, bytes)) or not isinstance(
            self.warm_hidden, Sequence
        ):
            raise SurfaceValidationError(
                "invalid_scene_warm_hidden", "validation", "scene.warm_hidden must be a sequence."
            )
        clean_show: list[str | SceneSurfacePlacement] = []
        show_ids: set[str] = set()
        for item in self.show:
            if isinstance(item, SceneSurfacePlacement):
                sid = item.surface_id
                clean_item: str | SceneSurfacePlacement = item
            elif isinstance(item, str):
                sid = _validate_semantic_id(item, "scene.show_id")
                clean_item = sid
            elif isinstance(item, Mapping):
                clean_item = SceneSurfacePlacement(**item)
                sid = clean_item.surface_id
            else:
                raise SurfaceValidationError(
                    "invalid_scene_show",
                    "validation",
                    f"Unsupported scene.show entry type: {type(item).__name__}.",
                )
            if sid in show_ids:
                raise SurfaceValidationError(
                    "duplicate_scene_surface",
                    "validation",
                    f"Duplicate surface_id {sid!r} in scene.show.",
                )
            show_ids.add(sid)
            clean_show.append(clean_item)

        clean_hidden: list[str] = []
        hidden_ids: set[str] = set()
        for raw_sid in self.warm_hidden:
            sid = _validate_semantic_id(raw_sid, "scene.warm_hidden_id")
            if sid in hidden_ids:
                raise SurfaceValidationError(
                    "duplicate_scene_surface",
                    "validation",
                    f"Duplicate surface_id {sid!r} in scene.warm_hidden.",
                )
            if sid in show_ids:
                raise SurfaceValidationError(
                    "scene_surface_conflict",
                    "validation",
                    f"Surface {sid!r} cannot appear in both scene.show and scene.warm_hidden.",
                )
            hidden_ids.add(sid)
            clean_hidden.append(sid)

        object.__setattr__(self, "name", clean_name)
        object.__setattr__(self, "show", tuple(clean_show))
        object.__setattr__(self, "warm_hidden", tuple(clean_hidden))

    @property
    def show_ids(self) -> tuple[str, ...]:
        return tuple(
            item.surface_id if isinstance(item, SceneSurfacePlacement) else item
            for item in self.show
        )

    @property
    def owned_surface_ids(self) -> tuple[str, ...]:
        return self.show_ids + self.warm_hidden


@dataclass(frozen=True, slots=True)
class SceneApplyResult:
    """Outcome of applying a ``SceneSpec``."""

    scene_name: str
    shown: tuple[str, ...]
    badged: tuple[str, ...]
    hidden_warm: tuple[str, ...]
    untouched: tuple[str, ...]
    owned_only: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "scene_name": self.scene_name,
            "shown": list(self.shown),
            "badged": list(self.badged),
            "hidden_warm": list(self.hidden_warm),
            "untouched": list(self.untouched),
            "owned_only": self.owned_only,
        }


@dataclass(frozen=True, slots=True)
class SceneRollbackResult:
    """Outcome of restoring a previously applied ``SceneSpec``."""

    scene_name: str
    restored: tuple[str, ...]
    untouched: tuple[str, ...]
    skipped_missing_or_retired: tuple[str, ...]
    owned_only: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "scene_name": self.scene_name,
            "restored": list(self.restored),
            "untouched": list(self.untouched),
            "skipped_missing_or_retired": list(self.skipped_missing_or_retired),
            "owned_only": self.owned_only,
        }


# ---------------------------------------------------------------------------
# Trust Policy Guardrail Enforcement
# ---------------------------------------------------------------------------


def _enforce_trust_policy(
    *,
    actor_kind: ActorKind,
    current_trust: TrustState | None,
    requested_trust: TrustState,
    evidence: SurfaceEvidence | None,
    target_digests: tuple[TargetDigest, ...] | None,
    currently_stale: bool,
) -> tuple[TargetDigest, ...]:
    """Validate trust transitions and return exact bound ``approved_targets``."""
    # No-op keep-current on non-privileged states or identical non-stale state.
    if current_trust is requested_trust and requested_trust not in _PRIVILEGED_TRUST_STATES:
        return ()

    if actor_kind is ActorKind.LUA_HOOK:
        if current_trust is None and requested_trust in {
            TrustState.COMPILED_ONLY,
            TrustState.PROVISIONAL_UNDERSTANDING,
        }:
            return ()
        if (
            requested_trust is TrustState.COMPILED_ONLY
            and current_trust not in _PRIVILEGED_TRUST_STATES
        ):
            return ()
        raise TrustPromotionForbiddenError(
            actor_kind=actor_kind,
            current_trust=current_trust,
            requested_trust=requested_trust,
            reason="Sandboxed Lua hooks are orchestration-only and cannot promote trust states.",
        )

    if requested_trust is TrustState.SEMANTICALLY_VERIFIED:
        if actor_kind is not ActorKind.VERIFIER:
            raise TrustPromotionForbiddenError(
                actor_kind=actor_kind,
                current_trust=current_trust,
                requested_trust=requested_trust,
                reason="Only an explicit 'verifier' actor may set trust_state='semantically_verified'.",
            )
        if (
            evidence is not None
            and evidence.targets
            and target_digests is not None
            and _digests_map(target_digests) != evidence.targets_by_path()
        ):
                raise TrustPromotionForbiddenError(
                    actor_kind=actor_kind,
                    current_trust=current_trust,
                    requested_trust=requested_trust,
                    reason="Verifier target_digests do not match bound evidence target SHA-256s.",
                )
        return evidence.targets if evidence is not None else (target_digests or ())

    if requested_trust is TrustState.HUMAN_APPROVED:
        if actor_kind is not ActorKind.HUMAN:
            raise TrustPromotionForbiddenError(
                actor_kind=actor_kind,
                current_trust=current_trust,
                requested_trust=requested_trust,
                reason="Only an explicit 'human' actor may set trust_state='human_approved'.",
            )
        if currently_stale:
            raise TrustPromotionForbiddenError(
                actor_kind=actor_kind,
                current_trust=current_trust,
                requested_trust=requested_trust,
                reason="Cannot grant human approval to a stale/invalidated surface.",
            )
        if evidence is None or not evidence.targets:
            raise TrustPromotionForbiddenError(
                actor_kind=actor_kind,
                current_trust=current_trust,
                requested_trust=requested_trust,
                reason="human_approved requires evidence bound to exact target file SHA-256 digests.",
            )
        if not target_digests:
            raise TrustPromotionForbiddenError(
                actor_kind=actor_kind,
                current_trust=current_trust,
                requested_trust=requested_trust,
                reason="human_approved requires explicit matching target_digests.",
            )
        if _digests_map(target_digests) != evidence.targets_by_path():
            raise TrustPromotionForbiddenError(
                actor_kind=actor_kind,
                current_trust=current_trust,
                requested_trust=requested_trust,
                reason="Supplied target_digests do not match bound evidence target SHA-256s.",
            )
        return evidence.targets

    return ()


def _digests_map(digests: Sequence[TargetDigest]) -> dict[str, str]:
    return {item.path: item.sha256 for item in digests}


# ---------------------------------------------------------------------------
# Atomic 0o600 Storage Helpers (flock + atomic temp-rename)
# ---------------------------------------------------------------------------


def _reject_json_constant(token: str) -> Any:
    raise SurfaceStorageError("store_corrupt", "storage", f"Disallowed JSON constant {token!r}.")


def _fsync_directory(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    dir_fd = os.open(directory, flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _validate_parent_dir(directory: Path, *, create: bool) -> Path:
    try:
        info = os.lstat(directory)
    except FileNotFoundError:
        if not create:
            raise
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = os.lstat(directory)
    except OSError as error:
        raise SurfaceStorageError(
            "store_unreadable", "storage", f"Unable to inspect directory {directory}: {error}"
        ) from error
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise SurfaceStorageError(
            "store_path_invalid",
            "storage",
            "Storage parent must be a real directory, not a symlink.",
        )
    return directory


def _read_regular_json(path: Path) -> dict[str, Any] | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise SurfaceStorageError(
                "store_symlink_refused", "storage", "Store path must not be a symlink."
            ) from error
        raise SurfaceStorageError(
            "store_unreadable", "storage", f"Unable to open store file: {error}"
        ) from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SurfaceStorageError(
                "store_not_regular", "storage", "Store path must be a regular file."
            )
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(_MAX_STORE_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _MAX_STORE_BYTES:
        raise SurfaceStorageError(
            "store_corrupt", "storage", "Store file exceeds maximum allowed byte size."
        )
    try:
        parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SurfaceStorageError(
            "store_corrupt", "storage", f"Invalid JSON in store file: {error}"
        ) from error
    if not isinstance(parsed, dict):
        raise SurfaceStorageError(
            "store_corrupt", "storage", "Store root must be a JSON object."
        )
    return parsed


def _encode_store_payload(payload: Mapping[str, Any]) -> bytes:
    return (json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _build_store_payload(
    surfaces: Mapping[str, SurfaceRecord],
    scenes: Mapping[str, Mapping[str, Any]],
    revision: int,
    max_live_surfaces: int,
) -> dict[str, Any]:
    return {
        "schema": SURFACE_GRAPH_SCHEMA,
        "revision": revision,
        "max_live_surfaces": max_live_surfaces,
        "updated_at": _utc_now(),
        "surfaces": {sid: surfaces[sid].to_dict() for sid in sorted(surfaces)},
        "scene_checkpoints": {name: dict(scenes[name]) for name in sorted(scenes)},
    }


_RETIRED_PAYLOAD_KEYS: Final[frozenset[str]] = frozenset(
    {"managed_by", "revision", "daemon_run_id", "source", "view", "panel_kind", "event_projection"}
)


def _compact_retired_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    kept: dict[str, Any] = {}
    # A person can close a registration while its server is still publishing updates.
    keys = _RETIRED_PAYLOAD_KEYS
    if payload.get("managed_by") == "outside_agent":
        keys = keys | {"registered"}
    for key in keys:
        if key not in payload:
            continue
        value = payload[key]
        if value is None or isinstance(value, (bool, int)) or isinstance(value, str) and len(value) <= 256:
            kept[key] = value
    return kept


def _strip_retired_record(record: SurfaceRecord) -> SurfaceRecord:
    compacted_payload = _compact_retired_payload(record.payload)
    if (
        record.payload == compacted_payload
        and not record.summary
        and not record.diagnostics
        and record.evidence is None
        and not record.approved_targets
        and not record.command
        and record.local_url is None
        and record.pill_place is None
    ):
        return record
    return SurfaceRecord(
        surface_id=record.surface_id,
        title=record.title,
        kind=record.kind,
        owner_role=record.owner_role,
        intent=record.intent,
        trust_state=record.trust_state,
        evidence=None,
        summary="",
        diagnostics=(),
        payload=compacted_payload,
        command=(),
        local_url=None,
        stale=record.stale,
        invalidated_reason=record.invalidated_reason,
        badged=False,
        badge_reason=None,
        active_host=None,
        approved_targets=(),
        redacted_kinds=record.redacted_kinds,
        version=record.version,
        created_at=record.created_at,
        updated_at=record.updated_at,
        pill_place=None,
    )


def _compact_retired_surfaces(
    surfaces: Mapping[str, SurfaceRecord],
    scenes: Mapping[str, Mapping[str, Any]],
    revision: int,
    max_live_surfaces: int,
) -> tuple[dict[str, SurfaceRecord], bytes]:
    """Prune and strip retired records so long-running stores never exceed `_MAX_STORE_BYTES`."""
    kept = dict(surfaces)
    retired_ids = sorted(
        (sid for sid, rec in kept.items() if not rec.is_live),
        key=lambda sid: (kept[sid].updated_at, kept[sid].created_at, sid),
    )
    if len(retired_ids) > _MAX_RETIRED_RECORDS:
        for sid in retired_ids[:-_MAX_RETIRED_RECORDS]:
            kept.pop(sid, None)
        retired_ids = retired_ids[-_MAX_RETIRED_RECORDS:]

    encoded = _encode_store_payload(_build_store_payload(kept, scenes, revision, max_live_surfaces))
    compact_target = max(1, (_MAX_STORE_BYTES * 3) // 4)
    if len(encoded) <= compact_target or not retired_ids:
        return kept, encoded

    changed = False
    for sid in retired_ids:
        stripped = _strip_retired_record(kept[sid])
        if stripped is not kept[sid]:
            kept[sid] = stripped
            changed = True
    if changed:
        encoded = _encode_store_payload(_build_store_payload(kept, scenes, revision, max_live_surfaces))

    while len(encoded) > compact_target and retired_ids:
        drop_count = max(1, len(retired_ids) // 2) if len(encoded) > _MAX_STORE_BYTES and len(retired_ids) > 4 else 1
        for sid in retired_ids[:drop_count]:
            kept.pop(sid, None)
        retired_ids = retired_ids[drop_count:]
        encoded = _encode_store_payload(_build_store_payload(kept, scenes, revision, max_live_surfaces))

    return kept, encoded


def _atomic_write_bytes_0600(path: Path, encoded: bytes) -> None:
    parent = _validate_parent_dir(path.parent, create=True)
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    except OSError as error:
        raise SurfaceStorageError(
            "store_unreadable", "storage", f"Unable to inspect store path: {error}"
        ) from error
    if existing is not None:
        if stat.S_ISLNK(existing.st_mode):
            raise SurfaceStorageError(
                "store_symlink_refused", "storage", "Store path must not be a symlink."
            )
        if not stat.S_ISREG(existing.st_mode):
            raise SurfaceStorageError(
                "store_not_regular", "storage", "Store path must be a regular file."
            )

    tmp_path = parent / f".{path.name}.{uuid4().hex}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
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


def _atomic_write_json_0600(path: Path, payload: Mapping[str, Any]) -> None:
    _atomic_write_bytes_0600(path, _encode_store_payload(payload))


# ---------------------------------------------------------------------------
# Durable SurfaceGraphStore
# ---------------------------------------------------------------------------


def _open_lock(path: Path, *, write: bool) -> int:
    """A reader changes no file, so it also works where the store may only be read."""
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    if not write:
        with contextlib.suppress(FileNotFoundError):
            return os.open(path, os.O_RDONLY | os.O_NONBLOCK | flags)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | flags, 0o600)
    os.fchmod(descriptor, 0o600)
    return descriptor


class SurfaceGraphStore:
    """Durable, ``0o600`` atomic store for the unified daemon ``SurfaceGraph``.

    Serializes concurrent writers with ``fcntl.flock`` plus an in-process reentrant
    lock, enforces ``max_live_surfaces``, typing-safe interruption scheduling,
    trust-promotion guardrails, exact-target SHA-256 invalidation, and owned-only
    scene rollback.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        max_live_surfaces: int = DEFAULT_MAX_LIVE_SURFACES,
    ) -> None:
        if type(max_live_surfaces) is not int or max_live_surfaces < 1:
            raise SurfaceValidationError(
                "invalid_max_live_surfaces",
                "validation",
                "max_live_surfaces must be a positive integer.",
            )
        self.path = Path(path)
        self._lock_path = self.path.parent / f".{self.path.name}.lock"
        self.max_live_surfaces = max_live_surfaces
        self._thread_lock = threading.RLock()

    @contextlib.contextmanager
    def _locked(self, *, write: bool) -> Iterator[None]:
        with self._thread_lock:
            parent = _validate_parent_dir(self.path.parent, create=True)
            lock_path = parent / self._lock_path.name
            try:
                lock_fd = _open_lock(lock_path, write=write)
            except OSError as error:
                if error.errno == errno.ELOOP:
                    raise SurfaceStorageError(
                        "lock_symlink_refused", "storage", "Lock file must not be a symlink."
                    ) from error
                raise SurfaceStorageError(
                    "lock_failed", "storage", f"Unable to open lock file: {error}"
                ) from error
            try:
                mode = fcntl.LOCK_EX if write else fcntl.LOCK_SH
                fcntl.flock(lock_fd, mode)
                try:
                    yield
                finally:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    def _load_state_unlocked(self) -> tuple[dict[str, SurfaceRecord], dict[str, dict[str, Any]], int]:
        raw = _read_regular_json(self.path)
        if raw is None:
            return {}, {}, 0
        schema = raw.get("schema")
        if schema != SURFACE_GRAPH_SCHEMA:
            raise SurfaceStorageError(
                "store_schema_mismatch",
                "storage",
                f"Unexpected SurfaceGraph schema {schema!r}; expected {SURFACE_GRAPH_SCHEMA!r}.",
            )
        revision = raw.get("revision", 0)
        if type(revision) is not int or revision < 0:
            raise SurfaceStorageError(
                "store_corrupt", "storage", "Store revision must be a non-negative integer."
            )
        raw_surfaces = raw.get("surfaces", {})
        if not isinstance(raw_surfaces, Mapping):
            raise SurfaceStorageError(
                "store_corrupt", "storage", "Store 'surfaces' field must be an object."
            )
        surfaces: dict[str, SurfaceRecord] = {}
        for sid, entry in raw_surfaces.items():
            try:
                record = SurfaceRecord.from_dict(entry)
            except (KeyError, TypeError, ValueError) as exc:
                raise SurfaceStorageError(
                    "store_corrupt", "storage", f"Corrupt surface entry {sid!r}: {exc}"
                ) from exc
            if record.surface_id != sid:
                raise SurfaceStorageError(
                    "store_corrupt",
                    "storage",
                    f"Surface key {sid!r} does not match record.surface_id {record.surface_id!r}.",
                )
            surfaces[sid] = record
        raw_scenes = raw.get("scene_checkpoints", {})
        if not isinstance(raw_scenes, Mapping):
            raise SurfaceStorageError(
                "store_corrupt", "storage", "Store 'scene_checkpoints' must be an object."
            )
        scenes = {
            str(k): dict(v)
            for k, v in raw_scenes.items()
            if isinstance(k, str) and isinstance(v, Mapping)
        }
        return surfaces, scenes, revision

    def _save_state_unlocked(
        self,
        surfaces: Mapping[str, SurfaceRecord],
        scenes: Mapping[str, Mapping[str, Any]],
        revision: int,
    ) -> None:
        _, encoded = _compact_retired_surfaces(surfaces, scenes, revision, self.max_live_surfaces)
        if len(encoded) > _MAX_STORE_BYTES:
            raise SurfaceStorageError(
                "store_too_large",
                "storage",
                f"Store payload exceeds maximum allowed byte size ({_MAX_STORE_BYTES} bytes).",
            )
        _atomic_write_bytes_0600(self.path, encoded)

    @staticmethod
    def _live_count(surfaces: Mapping[str, SurfaceRecord]) -> int:
        return sum(1 for record in surfaces.values() if record.is_live)

    def register_surface(
        self,
        *,
        surface_id: str,
        title: str,
        kind: SurfaceKind | str,
        owner_role: str,
        intent: SurfaceIntent | Mapping[str, Any] | None = None,
        trust_state: TrustState | str = TrustState.COMPILED_ONLY,
        evidence: SurfaceEvidence | Mapping[str, Any] | None = None,
        summary: str = "",
        diagnostics: Sequence[str] = (),
        payload: Mapping[str, Any] | None = None,
        command: Sequence[str] = (),
        local_url: str | None = None,
        active_host: str | None = None,
        actor_kind: ActorKind | str = ActorKind.SYSTEM,
        target_digests: Sequence[TargetDigest | Mapping[str, Any]] | Mapping[str, str] | None = None,
        replace_retired: bool = False,
    ) -> SurfaceRecord:
        """Register a new surface into the graph, enforcing live caps and trust guardrails."""
        clean_actor = _normalize_enum(actor_kind, ActorKind, "actor_kind")
        clean_trust = _normalize_enum(trust_state, TrustState, "trust_state")
        clean_evidence: SurfaceEvidence | None
        if evidence is None:
            clean_evidence = None
        elif isinstance(evidence, SurfaceEvidence):
            clean_evidence = evidence
        elif isinstance(evidence, Mapping):
            clean_evidence = SurfaceEvidence.from_dict(evidence)
        else:
            raise SurfaceValidationError(
                "invalid_evidence", "validation", "evidence must be a SurfaceEvidence or None."
            )
        normalized_digests = (
            _normalize_target_digests(target_digests) if target_digests is not None else None
        )
        approved_targets = _enforce_trust_policy(
            actor_kind=clean_actor,
            current_trust=None,
            requested_trust=clean_trust,
            evidence=clean_evidence,
            target_digests=normalized_digests,
            currently_stale=False,
        )
        resolved_intent = (
            intent
            if isinstance(intent, SurfaceIntent)
            else SurfaceIntent.from_dict(intent)
            if isinstance(intent, Mapping)
            else SurfaceIntent(
                visibility=SurfaceVisibility.HIDDEN_WARM,
                role=SurfaceRole.POPUP,
            )
        )
        if isinstance(diagnostics, (str, bytes)) or not isinstance(diagnostics, Sequence):
            raise SurfaceValidationError(
                "invalid_diagnostics", "validation", "diagnostics must be a sequence of strings."
            )
        if isinstance(command, (str, bytes)) or not isinstance(command, Sequence):
            raise SurfaceValidationError(
                "invalid_command", "validation", "command must be a sequence of argv strings."
            )
        now = _utc_now()
        record = SurfaceRecord(
            surface_id=surface_id,
            title=title,
            kind=kind,  # type: ignore[arg-type]
            owner_role=owner_role,
            intent=resolved_intent,
            trust_state=clean_trust,
            evidence=clean_evidence,
            summary=summary,
            diagnostics=tuple(diagnostics),
            payload=dict(payload) if payload is not None else {},
            command=tuple(command),
            local_url=local_url,
            active_host=active_host,
            approved_targets=approved_targets,
            version=1,
            created_at=now,
            updated_at=now,
        )

        with self._locked(write=True):
            surfaces, scenes, revision = self._load_state_unlocked()
            existing = surfaces.get(record.surface_id)
            if existing is not None and (existing.is_live or not replace_retired):
                raise SurfaceAlreadyExistsError(record.surface_id)
            if record.is_live:
                live_now = self._live_count(surfaces)
                if live_now >= self.max_live_surfaces:
                    raise SurfaceLimitExceededError(
                        surface_id=record.surface_id,
                        current_live=live_now,
                        max_live_surfaces=self.max_live_surfaces,
                    )
            surfaces[record.surface_id] = record
            self._save_state_unlocked(surfaces, scenes, revision + 1)
        return record

    def _apply_show_transition(
        self,
        record: SurfaceRecord,
        *,
        anchor: str | None = None,
        role: SurfaceRole | str | None = None,
        bounds: Bounds | Sequence[float] | Mapping[str, float] | None = None,
        focus_policy: FocusPolicy | str | None = None,
        pinned: bool | None = None,
        z_order: int | None = None,
        user_typing: bool = False,
        host_id: str | None = None,
    ) -> SurfaceRecord:
        if not record.is_live:
            raise SurfaceValidationError(
                "surface_retired",
                "show",
                f"Cannot show retired surface {record.surface_id!r}.",
            )
        if type(user_typing) is not bool:
            raise SurfaceValidationError(
                "invalid_user_typing", "validation", "user_typing must be a boolean."
            )
        effective_focus = (
            _normalize_enum(focus_policy, FocusPolicy, "focus_policy")
            if focus_policy is not None
            else record.intent.focus_policy
        )
        effective_role = (
            _normalize_enum(role, SurfaceRole, "role") if role is not None else record.intent.role
        )
        effective_anchor = anchor if anchor is not None else record.intent.anchor
        effective_bounds: Bounds | None = record.intent.bounds
        if bounds is not None:
            try:
                effective_bounds = Bounds.from_any(bounds)
            except RexLayerError as exc:
                raise SurfaceValidationError(exc.code, "validation", exc.detail) from exc
        effective_pinned = pinned if pinned is not None else record.intent.pinned
        effective_z = z_order if z_order is not None else record.intent.z_order
        effective_host = host_id if host_id is not None else record.active_host

        defer_for_typing = user_typing and effective_focus in {
            FocusPolicy.BADGE_IF_TYPING,
            FocusPolicy.NEVER_STEAL,
        }
        if defer_for_typing:
            next_visibility = (
                record.intent.visibility
                if record.intent.visibility in (SurfaceVisibility.VISIBLE, SurfaceVisibility.MINIMIZED)
                else SurfaceVisibility.HIDDEN_WARM
            )
            badged = True
            badge_reason: str | None = "deferred_while_user_typing"
        else:
            next_visibility = SurfaceVisibility.VISIBLE
            badged = False
            badge_reason = None

        next_intent = SurfaceIntent(
            visibility=next_visibility,
            role=effective_role,
            anchor=effective_anchor,
            focus_policy=effective_focus,
            bounds=effective_bounds,
            pinned=effective_pinned,
            z_order=effective_z,
        )
        return replace(
            record,
            intent=next_intent,
            diagnostics=(
                record.diagnostics if defer_for_typing
                else tuple(note for note in record.diagnostics if note != "session:background")
            ),
            badged=badged,
            badge_reason=badge_reason,
            active_host=effective_host,
            version=record.version + 1,
            updated_at=_utc_now(),
        )

    def show_surface(
        self,
        surface_id: str,
        *,
        anchor: str | None = None,
        role: SurfaceRole | str | None = None,
        bounds: Bounds | Sequence[float] | Mapping[str, float] | None = None,
        focus_policy: FocusPolicy | str | None = None,
        pinned: bool | None = None,
        z_order: int | None = None,
        user_typing: bool = False,
        host_id: str | None = None,
    ) -> SurfaceRecord:
        """Show a surface, or badge its chip when ``user_typing=True`` under non-stealing policy."""
        with self._locked(write=True):
            surfaces, scenes, revision = self._load_state_unlocked()
            record = surfaces.get(surface_id)
            if record is None:
                raise SurfaceNotFoundError(surface_id)
            updated = self._apply_show_transition(
                record,
                anchor=anchor,
                role=role,
                bounds=bounds,
                focus_policy=focus_policy,
                pinned=pinned,
                z_order=z_order,
                user_typing=user_typing,
                host_id=host_id,
            )
            surfaces[surface_id] = updated
            self._save_state_unlocked(surfaces, scenes, revision + 1)
            return updated

    def follow_session(self, surface_ids: Sequence[str], *, active: bool) -> int:
        """Reconcile one run atomically. Preserve owner hides and retirement across restarts."""
        if type(active) is not bool or isinstance(surface_ids, str):
            raise ValueError("invalid research session selection")
        marker = "session:background"
        with self._locked(write=True):
            surfaces, scenes, revision = self._load_state_unlocked()
            changed = 0
            for sid in set(surface_ids):
                record = surfaces.get(sid)
                if not record or not record.is_live:
                    continue
                # A background Rex client can share a run with a focused Mac panel.
                # Check the current host under the lock, after any concurrent focus.
                if record.active_host == "mac_pill":
                    continue
                visibility = record.intent.visibility
                notes = tuple(note for note in record.diagnostics if note != marker)
                if not active and visibility == SurfaceVisibility.VISIBLE:
                    visibility = SurfaceVisibility.HIDDEN_WARM
                    notes += (marker,)
                elif active and marker in record.diagnostics and visibility == SurfaceVisibility.HIDDEN_WARM:
                    visibility = SurfaceVisibility.VISIBLE
                else:
                    continue
                surfaces[sid] = replace(
                    record, intent=replace(record.intent, visibility=visibility),
                    diagnostics=notes, version=record.version + 1, updated_at=_utc_now(),
                )
                changed += 1
            if changed:
                self._save_state_unlocked(surfaces, scenes, revision + 1)
            return changed

    def hide_surface(
        self,
        surface_id: str,
        *,
        minimized: bool = False,
        clear_badge: bool = True,
    ) -> SurfaceRecord:
        """Hide a surface into ``HIDDEN_WARM`` (or ``MINIMIZED``), preserving all state."""
        if type(minimized) is not bool:
            raise SurfaceValidationError(
                "invalid_minimized", "validation", "minimized must be a boolean."
            )
        with self._locked(write=True):
            surfaces, scenes, revision = self._load_state_unlocked()
            record = surfaces.get(surface_id)
            if record is None:
                raise SurfaceNotFoundError(surface_id)
            if not record.is_live:
                raise SurfaceValidationError(
                    "surface_retired",
                    "hide",
                    f"Cannot hide retired surface {surface_id!r}.",
                )
            target_vis = SurfaceVisibility.MINIMIZED if minimized else SurfaceVisibility.HIDDEN_WARM
            next_intent = replace(record.intent, visibility=target_vis)
            updated = replace(
                record,
                intent=next_intent,
                diagnostics=tuple(d for d in record.diagnostics if d != "session:background"),
                badged=False if clear_badge else record.badged,
                badge_reason=None if clear_badge else record.badge_reason,
                version=record.version + 1,
                updated_at=_utc_now(),
            )
            surfaces[surface_id] = updated
            self._save_state_unlocked(surfaces, scenes, revision + 1)
            return updated

    def keep_as_pill(self, surface_id: str, place: PillPlace) -> SurfaceRecord:
        """Shrink a panel to its pill, in the app's window or over other apps. Only the person's own action comes here."""
        with self._locked(write=True):
            surfaces, scenes, revision = self._load_state_unlocked()
            record = surfaces.get(surface_id)
            if record is None:
                raise SurfaceNotFoundError(surface_id)
            if not record.is_live:
                raise SurfaceValidationError("surface_retired", "pill", f"Cannot keep retired surface {surface_id!r}.")
            updated = replace(
                record, intent=replace(record.intent, visibility=SurfaceVisibility.MINIMIZED), pill_place=place,
                diagnostics=tuple(note for note in record.diagnostics if note != "session:background"),
                badged=False, badge_reason=None)
            if updated != record:
                updated = surfaces[surface_id] = replace(updated, version=record.version + 1, updated_at=_utc_now())
                self._save_state_unlocked(surfaces, scenes, revision + 1)
            return updated

    def update_surface(
        self,
        surface_id: str,
        *,
        expected: SurfaceRecord | None = None,
        title: str | None = None,
        summary: str | None = None,
        diagnostics: Sequence[str] | None = None,
        payload: Mapping[str, Any] | None = None,
        evidence: SurfaceEvidence | Mapping[str, Any] | None = None,
        trust_state: TrustState | str | None = None,
        intent: SurfaceIntent | Mapping[str, Any] | None = None,
        bounds: Bounds | Sequence[float] | Mapping[str, float] | None = None,
        anchor: str | None = None,
        role: SurfaceRole | str | None = None,
        focus_policy: FocusPolicy | str | None = None,
        pinned: bool | None = None,
        z_order: int | None = None,
        command: Sequence[str] | None = None,
        local_url: str | None = None,
        active_host: str | None = None,
        actor_kind: ActorKind | str = ActorKind.SYSTEM,
        target_digests: Sequence[TargetDigest | Mapping[str, Any]] | Mapping[str, str] | None = None,
    ) -> SurfaceRecord:
        """Update a surface in place while enforcing trust guardrails and target-digest binding."""
        clean_actor = _normalize_enum(actor_kind, ActorKind, "actor_kind")
        with self._locked(write=True):
            surfaces, scenes, revision = self._load_state_unlocked()
            record = surfaces.get(surface_id)
            if record is None:
                raise SurfaceNotFoundError(surface_id)
            if expected is not None and record != expected:
                raise SurfaceValidationError(
                    "surface_changed", "update", "The panel changed before the action was applied."
                )
            if not record.is_live:
                raise SurfaceValidationError(
                    "surface_retired",
                    "update",
                    f"Cannot update retired surface {surface_id!r}.",
                )

            next_evidence = record.evidence
            if evidence is not None:
                next_evidence = (
                    evidence
                    if isinstance(evidence, SurfaceEvidence)
                    else SurfaceEvidence.from_dict(evidence)
                )

            next_stale = record.stale
            next_inv_reason = record.invalidated_reason
            next_trust = record.trust_state
            next_approved = record.approved_targets

            # Check if evidence update altered previously approved target digests.
            if (
                evidence is not None
                and record.approved_targets
                and next_evidence is not None
                and next_evidence.targets_by_path() != _digests_map(record.approved_targets)
            ):
                next_stale = True
                next_inv_reason = "evidence_target_digests_changed"
                if next_trust in _PRIVILEGED_TRUST_STATES:
                    next_trust = TrustState.COMPILED_ONLY
                next_approved = ()

            if trust_state is not None:
                requested_trust = _normalize_enum(trust_state, TrustState, "trust_state")
                normalized_digests = (
                    _normalize_target_digests(target_digests)
                    if target_digests is not None
                    else None
                )
                approved = _enforce_trust_policy(
                    actor_kind=clean_actor,
                    current_trust=next_trust,
                    requested_trust=requested_trust,
                    evidence=next_evidence,
                    target_digests=normalized_digests,
                    currently_stale=(
                        next_stale and requested_trust is not TrustState.SEMANTICALLY_VERIFIED
                    ),
                )
                next_trust = requested_trust
                if requested_trust in _PRIVILEGED_TRUST_STATES:
                    next_approved = approved
                    if requested_trust is TrustState.SEMANTICALLY_VERIFIED:
                        next_stale = False
                        next_inv_reason = None
                else:
                    next_approved = ()

            if intent is not None:
                next_intent = (
                    intent if isinstance(intent, SurfaceIntent) else SurfaceIntent.from_dict(intent)
                )
            else:
                next_bounds: Bounds | None = record.intent.bounds
                if bounds is not None:
                    try:
                        next_bounds = Bounds.from_any(bounds)
                    except RexLayerError as exc:
                        raise SurfaceValidationError(exc.code, "validation", exc.detail) from exc
                next_intent = SurfaceIntent(
                    visibility=record.intent.visibility,
                    role=(
                        _normalize_enum(role, SurfaceRole, "role")
                        if role is not None
                        else record.intent.role
                    ),
                    anchor=anchor if anchor is not None else record.intent.anchor,
                    focus_policy=(
                        _normalize_enum(focus_policy, FocusPolicy, "focus_policy")
                        if focus_policy is not None
                        else record.intent.focus_policy
                    ),
                    bounds=next_bounds,
                    pinned=pinned if pinned is not None else record.intent.pinned,
                    z_order=z_order if z_order is not None else record.intent.z_order,
                )

            updated = SurfaceRecord(
                surface_id=record.surface_id,
                title=title if title is not None else record.title,
                kind=record.kind,
                owner_role=record.owner_role,
                intent=next_intent,
                trust_state=next_trust,
                evidence=next_evidence,
                summary=summary if summary is not None else record.summary,
                diagnostics=(
                    tuple(diagnostics) if diagnostics is not None else record.diagnostics
                ),
                payload=dict(payload) if payload is not None else record.payload,
                command=tuple(command) if command is not None else record.command,
                local_url=local_url if local_url is not None else record.local_url,
                stale=next_stale,
                invalidated_reason=next_inv_reason,
                badged=record.badged,
                badge_reason=record.badge_reason,
                active_host=active_host if active_host is not None else record.active_host,
                approved_targets=next_approved,
                redacted_kinds=record.redacted_kinds,
                version=record.version + 1,
                created_at=record.created_at,
                updated_at=_utc_now(),
                pill_place=record.pill_place,
            )
            surfaces[surface_id] = updated
            self._save_state_unlocked(surfaces, scenes, revision + 1)
            return updated

    def retire_surface(self, surface_id: str, *, reason: str | None = None) -> SurfaceRecord:
        """Retire a surface permanently, releasing its slot against ``max_live_surfaces``."""
        with self._locked(write=True):
            surfaces, scenes, revision = self._load_state_unlocked()
            record = surfaces.get(surface_id)
            if record is None:
                raise SurfaceNotFoundError(surface_id)
            next_diags = list(record.diagnostics)
            if reason is not None:
                redacted_reason, _ = _redact_text(
                    reason, "retire.reason", allow_empty=False, max_chars=_MAX_SUMMARY_CHARS
                )
                next_diags.append(f"retired:{redacted_reason}")
            updated = SurfaceRecord(
                surface_id=record.surface_id,
                title=record.title,
                kind=record.kind,
                owner_role=record.owner_role,
                intent=replace(record.intent, visibility=SurfaceVisibility.RETIRED),
                trust_state=record.trust_state,
                evidence=None,
                summary="",
                diagnostics=tuple(next_diags[-_MAX_DIAGNOSTICS:]),
                payload=_compact_retired_payload(record.payload),
                command=(),
                local_url=None,
                stale=record.stale,
                invalidated_reason=record.invalidated_reason,
                badged=False,
                badge_reason=None,
                active_host=None,
                approved_targets=(),
                redacted_kinds=record.redacted_kinds,
                version=record.version + 1,
                created_at=record.created_at,
                updated_at=_utc_now(),
                pill_place=None,
            )
            surfaces[surface_id] = updated
            self._save_state_unlocked(surfaces, scenes, revision + 1)
            return updated

    def invalidate_target(
        self,
        path: str,
        new_sha256: str,
        *,
        reason: str | None = None,
    ) -> tuple[SurfaceRecord, ...]:
        """Mark every live surface bound to ``path`` with a differing SHA-256 as stale/invalidated.

        Automatically clears ``HUMAN_APPROVED`` and ``SEMANTICALLY_VERIFIED`` down to
        ``COMPILED_ONLY`` and clears ``approved_targets``.
        """
        clean_path = _validate_target_path(path, "path")
        clean_sha = _validate_sha256(new_sha256, "new_sha256")

        with self._locked(write=True):
            surfaces, scenes, revision = self._load_state_unlocked()
            invalidated: list[SurfaceRecord] = []
            now = _utc_now()
            for sid in sorted(surfaces):
                record = surfaces[sid]
                if not record.is_live:
                    continue
                bound_sha: str | None = None
                if record.evidence is not None:
                    bound_sha = record.evidence.targets_by_path().get(clean_path)
                if bound_sha is None and record.approved_targets:
                    bound_sha = _digests_map(record.approved_targets).get(clean_path)
                if bound_sha is None or bound_sha == clean_sha:
                    continue

                inv_reason = reason or (
                    f"target_digest_changed:{clean_path}:"
                    f"{bound_sha[:_SHORT_SHA_CHARS]}->{clean_sha[:_SHORT_SHA_CHARS]}"
                )
                downgraded_trust = (
                    TrustState.COMPILED_ONLY
                    if record.trust_state in _PRIVILEGED_TRUST_STATES
                    else record.trust_state
                )
                updated = SurfaceRecord(
                    surface_id=record.surface_id,
                    title=record.title,
                    kind=record.kind,
                    owner_role=record.owner_role,
                    intent=record.intent,
                    trust_state=downgraded_trust,
                    evidence=record.evidence,
                    summary=record.summary,
                    diagnostics=record.diagnostics,
                    payload=record.payload,
                    command=record.command,
                    local_url=record.local_url,
                    stale=True,
                    invalidated_reason=inv_reason,
                    badged=record.badged,
                    badge_reason=record.badge_reason,
                    active_host=record.active_host,
                    approved_targets=(),
                    redacted_kinds=record.redacted_kinds,
                    version=record.version + 1,
                    created_at=record.created_at,
                    updated_at=now,
                    pill_place=record.pill_place,
                )
                surfaces[sid] = updated
                invalidated.append(updated)

            if invalidated:
                self._save_state_unlocked(surfaces, scenes, revision + 1)
            return tuple(invalidated)

    def apply_scene(
        self,
        scene: SceneSpec,
        *,
        user_typing: bool = False,
        host_id: str | None = None,
    ) -> SceneApplyResult:
        """Apply a named ``SceneSpec`` and save a checkpoint for owned-only rollback."""
        if not isinstance(scene, SceneSpec):
            raise SurfaceValidationError(
                "invalid_scene", "validation", "scene must be a SceneSpec instance."
            )
        with self._locked(write=True):
            surfaces, scenes, revision = self._load_state_unlocked()

            # Validate all referenced surfaces exist and are live before mutating anything.
            for sid in scene.owned_surface_ids:
                existing = surfaces.get(sid)
                if existing is None:
                    raise SurfaceNotFoundError(sid)
                if not existing.is_live:
                    raise SurfaceValidationError(
                        "surface_retired",
                        "scene",
                        f"Scene {scene.name!r} references retired surface {sid!r}.",
                    )

            owned_set = set(scene.owned_surface_ids)
            target_hide_non_owned = (
                []
                if scene.owned_only
                else [
                    sid
                    for sid, rec in sorted(surfaces.items())
                    if rec.is_live and sid not in owned_set
                ]
            )
            touched_ids = list(scene.owned_surface_ids) + target_hide_non_owned
            prior_states: dict[str, dict[str, Any]] = {}
            for sid in touched_ids:
                rec = surfaces[sid]
                prior_states[sid] = {
                    "intent": rec.intent.to_dict(),
                    "badged": rec.badged,
                    "badge_reason": rec.badge_reason,
                    "active_host": rec.active_host,
                }

            shown: list[str] = []
            badged: list[str] = []
            hidden_warm: list[str] = []
            now = _utc_now()

            for entry in scene.show:
                if isinstance(entry, SceneSurfacePlacement):
                    sid = entry.surface_id
                    updated = self._apply_show_transition(
                        surfaces[sid],
                        anchor=entry.anchor,
                        role=entry.role,
                        bounds=entry.bounds,
                        focus_policy=entry.focus_policy,
                        pinned=entry.pinned,
                        z_order=entry.z_order,
                        user_typing=user_typing,
                        host_id=host_id,
                    )
                else:
                    sid = entry
                    updated = self._apply_show_transition(
                        surfaces[sid],
                        user_typing=user_typing,
                        host_id=host_id,
                    )
                surfaces[sid] = updated
                if updated.badged and updated.intent.visibility is not SurfaceVisibility.VISIBLE:
                    badged.append(sid)
                else:
                    shown.append(sid)

            for sid in list(scene.warm_hidden) + target_hide_non_owned:
                rec = surfaces[sid]
                surfaces[sid] = replace(
                    rec,
                    intent=replace(rec.intent, visibility=SurfaceVisibility.HIDDEN_WARM),
                    badged=False,
                    badge_reason=None,
                    version=rec.version + 1,
                    updated_at=now,
                )
                hidden_warm.append(sid)

            untouched = tuple(
                sid
                for sid in sorted(surfaces)
                if surfaces[sid].is_live and sid not in prior_states
            )
            scenes[scene.name] = {
                "scene_name": scene.name,
                "owned_only": scene.owned_only,
                "owned_ids": list(scene.owned_surface_ids),
                "prior_states": prior_states,
                "applied_at": now,
            }
            self._save_state_unlocked(surfaces, scenes, revision + 1)
            return SceneApplyResult(
                scene_name=scene.name,
                shown=tuple(shown),
                badged=tuple(badged),
                hidden_warm=tuple(hidden_warm),
                untouched=untouched,
                owned_only=scene.owned_only,
            )

    def restore_scene(
        self,
        scene_name: str,
        *,
        owned_only: bool = True,
    ) -> SceneRollbackResult:
        """Roll back a previously applied scene, leaving unowned surfaces untouched."""
        clean_name = _validate_semantic_id(
            scene_name, "scene_name", reject_ephemeral_position=False
        )
        with self._locked(write=True):
            surfaces, scenes, revision = self._load_state_unlocked()
            checkpoint = scenes.get(clean_name)
            if checkpoint is None:
                raise SceneNotFoundError(clean_name)

            prior_states = checkpoint.get("prior_states", {})
            if not isinstance(prior_states, Mapping):
                raise SurfaceStorageError(
                    "store_corrupt",
                    "storage",
                    f"Corrupt scene checkpoint {clean_name!r}: prior_states must be an object.",
                )
            raw_owned_ids = checkpoint.get("owned_ids", ())
            if isinstance(raw_owned_ids, (str, bytes)) or not isinstance(raw_owned_ids, Sequence):
                raise SurfaceStorageError(
                    "store_corrupt",
                    "storage",
                    f"Corrupt scene checkpoint {clean_name!r}: owned_ids must be a list.",
                )
            owned_ids = set(raw_owned_ids)
            effective_owned_only = bool(owned_only or checkpoint.get("owned_only", True))
            restored: list[str] = []
            skipped: list[str] = []
            now = _utc_now()

            for sid, saved in sorted(prior_states.items()):
                if effective_owned_only and sid not in owned_ids:
                    continue
                current = surfaces.get(sid)
                if current is None or not current.is_live:
                    skipped.append(sid)
                    continue
                if not isinstance(saved, Mapping) or "intent" not in saved:
                    raise SurfaceStorageError(
                        "store_corrupt",
                        "storage",
                        f"Corrupt scene checkpoint {clean_name!r} entry for {sid!r}.",
                    )
                try:
                    restored_intent = SurfaceIntent.from_dict(saved["intent"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise SurfaceStorageError(
                        "store_corrupt",
                        "storage",
                        f"Corrupt scene checkpoint {clean_name!r} intent for {sid!r}: {exc}",
                    ) from exc
                surfaces[sid] = replace(
                    current,
                    intent=restored_intent,
                    badged=bool(saved.get("badged", False)),
                    badge_reason=saved.get("badge_reason"),
                    active_host=saved.get("active_host"),
                    version=current.version + 1,
                    updated_at=now,
                )
                restored.append(sid)

            restored_set = set(restored)
            untouched = tuple(
                sid for sid in sorted(surfaces) if surfaces[sid].is_live and sid not in restored_set
            )
            del scenes[clean_name]
            self._save_state_unlocked(surfaces, scenes, revision + 1)
            return SceneRollbackResult(
                scene_name=clean_name,
                restored=tuple(restored),
                untouched=untouched,
                skipped_missing_or_retired=tuple(skipped),
                owned_only=effective_owned_only,
            )

    def get_surface(self, surface_id: str) -> SurfaceRecord:
        """Return one surface record by ID or raise ``SurfaceNotFoundError``."""
        with self._locked(write=False):
            surfaces, _, _ = self._load_state_unlocked()
            record = surfaces.get(surface_id)
            if record is None:
                raise SurfaceNotFoundError(surface_id)
            return record

    def list_surfaces(
        self,
        *,
        include_retired: bool = False,
        visibility: SurfaceVisibility | str | None = None,
        kind: SurfaceKind | str | None = None,
        role: SurfaceRole | str | None = None,
        stale_only: bool = False,
    ) -> tuple[SurfaceRecord, ...]:
        """Return matching surfaces sorted deterministically by ``surface_id``."""
        vis_filter = (
            _normalize_enum(visibility, SurfaceVisibility, "visibility")
            if visibility is not None
            else None
        )
        kind_filter = _normalize_enum(kind, SurfaceKind, "kind") if kind is not None else None
        role_filter = _normalize_enum(role, SurfaceRole, "role") if role is not None else None

        with self._locked(write=False):
            surfaces, _, _ = self._load_state_unlocked()
            out: list[SurfaceRecord] = []
            for sid in sorted(surfaces):
                record = surfaces[sid]
                if not include_retired and not record.is_live:
                    continue
                if vis_filter is not None and record.intent.visibility is not vis_filter:
                    continue
                if kind_filter is not None and record.kind is not kind_filter:
                    continue
                if role_filter is not None and record.intent.role is not role_filter:
                    continue
                if stale_only and not record.stale:
                    continue
                out.append(record)
            return tuple(out)

    def redacted_snapshot(self, *, include_retired: bool = False) -> dict[str, Any]:
        """Return a JSON-serializable, secret-redacted graph snapshot for host adapters."""
        with self._locked(write=False):
            surfaces, scenes, revision = self._load_state_unlocked()
            live_count = self._live_count(surfaces)
            ordered = [
                surfaces[sid].to_dict()
                for sid in sorted(surfaces)
                if include_retired or surfaces[sid].is_live
            ]
            return {
                "schema": SURFACE_GRAPH_SCHEMA,
                "revision": revision,
                "live_count": live_count,
                "max_live_surfaces": self.max_live_surfaces,
                "active_scenes": sorted(scenes.keys()),
                "surfaces": ordered,
            }
