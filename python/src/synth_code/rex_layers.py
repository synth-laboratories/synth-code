"""Rex API 37 native floating layers, detached background blocks, and target resolution.

Provides strict input validation, deterministic idempotency keys with bounded retry on
uncertain transport failures, typed capability gating (API >= 37), and typed target
resolution over Rex's control API (`rex api call`).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final
from uuid import uuid4

from .limits import LIMITS
from .omission import clip_chars

__all__ = [
    "FLOATING_LAYERS_API_REVISION",
    "TERMINAL_SHELL_FLAVOR",
    "BlockDescription",
    "BlockInfo",
    "Bounds",
    "FloatBlockResult",
    "FloatingLayerResult",
    "LayerState",
    "MoveBlockResult",
    "ResolvedTarget",
    "RevisionResult",
    "RexApiCaller",
    "RexCliTransport",
    "RexLayerClient",
    "RexLayerError",
    "RexLayerValidationError",
    "RexTargetAmbiguousError",
    "RexTargetNotFoundError",
    "RexTransportError",
    "RexUnsupportedCapabilityError",
    "ServerVersion",
    "SplitDirection",
    "SplitSide",
    "TargetKind",
    "TargetResolveEntry",
    "attach_detached_block",
    "build_terminal_block_layout",
    "close_floating_layer",
    "compute_layer_idempotency_key",
    "describe_block",
    "detach_block",
    "float_existing_block",
    "get_server_version",
    "list_blocks",
    "lower_floating_layer",
    "open_floating_layer",
    "raise_floating_layer",
    "require_floating_layers_supported",
    "resize_floating_layer",
    "resolve_one_target",
    "resolve_target",
    "resolve_targets",
    "session_view",
    "set_block_label",
    "set_floating_layer_state",
    "validate_block_label",
    "validate_idempotency_key",
]

FLOATING_LAYERS_API_REVISION: Final[int] = int("37")
TERMINAL_SHELL_FLAVOR: Final[str] = "com.superlogical.terminal.shell"

_MAX_LABEL_CHARS: Final[int] = LIMITS.rex_pick_choice_chars_max
_MAX_IDEMPOTENCY_KEY_BYTES: Final[int] = LIMITS.rex_pick_choice_chars_max
_DEFAULT_API_TIMEOUT_SECONDS: Final[float] = float(LIMITS.rex_lua_api_call_timeout_seconds)
_DEFAULT_RETRY_DELAY_SECONDS: Final[float] = float(LIMITS.rex_lua_listener_poll_seconds)
_DEFAULT_MAX_RETRIES: Final[int] = LIMITS.harbor_source_snapshot_attempts - 1
_REASON_CHARS_MAX: Final[int] = LIMITS.rex_lua_refusal_reason_chars

_DETERMINISTIC_ERROR_MARKERS: Final[tuple[str, ...]] = (
    "bad_request",
    "not_found",
    "session_not_found",
    "conflict",
    "invalid",
    "permission",
    "forbidden",
    "unauthorized",
    "unknown method",
    "unimplemented",
)
_TRANSIENT_ERROR_MARKERS: Final[tuple[str, ...]] = (
    "timed out",
    "timeout",
    "connection reset",
    "broken pipe",
    "unexpected eof",
    "eof",
    "connection refused",
    "temporarily unavailable",
    "i/o timeout",
)

RexApiCaller = Callable[[str, Mapping[str, Any] | None, str | None], dict[str, Any]]


class LayerState(StrEnum):
    """Supported presentation states for Rex floating layers."""

    NORMAL = "normal"
    MINIMIZED = "minimized"


class SplitDirection(StrEnum):
    """Axis along which `session.move_block` divides an anchor block."""

    HORIZONTAL = "horizontal"
    VERTICAL = "vertical"


class SplitSide(StrEnum):
    """Side of the anchor where `session.move_block` places a block."""

    BEFORE = "before"
    AFTER = "after"


class TargetKind(StrEnum):
    """Object kinds accepted by `target.resolve`."""

    SESSION = "session"
    WINDOW = "window"
    BLOCK = "block"
    CLIENT = "client"


class RexLayerError(RuntimeError):
    """Base typed error for Rex floating-layer and detached-block operations."""

    def __init__(
        self,
        code: str,
        stage: str,
        detail: str,
        *,
        retryable: bool = False,
    ) -> None:
        super().__init__(detail)
        self.code = code
        self.stage = stage
        self.detail = detail
        self.retryable = retryable

    def payload(self) -> dict[str, Any]:
        return {
            "service": "rex",
            "stage": self.stage,
            "code": self.code,
            "detail": self.detail,
            "retryable": self.retryable,
        }


class RexLayerValidationError(RexLayerError, ValueError):
    """Raised when caller-supplied layer bounds, labels, IDs, or options are invalid."""


class RexUnsupportedCapabilityError(RexLayerError):
    """Raised when the Rex server API revision does not support floating layers (< 37)."""

    def __init__(
        self,
        api_revision: int,
        *,
        required_revision: int = FLOATING_LAYERS_API_REVISION,
        capability: str = "floating_layers",
        stage: str = "capability",
        detail: str | None = None,
    ) -> None:
        message = detail or (
            f"Rex server API revision {api_revision} does not support {capability} "
            f"(requires API revision >= {required_revision})."
        )
        super().__init__("unsupported_capability", stage, message, retryable=False)
        self.api_revision = api_revision
        self.required_revision = required_revision
        self.capability = capability

    def payload(self) -> dict[str, Any]:
        body = super().payload()
        body["api_revision"] = self.api_revision
        body["required_revision"] = self.required_revision
        body["capability"] = self.capability
        return body


class RexTransportError(RexLayerError):
    """Raised when invoking `rex api call` fails at the CLI/transport or RPC layer."""

    def __init__(
        self,
        code: str,
        stage: str,
        detail: str,
        *,
        retryable: bool = False,
        returncode: int | None = None,
    ) -> None:
        super().__init__(code, stage, detail, retryable=retryable)
        self.returncode = returncode

    def payload(self) -> dict[str, Any]:
        body = super().payload()
        if self.returncode is not None:
            body["returncode"] = self.returncode
        return body


@dataclass(frozen=True, slots=True)
class ResolvedTarget:
    """One resolved target or candidate returned by `target.resolve`."""

    kind: str
    label: str
    session_id: str | None = None
    window_id: str | None = None
    layer_id: str | None = None
    block_id: str | None = None
    client_id: str | None = None
    ordinal: int | None = None
    where: str | None = None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ResolvedTarget:
        kind = raw.get("kind")
        label = raw.get("label")
        if not isinstance(kind, str) or not kind:
            raise RexTransportError(
                "invalid_response", "target.resolve", "Target candidate missing string 'kind'"
            )
        if not isinstance(label, str):
            raise RexTransportError(
                "invalid_response", "target.resolve", "Target candidate missing string 'label'"
            )
        ordinal_raw = raw.get("ordinal")
        ordinal = ordinal_raw if type(ordinal_raw) is int else None
        return cls(
            kind=kind,
            label=label,
            session_id=_optional_str(raw.get("session_id")),
            window_id=_optional_str(raw.get("window_id")),
            layer_id=_optional_str(raw.get("layer_id")),
            block_id=_optional_str(raw.get("block_id")),
            client_id=_optional_str(raw.get("client_id")),
            ordinal=ordinal,
            where=_optional_str(raw.get("where")),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "label": self.label}
        if self.session_id is not None:
            out["session_id"] = self.session_id
        if self.window_id is not None:
            out["window_id"] = self.window_id
        if self.layer_id is not None:
            out["layer_id"] = self.layer_id
        if self.block_id is not None:
            out["block_id"] = self.block_id
        if self.client_id is not None:
            out["client_id"] = self.client_id
        if self.ordinal is not None:
            out["ordinal"] = self.ordinal
        if self.where is not None:
            out["where"] = self.where
        return out


class RexTargetNotFoundError(RexLayerError):
    """Raised when `target.resolve` reports `not_found` for a query."""

    def __init__(
        self,
        query: str,
        *,
        kinds: Sequence[str] = (),
        reason: str = "",
        stage: str = "target.resolve",
    ) -> None:
        detail = f"Rex target query {query!r} matched nothing"
        if reason:
            detail = f"{detail}: {reason}"
        super().__init__("target_not_found", stage, detail, retryable=False)
        self.query = query
        self.kinds = tuple(kinds)
        self.reason = reason

    def payload(self) -> dict[str, Any]:
        body = super().payload()
        body["query"] = self.query
        body["kinds"] = list(self.kinds)
        if self.reason:
            body["reason"] = self.reason
        return body


class RexTargetAmbiguousError(RexLayerError):
    """Raised when `target.resolve` reports `ambiguous` with multiple candidates."""

    def __init__(
        self,
        query: str,
        *,
        kinds: Sequence[str] = (),
        candidates: Sequence[ResolvedTarget] = (),
        reason: str = "",
        stage: str = "target.resolve",
    ) -> None:
        detail = (
            f"Rex target query {query!r} is ambiguous "
            f"({len(candidates)} candidate matches)"
        )
        if reason:
            detail = f"{detail}: {reason}"
        super().__init__("target_ambiguous", stage, detail, retryable=False)
        self.query = query
        self.kinds = tuple(kinds)
        self.candidates = tuple(candidates)
        self.reason = reason

    def payload(self) -> dict[str, Any]:
        body = super().payload()
        body["query"] = self.query
        body["kinds"] = list(self.kinds)
        body["candidates"] = [item.to_dict() for item in self.candidates]
        if self.reason:
            body["reason"] = self.reason
        return body


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value)


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _validate_finite_number(value: object, name: str, *, stage: str = "bounds") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RexLayerValidationError(
            "invalid_bounds",
            stage,
            f"Bounds component {name!r} must be a finite number (got {type(value).__name__}).",
        )
    numeric = float(value)
    if not math.isfinite(numeric):
        raise RexLayerValidationError(
            "invalid_bounds",
            stage,
            f"Bounds component {name!r} must be finite (got {value!r}).",
        )
    return numeric


def _validate_prefixed_id(value: object, prefix: str, field: str, *, stage: str) -> str:
    if (
        not isinstance(value, str)
        or not value.startswith(prefix)
        or len(value) <= len(prefix)
        or any(ch.isspace() for ch in value)
        or _has_control_chars(value)
    ):
        raise RexLayerValidationError(
            f"invalid_{field}",
            stage,
            f"{field} must be a non-empty {prefix!r}-prefixed Rex ID without whitespace or control characters.",
        )
    return value


def validate_block_label(
    label: object,
    *,
    allow_empty: bool = False,
    stage: str = "label",
) -> str:
    """Validate a Rex block label (<= 128 chars, no control characters)."""
    if not isinstance(label, str):
        raise RexLayerValidationError(
            "invalid_label",
            stage,
            f"Block label must be a string (got {type(label).__name__}).",
        )
    if _has_control_chars(label):
        raise RexLayerValidationError(
            "invalid_label",
            stage,
            "Block label must not contain control characters.",
        )
    if len(label) > _MAX_LABEL_CHARS:
        raise RexLayerValidationError(
            "invalid_label",
            stage,
            f"Block label exceeds {_MAX_LABEL_CHARS} characters (got {len(label)}).",
        )
    trimmed = label.strip()
    if not allow_empty and not trimmed:
        raise RexLayerValidationError(
            "invalid_label",
            stage,
            "Block label must not be empty or whitespace-only.",
        )
    return trimmed


def validate_idempotency_key(key: object, *, stage: str = "idempotency") -> str:
    """Validate an ASCII Rex idempotency key of at most 128 bytes."""
    if not isinstance(key, str) or not key:
        raise RexLayerValidationError(
            "invalid_idempotency_key",
            stage,
            "idempotency_key must be a non-empty ASCII string.",
        )
    if _has_control_chars(key) or not key.isascii():
        raise RexLayerValidationError(
            "invalid_idempotency_key",
            stage,
            "idempotency_key must contain only printable ASCII characters.",
        )
    encoded = key.encode("ascii")
    if len(encoded) > _MAX_IDEMPOTENCY_KEY_BYTES:
        raise RexLayerValidationError(
            "invalid_idempotency_key",
            stage,
            f"idempotency_key exceeds {_MAX_IDEMPOTENCY_KEY_BYTES} bytes (got {len(encoded)}).",
        )
    return key


@dataclass(frozen=True, slots=True)
class Bounds:
    """Fractional rectangle `[x, y, w, h]` inside a Rex window (`[0, 1]`)."""

    x: float
    y: float
    w: float
    h: float

    def __post_init__(self) -> None:
        x = _validate_finite_number(self.x, "x")
        y = _validate_finite_number(self.y, "y")
        w = _validate_finite_number(self.w, "w")
        h = _validate_finite_number(self.h, "h")
        if x < 0.0 or x > 1.0 or y < 0.0 or y > 1.0:
            raise RexLayerValidationError(
                "invalid_bounds",
                "bounds",
                f"Bounds origin (x={x}, y={y}) must lie within [0.0, 1.0].",
            )
        if w <= 0.0 or h <= 0.0:
            raise RexLayerValidationError(
                "invalid_bounds",
                "bounds",
                f"Bounds size (w={w}, h={h}) must be strictly positive.",
            )
        if w > 1.0 or h > 1.0 or x + w > 1.0 or y + h > 1.0:
            raise RexLayerValidationError(
                "invalid_bounds",
                "bounds",
                f"Bounds [x={x}, y={y}, w={w}, h={h}] must fit within [0.0, 1.0] (x+w<=1.0, y+h<=1.0).",
            )
        object.__setattr__(self, "x", x)
        object.__setattr__(self, "y", y)
        object.__setattr__(self, "w", w)
        object.__setattr__(self, "h", h)

    @classmethod
    def from_any(
        cls,
        value: Bounds | Sequence[float] | Mapping[str, float],
    ) -> Bounds:
        if isinstance(value, cls):
            return value
        if isinstance(value, Mapping):
            keys = set(value.keys())
            if keys != {"x", "y", "w", "h"}:
                raise RexLayerValidationError(
                    "invalid_bounds",
                    "bounds",
                    "Bounds mapping must have exact keys 'x', 'y', 'w', 'h'.",
                )
            return cls(value["x"], value["y"], value["w"], value["h"])
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            if len(value) != 4:
                raise RexLayerValidationError(
                    "invalid_bounds",
                    "bounds",
                    f"Bounds sequence must have exactly 4 items [x, y, w, h] (got {len(value)}).",
                )
            return cls(value[0], value[1], value[2], value[3])
        raise RexLayerValidationError(
            "invalid_bounds",
            "bounds",
            f"Unsupported bounds type: {type(value).__name__}.",
        )

    def to_list(self) -> list[float]:
        return [self.x, self.y, self.w, self.h]

    def to_dict(self) -> dict[str, float]:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}


def compute_layer_idempotency_key(
    operation_id: str,
    session_id: str,
    label: str | None = None,
    *,
    window_id: str | None = None,
    bounds: Bounds | Sequence[float] | Mapping[str, float] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> str:
    """Compute a deterministic ASCII idempotency key (<= 128 bytes) for `session.new_layer`."""
    if not isinstance(operation_id, str) or not operation_id.strip() or _has_control_chars(operation_id):
        raise RexLayerValidationError(
            "invalid_operation_id",
            "idempotency",
            "operation_id must be a non-empty string without control characters.",
        )
    valid_session = _validate_prefixed_id(session_id, "session:", "session_id", stage="idempotency")
    valid_window = (
        _validate_prefixed_id(window_id, "window:", "window_id", stage="idempotency")
        if window_id is not None
        else None
    )
    valid_label = (
        validate_block_label(label, allow_empty=True, stage="idempotency")
        if label is not None
        else None
    )
    valid_bounds = Bounds.from_any(bounds).to_list() if bounds is not None else None
    canonical = json.dumps(
        {
            "v": 1,
            "op": operation_id.strip(),
            "session_id": valid_session,
            "window_id": valid_window,
            "label": valid_label,
            "bounds": valid_bounds,
            "extra": dict(extra) if extra is not None else None,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    return validate_idempotency_key(f"sc-layer:{digest}", stage="idempotency")


@dataclass(frozen=True, slots=True)
class ServerVersion:
    """Typed `server.version` response from a Rex server."""

    rex_version: str
    platform: str
    dirty: bool
    api_revision: int
    api_min_revision: int = 0
    commit: str | None = None
    built_at: str | None = None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ServerVersion:
        rex_version = raw.get("rex_version")
        platform = raw.get("platform")
        dirty = raw.get("dirty")
        api_revision = raw.get("api_revision", 0)
        api_min_revision = raw.get("api_min_revision", 0)
        if not isinstance(rex_version, str):
            raise RexTransportError(
                "invalid_response", "server.version", "Missing string 'rex_version'."
            )
        if not isinstance(platform, str):
            raise RexTransportError(
                "invalid_response", "server.version", "Missing string 'platform'."
            )
        if not isinstance(dirty, bool):
            raise RexTransportError(
                "invalid_response", "server.version", "Missing boolean 'dirty'."
            )
        if type(api_revision) is not int or api_revision < 0:
            raise RexTransportError(
                "invalid_response", "server.version", "Invalid integer 'api_revision'."
            )
        if type(api_min_revision) is not int or api_min_revision < 0:
            raise RexTransportError(
                "invalid_response", "server.version", "Invalid integer 'api_min_revision'."
            )
        return cls(
            rex_version=rex_version,
            platform=platform,
            dirty=dirty,
            api_revision=api_revision,
            api_min_revision=api_min_revision,
            commit=_optional_str(raw.get("commit")),
            built_at=_optional_str(raw.get("built_at")),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "rex_version": self.rex_version,
            "platform": self.platform,
            "dirty": self.dirty,
            "api_revision": self.api_revision,
            "api_min_revision": self.api_min_revision,
        }
        if self.commit is not None:
            out["commit"] = self.commit
        if self.built_at is not None:
            out["built_at"] = self.built_at
        return out


@dataclass(frozen=True, slots=True)
class FloatingLayerResult:
    """Typed result of `session.new_layer`."""

    layer_id: str
    block_ids: tuple[str, ...]
    revision: int
    idempotency_key: str
    attempts: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "block_ids": list(self.block_ids),
            "revision": self.revision,
            "idempotency_key": self.idempotency_key,
            "attempts": self.attempts,
        }


@dataclass(frozen=True, slots=True)
class FloatBlockResult:
    """Typed result of `session.float_block`."""

    layer_id: str
    revision: int

    def to_dict(self) -> dict[str, Any]:
        return {"layer_id": self.layer_id, "revision": self.revision}


@dataclass(frozen=True, slots=True)
class RevisionResult:
    """Typed result carrying the updated session revision."""

    revision: int

    def to_dict(self) -> dict[str, Any]:
        return {"revision": self.revision}


@dataclass(frozen=True, slots=True)
class MoveBlockResult:
    """Typed result of `session.move_block`."""

    created_split_id: str
    revision: int
    removed_split_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "created_split_id": self.created_split_id,
            "revision": self.revision,
        }
        if self.removed_split_id is not None:
            out["removed_split_id"] = self.removed_split_id
        return out


@dataclass(frozen=True, slots=True)
class BlockInfo:
    """Typed block metadata from `session.describe_block` or `session.list_blocks`."""

    block_id: str
    label: str
    placement: str
    creator_name: str | None = None
    flavor: str | None = None
    host_id: str | None = None
    window_id: str | None = None
    layer_id: str | None = None
    owner: str | None = None

    @property
    def is_placed(self) -> bool:
        return self.placement == "placed"

    @property
    def is_detached(self) -> bool:
        return self.placement != "placed"

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], *, stage: str = "block") -> BlockInfo:
        block_id = raw.get("block_id")
        label = raw.get("label")
        placement = raw.get("placement")
        if not isinstance(block_id, str) or not block_id:
            raise RexTransportError("invalid_response", stage, "Block object missing 'block_id'.")
        if not isinstance(label, str):
            raise RexTransportError("invalid_response", stage, "Block object missing 'label'.")
        if not isinstance(placement, str) or not placement:
            raise RexTransportError("invalid_response", stage, "Block object missing 'placement'.")
        return cls(
            block_id=block_id,
            label=label,
            placement=placement,
            creator_name=_optional_str(raw.get("creator_name")),
            flavor=_optional_str(raw.get("flavor")),
            host_id=_optional_str(raw.get("host_id")),
            window_id=_optional_str(raw.get("window_id")),
            layer_id=_optional_str(raw.get("layer_id")),
            owner=_optional_str(raw.get("owner")),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "block_id": self.block_id,
            "label": self.label,
            "placement": self.placement,
        }
        if self.creator_name is not None:
            out["creator_name"] = self.creator_name
        if self.flavor is not None:
            out["flavor"] = self.flavor
        if self.host_id is not None:
            out["host_id"] = self.host_id
        if self.window_id is not None:
            out["window_id"] = self.window_id
        if self.layer_id is not None:
            out["layer_id"] = self.layer_id
        if self.owner is not None:
            out["owner"] = self.owner
        return out


@dataclass(frozen=True, slots=True)
class BlockDescription:
    """Typed result of `session.describe_block`."""

    block: BlockInfo
    api: Mapping[str, Any]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> BlockDescription:
        block_raw = raw.get("block")
        if not isinstance(block_raw, Mapping):
            raise RexTransportError(
                "invalid_response",
                "session.describe_block",
                "Response missing object 'block'.",
            )
        api_raw = raw.get("api")
        api = dict(api_raw) if isinstance(api_raw, Mapping) else {}
        return cls(
            block=BlockInfo.from_dict(block_raw, stage="session.describe_block"),
            api=api,
        )

    def to_dict(self) -> dict[str, Any]:
        return {"block": self.block.to_dict(), "api": dict(self.api)}


@dataclass(frozen=True, slots=True)
class TargetResolveEntry:
    """One per-query entry returned by `target.resolve`."""

    query: str
    status: str
    target: ResolvedTarget | None = None
    candidates: tuple[ResolvedTarget, ...] = ()
    reason: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> TargetResolveEntry:
        query = raw.get("query")
        status = raw.get("status")
        if not isinstance(query, str):
            raise RexTransportError(
                "invalid_response", "target.resolve", "Result entry missing string 'query'."
            )
        if not isinstance(status, str):
            raise RexTransportError(
                "invalid_response", "target.resolve", "Result entry missing string 'status'."
            )
        # Per Rex API 37 spec: treat an unknown status as 'not_found'.
        normalized_status = (
            status if status in {"resolved", "not_found", "ambiguous"} else "not_found"
        )
        target_raw = raw.get("target")
        target = ResolvedTarget.from_dict(target_raw) if isinstance(target_raw, Mapping) else None
        candidates_raw = raw.get("candidates")
        candidates: tuple[ResolvedTarget, ...] = ()
        if isinstance(candidates_raw, list):
            candidates = tuple(
                ResolvedTarget.from_dict(item)
                for item in candidates_raw
                if isinstance(item, Mapping)
            )
        reason = raw.get("reason")
        return cls(
            query=query,
            status=normalized_status,
            target=target,
            candidates=candidates,
            reason=reason if isinstance(reason, str) else "",
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"query": self.query, "status": self.status}
        if self.target is not None:
            out["target"] = self.target.to_dict()
        if self.candidates:
            out["candidates"] = [item.to_dict() for item in self.candidates]
        if self.reason:
            out["reason"] = self.reason
        return out


def build_terminal_block_layout(
    *,
    flavor: str = TERMINAL_SHELL_FLAVOR,
    command: Sequence[str] | None = None,
    label: str | None = None,
    shell: str | None = None,
    cwd: str | None = None,
    env: Mapping[str, str | int | float | bool | None] | None = None,
    keep_open: bool | None = None,
    initial_input: str | None = None,
) -> dict[str, Any]:
    """Construct a Rex API 37 single-block `layout` object for `session.new_layer`."""
    if not isinstance(flavor, str) or not flavor.strip() or _has_control_chars(flavor):
        raise RexLayerValidationError(
            "invalid_flavor",
            "layout",
            "Block flavor must be a non-empty string without control characters.",
        )
    block: dict[str, Any] = {"flavor": flavor.strip()}
    if label is not None:
        block["label"] = validate_block_label(label, stage="layout")

    options: dict[str, Any] = {}
    if command is not None:
        if isinstance(command, (str, bytes)) or not isinstance(command, Sequence) or not command:
            raise RexLayerValidationError(
                "invalid_command",
                "layout",
                "command must be a non-empty sequence of argv strings.",
            )
        argv: list[str] = []
        for idx, item in enumerate(command):
            if not isinstance(item, str) or "\x00" in item:
                raise RexLayerValidationError(
                    "invalid_command",
                    "layout",
                    f"command[{idx}] must be a string without NUL bytes.",
                )
            argv.append(item)
        if not argv[0]:
            raise RexLayerValidationError(
                "invalid_command",
                "layout",
                "command[0] must be a non-empty executable name or path.",
            )
        options["command"] = argv
        if shell is None:
            # Start argv directly without shell interpolation unless caller opts into a shell.
            options["shell"] = "none"

    if shell is not None:
        if not isinstance(shell, str) or _has_control_chars(shell):
            raise RexLayerValidationError(
                "invalid_shell",
                "layout",
                "shell must be a string without control characters.",
            )
        options["shell"] = shell

    if cwd is not None:
        if not isinstance(cwd, str) or "\x00" in cwd or _has_control_chars(cwd):
            raise RexLayerValidationError(
                "invalid_cwd",
                "layout",
                "cwd must be a path string without control characters.",
            )
        options["cwd"] = cwd

    if env is not None:
        if not isinstance(env, Mapping):
            raise RexLayerValidationError("invalid_env", "layout", "env must be a mapping.")
        cleaned_env: dict[str, str | int | float | bool | None] = {}
        for key, val in env.items():
            if not isinstance(key, str) or not key or "=" in key or _has_control_chars(key):
                raise RexLayerValidationError(
                    "invalid_env",
                    "layout",
                    f"Invalid environment variable name: {key!r}.",
                )
            if val is not None and not isinstance(val, (str, int, float, bool)):
                raise RexLayerValidationError(
                    "invalid_env",
                    "layout",
                    f"Unsupported environment value type for {key!r}: {type(val).__name__}.",
                )
            if isinstance(val, bool) and val is True:
                raise RexLayerValidationError(
                    "invalid_env",
                    "layout",
                    f"Rex terminal env only accepts string, number, null, or false (got True for {key!r}).",
                )
            cleaned_env[key] = val
        if cleaned_env:
            options["env"] = cleaned_env

    if keep_open is not None:
        if not isinstance(keep_open, bool):
            raise RexLayerValidationError(
                "invalid_keep_open", "layout", "keep_open must be a boolean."
            )
        options["exit"] = {"on_completion": not keep_open}

    if initial_input is not None:
        if not isinstance(initial_input, str):
            raise RexLayerValidationError(
                "invalid_initial_input", "layout", "initial_input must be a string."
            )
        options["initial_input"] = initial_input

    if options:
        block["options"] = options
    return {"block": block}


def _classify_cli_failure(returncode: int, text: str) -> tuple[str, bool]:
    lowered = text.lower()
    if any(marker in lowered for marker in _DETERMINISTIC_ERROR_MARKERS):
        return "rex_api_error", False
    if any(marker in lowered for marker in _TRANSIENT_ERROR_MARKERS):
        return "rex_transport_transient", True
    # Return code 3 from `rex` indicates target not found (deterministic).
    if returncode == int("3"):
        return "rex_api_error", False
    return "rex_command_failed", False


class RexCliTransport:
    """Invokes `rex api call` against an optional isolated Rex server endpoint."""

    def __init__(
        self,
        *,
        server: str | None = None,
        rex_bin: str = "rex",
        timeout_seconds: float = _DEFAULT_API_TIMEOUT_SECONDS,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        if server is not None and (
            not isinstance(server, str) or not server.strip() or _has_control_chars(server)
        ):
            raise RexLayerValidationError(
                "invalid_server",
                "transport",
                "server endpoint must be a non-empty string without control characters.",
            )
        if not isinstance(rex_bin, str) or not rex_bin.strip() or _has_control_chars(rex_bin):
            raise RexLayerValidationError(
                "invalid_rex_bin",
                "transport",
                "rex_bin must be a non-empty string without control characters.",
            )
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or timeout_seconds <= 0:
            raise RexLayerValidationError(
                "invalid_timeout",
                "transport",
                "timeout_seconds must be a positive number.",
            )
        self.server = server
        self.rex_bin = rex_bin
        self.timeout_seconds = float(timeout_seconds)
        base_env = os.environ if environ is None else environ
        if server is not None:
            # Never inherit ambient desktop REX_SERVER / REX_BLOCK when targeting an explicit server.
            self._env = {
                key: value
                for key, value in base_env.items()
                if key not in {"REX_SERVER", "REX_BLOCK"}
            }
        else:
            self._env = dict(base_env)

    def build_argv(
        self,
        method: str,
        args: Mapping[str, Any] | None = None,
        session_id: str | None = None,
    ) -> list[str]:
        argv = [self.rex_bin, "--autostart=false"]
        if self.server is not None:
            argv.extend(["-S", self.server])
        argv.extend(["api", "call"])
        if session_id is not None:
            argv.extend(["-s", session_id])
        argv.append(method)
        if args:
            argv.append(json.dumps(dict(args), separators=(",", ":")))
        return argv

    def __call__(
        self,
        method: str,
        args: Mapping[str, Any] | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        argv = self.build_argv(method, args, session_id)
        try:
            proc = subprocess.run(
                argv,
                env=self._env,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RexTransportError(
                "rex_timeout_in_doubt",
                method,
                f"rex api call {method} timed out after {self.timeout_seconds}s.",
                retryable=True,
            ) from exc
        except OSError as exc:
            raise RexTransportError(
                "rex_unavailable",
                method,
                f"Could not execute {self.rex_bin!r} for {method}: {exc}",
                retryable=False,
            ) from exc

        if proc.returncode != 0:
            raw_err = (proc.stderr or proc.stdout).strip()
            reason = clip_chars(raw_err, _REASON_CHARS_MAX) or f"rex exited {proc.returncode}"
            code, retryable = _classify_cli_failure(proc.returncode, raw_err)
            raise RexTransportError(
                code,
                method,
                f"{method} failed (exit {proc.returncode}): {reason}",
                retryable=retryable,
                returncode=proc.returncode,
            )

        try:
            parsed = json.loads(proc.stdout)
        except ValueError as exc:
            raise RexTransportError(
                "rex_invalid_json_in_doubt",
                method,
                f"{method} returned malformed JSON.",
                retryable=True,
            ) from exc
        if not isinstance(parsed, dict):
            raise RexTransportError(
                "rex_invalid_json_in_doubt",
                method,
                f"{method} reply was not a JSON object.",
                retryable=True,
            )
        return parsed


def _require_int_field(reply: Mapping[str, Any], field: str, *, stage: str) -> int:
    value = reply.get(field)
    if type(value) is not int or value < 0:
        raise RexTransportError(
            "invalid_response", stage, f"{stage} response missing non-negative integer {field!r}."
        )
    return value


def _require_str_field(reply: Mapping[str, Any], field: str, *, stage: str) -> str:
    value = reply.get(field)
    if not isinstance(value, str) or not value:
        raise RexTransportError(
            "invalid_response", stage, f"{stage} response missing non-empty string {field!r}."
        )
    return value


def _normalize_kinds(kinds: str | Sequence[str]) -> list[str]:
    if isinstance(kinds, str):
        items = [kinds]
    elif isinstance(kinds, Sequence) and not isinstance(kinds, (bytes, bytearray)):
        items = list(kinds)
    else:
        raise RexLayerValidationError(
            "invalid_kinds",
            "target.resolve",
            "kinds must be a non-empty sequence of target kind names.",
        )
    if not items:
        raise RexLayerValidationError(
            "invalid_kinds", "target.resolve", "kinds must contain at least one kind."
        )
    valid_names = {item.value for item in TargetKind}
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in items:
        name = raw.value if isinstance(raw, TargetKind) else raw
        if not isinstance(name, str) or name not in valid_names:
            raise RexLayerValidationError(
                "invalid_kinds",
                "target.resolve",
                f"Unknown target kind {raw!r}; expected one of {sorted(valid_names)}.",
            )
        if name in seen:
            raise RexLayerValidationError(
                "invalid_kinds",
                "target.resolve",
                f"Duplicate target kind {name!r} in kinds.",
            )
        seen.add(name)
        normalized.append(name)
    if TargetKind.CLIENT.value in seen and len(normalized) > 1:
        raise RexLayerValidationError(
            "invalid_kinds",
            "target.resolve",
            "Target kind 'client' may only be queried on its own.",
        )
    return normalized


def _normalize_queries(queries: str | Sequence[str]) -> list[str]:
    if isinstance(queries, str):
        items = [queries]
    elif isinstance(queries, Sequence) and not isinstance(queries, (bytes, bytearray)):
        items = list(queries)
    else:
        raise RexLayerValidationError(
            "invalid_queries",
            "target.resolve",
            "queries must be a non-empty sequence of query strings.",
        )
    if not items:
        raise RexLayerValidationError(
            "invalid_queries", "target.resolve", "queries must contain at least one query."
        )
    normalized: list[str] = []
    for idx, query in enumerate(items):
        if not isinstance(query, str) or _has_control_chars(query):
            raise RexLayerValidationError(
                "invalid_queries",
                "target.resolve",
                f"queries[{idx}] must be a string without control characters.",
            )
        normalized.append(query)
    return normalized


def _normalize_scope(
    scope: Mapping[str, str] | None,
    kinds: Sequence[str],
) -> dict[str, str] | None:
    if scope is None:
        return None
    if not isinstance(scope, Mapping):
        raise RexLayerValidationError(
            "invalid_scope", "target.resolve", "scope must be a mapping."
        )
    if TargetKind.SESSION.value in kinds:
        raise RexLayerValidationError(
            "invalid_scope",
            "target.resolve",
            "scope is not allowed when kinds includes 'session'.",
        )
    unknown = set(scope.keys()) - {"session", "window"}
    if unknown:
        raise RexLayerValidationError(
            "invalid_scope",
            "target.resolve",
            f"Unknown scope keys: {sorted(unknown)}.",
        )
    cleaned: dict[str, str] = {}
    for key in ("session", "window"):
        if key in scope and scope[key] is not None:
            val = scope[key]
            if not isinstance(val, str) or not val or _has_control_chars(val):
                raise RexLayerValidationError(
                    "invalid_scope",
                    "target.resolve",
                    f"scope.{key} must be a non-empty string without control characters.",
                )
            cleaned[key] = val
    if "window" in cleaned and list(kinds) != [TargetKind.BLOCK.value]:
        raise RexLayerValidationError(
            "invalid_scope",
            "target.resolve",
            "scope.window is only allowed when kinds is ['block'].",
        )
    return cleaned or None


def _normalize_context(context: Mapping[str, str] | None) -> dict[str, str] | None:
    if context is None:
        return None
    if not isinstance(context, Mapping):
        raise RexLayerValidationError(
            "invalid_context", "target.resolve", "context must be a mapping."
        )
    unknown = set(context.keys()) - {"block_id", "session_id", "client_id"}
    if unknown:
        raise RexLayerValidationError(
            "invalid_context",
            "target.resolve",
            f"Unknown context keys: {sorted(unknown)}.",
        )
    cleaned: dict[str, str] = {}
    for key in ("block_id", "session_id", "client_id"):
        if key in context and context[key] is not None:
            val = context[key]
            if not isinstance(val, str) or not val or _has_control_chars(val):
                raise RexLayerValidationError(
                    "invalid_context",
                    "target.resolve",
                    f"context.{key} must be a non-empty string without control characters.",
                )
            cleaned[key] = val
    return cleaned or None


class RexLayerClient:
    """High-level typed client for Rex API 37 floating layers and detached blocks."""

    def __init__(
        self,
        *,
        server: str | None = None,
        rex_bin: str = "rex",
        caller: RexApiCaller | None = None,
        timeout_seconds: float = _DEFAULT_API_TIMEOUT_SECONDS,
        max_retries: int = _DEFAULT_MAX_RETRIES,
        retry_delay_seconds: float = _DEFAULT_RETRY_DELAY_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        if type(max_retries) is not int or max_retries < 0:
            raise RexLayerValidationError(
                "invalid_max_retries", "client", "max_retries must be a non-negative integer."
            )
        if isinstance(retry_delay_seconds, bool) or not isinstance(retry_delay_seconds, (int, float)) or retry_delay_seconds < 0:
            raise RexLayerValidationError(
                "invalid_retry_delay",
                "client",
                "retry_delay_seconds must be a non-negative number.",
            )
        self._caller: RexApiCaller = (
            caller
            if caller is not None
            else RexCliTransport(
                server=server,
                rex_bin=rex_bin,
                timeout_seconds=timeout_seconds,
                environ=environ,
            )
        )
        self.max_retries = max_retries
        self.retry_delay_seconds = float(retry_delay_seconds)
        self._sleep = sleep
        self._cached_version: ServerVersion | None = None

    def call(
        self,
        method: str,
        args: Mapping[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        return self._caller(method, args, session_id)

    def server_version(self, *, refresh: bool = False) -> ServerVersion:
        if self._cached_version is not None and not refresh:
            return self._cached_version
        reply = self.call("server.version", None)
        version = ServerVersion.from_dict(reply)
        self._cached_version = version
        return version

    def require_floating_layers_supported(
        self,
        *,
        required_revision: int = FLOATING_LAYERS_API_REVISION,
        refresh: bool = False,
    ) -> int:
        version = self.server_version(refresh=refresh)
        return require_floating_layers_supported(
            version,
            required_revision=required_revision,
        )

    def session_view(self, session_id: str) -> dict[str, Any]:
        sid = _validate_prefixed_id(session_id, "session:", "session_id", stage="session.view")
        return self.call("session.view", {"session_id": sid}, session_id=sid)

    def list_blocks(self, session_id: str) -> tuple[BlockInfo, ...]:
        sid = _validate_prefixed_id(
            session_id, "session:", "session_id", stage="session.list_blocks"
        )
        reply = self.call("session.list_blocks", {"session_id": sid}, session_id=sid)
        raw_blocks = reply.get("blocks")
        if raw_blocks is None:
            return ()
        if not isinstance(raw_blocks, list):
            raise RexTransportError(
                "invalid_response",
                "session.list_blocks",
                "session.list_blocks response missing list 'blocks'.",
            )
        return tuple(
            BlockInfo.from_dict(item, stage="session.list_blocks")
            for item in raw_blocks
            if isinstance(item, Mapping)
        )

    def open_floating_layer(
        self,
        session_id: str,
        bounds: Bounds | Sequence[float] | Mapping[str, float],
        *,
        command: Sequence[str] | None = None,
        label: str | None = None,
        window_id: str | None = None,
        flavor: str = TERMINAL_SHELL_FLAVOR,
        shell: str | None = None,
        cwd: str | None = None,
        env: Mapping[str, str | int | float | bool | None] | None = None,
        keep_open: bool | None = None,
        initial_input: str | None = None,
        layout: Mapping[str, Any] | None = None,
        focus: bool = False,
        operation_id: str | None = None,
        idempotency_key: str | None = None,
        max_retries: int | None = None,
        retry_delay_seconds: float | None = None,
        check_capability: bool = True,
    ) -> FloatingLayerResult:
        """Open a floating layer (`session.new_layer`) without stealing focus by default."""
        sid = _validate_prefixed_id(
            session_id, "session:", "session_id", stage="session.new_layer"
        )
        wid = (
            _validate_prefixed_id(window_id, "window:", "window_id", stage="session.new_layer")
            if window_id is not None
            else None
        )
        valid_bounds = Bounds.from_any(bounds)
        if not isinstance(focus, bool):
            raise RexLayerValidationError(
                "invalid_focus", "session.new_layer", "focus must be a boolean."
            )
        if layout is not None:
            if not isinstance(layout, Mapping) or not layout:
                raise RexLayerValidationError(
                    "invalid_layout", "session.new_layer", "layout must be a non-empty object."
                )
            resolved_layout: dict[str, Any] = dict(layout)
        else:
            resolved_layout = build_terminal_block_layout(
                flavor=flavor,
                command=command,
                label=label,
                shell=shell,
                cwd=cwd,
                env=env,
                keep_open=keep_open,
                initial_input=initial_input,
            )

        if idempotency_key is not None:
            resolved_key = validate_idempotency_key(idempotency_key, stage="session.new_layer")
        else:
            op = operation_id if operation_id is not None else f"auto-{uuid4().hex}"
            resolved_key = compute_layer_idempotency_key(
                op,
                sid,
                label,
                window_id=wid,
                bounds=valid_bounds,
            )

        retries = self.max_retries if max_retries is None else max_retries
        if type(retries) is not int or retries < 0:
            raise RexLayerValidationError(
                "invalid_max_retries",
                "session.new_layer",
                "max_retries must be a non-negative integer.",
            )
        delay = (
            self.retry_delay_seconds
            if retry_delay_seconds is None
            else float(retry_delay_seconds)
        )
        if delay < 0:
            raise RexLayerValidationError(
                "invalid_retry_delay",
                "session.new_layer",
                "retry_delay_seconds must be non-negative.",
            )

        if check_capability:
            self.require_floating_layers_supported()

        payload: dict[str, Any] = {
            "session_id": sid,
            "bounds": valid_bounds.to_list(),
            "layout": resolved_layout,
            "focus": focus,
            "idempotency_key": resolved_key,
        }
        if wid is not None:
            payload["window_id"] = wid

        attempts = 0
        while True:
            attempts += 1
            try:
                reply = self.call("session.new_layer", payload, session_id=sid)
                break
            except RexLayerError as exc:
                if not exc.retryable or attempts > retries:
                    raise
                if delay > 0:
                    self._sleep(delay)

        layer_id = _require_str_field(reply, "layer_id", stage="session.new_layer")
        raw_block_ids = reply.get("block_ids")
        if not isinstance(raw_block_ids, list) or not all(
            isinstance(item, str) and item for item in raw_block_ids
        ):
            raise RexTransportError(
                "invalid_response",
                "session.new_layer",
                "session.new_layer response missing string list 'block_ids'.",
            )
        revision = _require_int_field(reply, "revision", stage="session.new_layer")
        return FloatingLayerResult(
            layer_id=layer_id,
            block_ids=tuple(raw_block_ids),
            revision=revision,
            idempotency_key=resolved_key,
            attempts=attempts,
        )

    def float_existing_block(
        self,
        session_id: str,
        block_id: str,
        bounds: Bounds | Sequence[float] | Mapping[str, float],
        *,
        check_capability: bool = True,
    ) -> FloatBlockResult:
        sid = _validate_prefixed_id(
            session_id, "session:", "session_id", stage="session.float_block"
        )
        bid = _validate_prefixed_id(block_id, "block:", "block_id", stage="session.float_block")
        valid_bounds = Bounds.from_any(bounds)
        if check_capability:
            self.require_floating_layers_supported()
        reply = self.call(
            "session.float_block",
            {"session_id": sid, "block_id": bid, "bounds": valid_bounds.to_list()},
            session_id=sid,
        )
        return FloatBlockResult(
            layer_id=_require_str_field(reply, "layer_id", stage="session.float_block"),
            revision=_require_int_field(reply, "revision", stage="session.float_block"),
        )

    def resize_floating_layer(
        self,
        session_id: str,
        layer_id: str,
        bounds: Bounds | Sequence[float] | Mapping[str, float],
        *,
        check_capability: bool = True,
    ) -> RevisionResult:
        sid = _validate_prefixed_id(
            session_id, "session:", "session_id", stage="session.resize_layer"
        )
        lid = _validate_prefixed_id(layer_id, "layer:", "layer_id", stage="session.resize_layer")
        valid_bounds = Bounds.from_any(bounds)
        if check_capability:
            self.require_floating_layers_supported()
        reply = self.call(
            "session.resize_layer",
            {"session_id": sid, "layer_id": lid, "bounds": valid_bounds.to_list()},
            session_id=sid,
        )
        return RevisionResult(
            revision=_require_int_field(reply, "revision", stage="session.resize_layer")
        )

    def raise_floating_layer(
        self,
        session_id: str,
        layer_id: str,
        relative_layer_id: str | None = None,
        *,
        check_capability: bool = True,
    ) -> RevisionResult:
        return self._reorder_layer(
            "session.raise_layer",
            session_id,
            layer_id,
            relative_layer_id,
            check_capability=check_capability,
        )

    def lower_floating_layer(
        self,
        session_id: str,
        layer_id: str,
        relative_layer_id: str | None = None,
        *,
        check_capability: bool = True,
    ) -> RevisionResult:
        return self._reorder_layer(
            "session.lower_layer",
            session_id,
            layer_id,
            relative_layer_id,
            check_capability=check_capability,
        )

    def _reorder_layer(
        self,
        method: str,
        session_id: str,
        layer_id: str,
        relative_layer_id: str | None,
        *,
        check_capability: bool,
    ) -> RevisionResult:
        sid = _validate_prefixed_id(session_id, "session:", "session_id", stage=method)
        lid = _validate_prefixed_id(layer_id, "layer:", "layer_id", stage=method)
        payload: dict[str, Any] = {"session_id": sid, "layer_id": lid}
        if relative_layer_id is not None:
            rel = _validate_prefixed_id(
                relative_layer_id, "layer:", "relative_layer_id", stage=method
            )
            if rel == lid:
                raise RexLayerValidationError(
                    "invalid_relative_layer",
                    method,
                    "relative_layer_id must differ from layer_id.",
                )
            payload["relative_layer_id"] = rel
        if check_capability:
            self.require_floating_layers_supported()
        reply = self.call(method, payload, session_id=sid)
        return RevisionResult(revision=_require_int_field(reply, "revision", stage=method))

    def set_floating_layer_state(
        self,
        session_id: str,
        layer_id: str,
        state: LayerState | str,
        *,
        focus: bool = False,
        check_capability: bool = True,
    ) -> RevisionResult:
        sid = _validate_prefixed_id(
            session_id, "session:", "session_id", stage="session.set_layer_state"
        )
        lid = _validate_prefixed_id(
            layer_id, "layer:", "layer_id", stage="session.set_layer_state"
        )
        raw_state = state.value if isinstance(state, LayerState) else state
        if raw_state not in {LayerState.NORMAL.value, LayerState.MINIMIZED.value}:
            raise RexLayerValidationError(
                "invalid_layer_state",
                "session.set_layer_state",
                f"state must be 'normal' or 'minimized' (got {state!r}).",
            )
        if not isinstance(focus, bool):
            raise RexLayerValidationError(
                "invalid_focus", "session.set_layer_state", "focus must be a boolean."
            )
        if focus and raw_state != LayerState.NORMAL.value:
            raise RexLayerValidationError(
                "invalid_layer_state_focus",
                "session.set_layer_state",
                "focus=True is only allowed when state == 'normal'.",
            )
        if check_capability:
            self.require_floating_layers_supported()
        payload: dict[str, Any] = {
            "session_id": sid,
            "layer_id": lid,
            "state": raw_state,
            "focus": focus,
        }
        reply = self.call("session.set_layer_state", payload, session_id=sid)
        return RevisionResult(
            revision=_require_int_field(reply, "revision", stage="session.set_layer_state")
        )

    def close_floating_layer(
        self,
        session_id: str,
        layer_id: str,
        *,
        check_capability: bool = True,
    ) -> RevisionResult:
        sid = _validate_prefixed_id(
            session_id, "session:", "session_id", stage="session.close_layer"
        )
        lid = _validate_prefixed_id(layer_id, "layer:", "layer_id", stage="session.close_layer")
        if check_capability:
            self.require_floating_layers_supported()
        reply = self.call(
            "session.close_layer",
            {"session_id": sid, "layer_id": lid},
            session_id=sid,
        )
        return RevisionResult(
            revision=_require_int_field(reply, "revision", stage="session.close_layer")
        )

    def detach_block(
        self,
        session_id: str,
        block_id: str,
        *,
        check_capability: bool = True,
    ) -> RevisionResult:
        sid = _validate_prefixed_id(
            session_id, "session:", "session_id", stage="session.detach_block"
        )
        bid = _validate_prefixed_id(block_id, "block:", "block_id", stage="session.detach_block")
        if check_capability:
            self.require_floating_layers_supported()
        reply = self.call(
            "session.detach_block",
            {"session_id": sid, "block_id": bid},
            session_id=sid,
        )
        return RevisionResult(
            revision=_require_int_field(reply, "revision", stage="session.detach_block")
        )

    def attach_detached_block(
        self,
        session_id: str,
        block_id: str,
        anchor_block_id: str,
        *,
        direction: SplitDirection | str = SplitDirection.HORIZONTAL,
        side: SplitSide | str = SplitSide.AFTER,
        ratio: float | None = None,
        check_capability: bool = True,
    ) -> MoveBlockResult:
        sid = _validate_prefixed_id(
            session_id, "session:", "session_id", stage="session.move_block"
        )
        bid = _validate_prefixed_id(block_id, "block:", "block_id", stage="session.move_block")
        aid = _validate_prefixed_id(
            anchor_block_id, "block:", "anchor_block_id", stage="session.move_block"
        )
        if bid == aid:
            raise RexLayerValidationError(
                "invalid_move_target",
                "session.move_block",
                "block_id and anchor_block_id must differ.",
            )
        dir_str = direction.value if isinstance(direction, SplitDirection) else direction
        if dir_str not in {SplitDirection.HORIZONTAL.value, SplitDirection.VERTICAL.value}:
            raise RexLayerValidationError(
                "invalid_direction",
                "session.move_block",
                f"direction must be 'horizontal' or 'vertical' (got {direction!r}).",
            )
        side_str = side.value if isinstance(side, SplitSide) else side
        if side_str not in {SplitSide.BEFORE.value, SplitSide.AFTER.value}:
            raise RexLayerValidationError(
                "invalid_side",
                "session.move_block",
                f"side must be 'before' or 'after' (got {side!r}).",
            )
        payload: dict[str, Any] = {
            "session_id": sid,
            "block_id": bid,
            "anchor_block_id": aid,
            "direction": dir_str,
            "side": side_str,
        }
        if ratio is not None:
            ratio_val = _validate_finite_number(ratio, "ratio", stage="session.move_block")
            if ratio_val <= 0.0 or ratio_val >= 1.0:
                raise RexLayerValidationError(
                    "invalid_ratio",
                    "session.move_block",
                    f"ratio must be strictly between 0 and 1 (got {ratio_val}).",
                )
            payload["ratio"] = ratio_val

        if check_capability:
            self.require_floating_layers_supported()
        reply = self.call("session.move_block", payload, session_id=sid)
        return MoveBlockResult(
            created_split_id=_require_str_field(
                reply, "created_split_id", stage="session.move_block"
            ),
            revision=_require_int_field(reply, "revision", stage="session.move_block"),
            removed_split_id=_optional_str(reply.get("removed_split_id")),
        )

    def set_block_label(
        self,
        session_id: str,
        block_id: str,
        label: str,
        *,
        allow_empty: bool = False,
    ) -> RevisionResult:
        sid = _validate_prefixed_id(
            session_id, "session:", "session_id", stage="session.set_block_label"
        )
        bid = _validate_prefixed_id(
            block_id, "block:", "block_id", stage="session.set_block_label"
        )
        valid_label = validate_block_label(
            label, allow_empty=allow_empty, stage="session.set_block_label"
        )
        reply = self.call(
            "session.set_block_label",
            {"session_id": sid, "block_id": bid, "label": valid_label},
            session_id=sid,
        )
        return RevisionResult(
            revision=_require_int_field(reply, "revision", stage="session.set_block_label")
        )

    def describe_block(self, session_id: str, block_id: str) -> BlockDescription:
        sid = _validate_prefixed_id(
            session_id, "session:", "session_id", stage="session.describe_block"
        )
        bid = _validate_prefixed_id(
            block_id, "block:", "block_id", stage="session.describe_block"
        )
        reply = self.call(
            "session.describe_block",
            {"session_id": sid, "block_id": bid},
            session_id=sid,
        )
        return BlockDescription.from_dict(reply)

    def resolve_targets(
        self,
        kinds: str | Sequence[str],
        queries: str | Sequence[str],
        *,
        scope: Mapping[str, str] | None = None,
        context: Mapping[str, str] | None = None,
    ) -> tuple[TargetResolveEntry, ...]:
        """Call `target.resolve` and return typed entries without raising on misses/ambiguity."""
        valid_kinds = _normalize_kinds(kinds)
        valid_queries = _normalize_queries(queries)
        valid_scope = _normalize_scope(scope, valid_kinds)
        valid_context = _normalize_context(context)
        payload: dict[str, Any] = {"kinds": valid_kinds, "queries": valid_queries}
        if valid_scope is not None:
            payload["scope"] = valid_scope
        if valid_context is not None:
            payload["context"] = valid_context
        reply = self.call("target.resolve", payload, session_id=None)
        raw_results = reply.get("results")
        if not isinstance(raw_results, list) or len(raw_results) != len(valid_queries):
            raise RexTransportError(
                "invalid_response",
                "target.resolve",
                "target.resolve response did not return one result per query.",
            )
        entries: list[TargetResolveEntry] = []
        for item in raw_results:
            if not isinstance(item, Mapping):
                raise RexTransportError(
                    "invalid_response",
                    "target.resolve",
                    "target.resolve entry was not an object.",
                )
            entries.append(TargetResolveEntry.from_dict(item))
        return tuple(entries)

    def resolve_target(
        self,
        kinds: str | Sequence[str],
        queries: str | Sequence[str],
        *,
        scope: Mapping[str, str] | None = None,
        context: Mapping[str, str] | None = None,
    ) -> tuple[ResolvedTarget, ...]:
        """Call `target.resolve` and enforce unique matches, raising typed errors otherwise."""
        valid_kinds = _normalize_kinds(kinds)
        entries = self.resolve_targets(valid_kinds, queries, scope=scope, context=context)
        resolved: list[ResolvedTarget] = []
        for entry in entries:
            if entry.status == "resolved" and entry.target is not None:
                resolved.append(entry.target)
                continue
            if entry.status == "ambiguous":
                raise RexTargetAmbiguousError(
                    entry.query,
                    kinds=valid_kinds,
                    candidates=entry.candidates,
                    reason=entry.reason,
                )
            raise RexTargetNotFoundError(
                entry.query,
                kinds=valid_kinds,
                reason=entry.reason,
            )
        return tuple(resolved)

    def resolve_one_target(
        self,
        kinds: str | Sequence[str],
        query: str,
        *,
        scope: Mapping[str, str] | None = None,
        context: Mapping[str, str] | None = None,
    ) -> ResolvedTarget:
        """Resolve a single target query cleanly or raise `RexTargetNotFoundError`/`RexTargetAmbiguousError`."""
        return self.resolve_target(kinds, [query], scope=scope, context=context)[0]


def _resolve_client(
    *,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> RexLayerClient:
    if client is not None:
        return client
    return RexLayerClient(server=server, caller=caller)


def get_server_version(
    *,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> ServerVersion:
    """Fetch `server.version` from the connected Rex server."""
    return _resolve_client(client=client, server=server, caller=caller).server_version(
        refresh=True
    )


def require_floating_layers_supported(
    source: ServerVersion | Mapping[str, Any] | int | None = None,
    *,
    required_revision: int = FLOATING_LAYERS_API_REVISION,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> int:
    """Verify the Rex server supports API >= 37 floating layers or raise `RexUnsupportedCapabilityError`."""
    if source is None:
        api_revision = _resolve_client(
            client=client, server=server, caller=caller
        ).server_version().api_revision
    elif isinstance(source, ServerVersion):
        api_revision = source.api_revision
    elif isinstance(source, Mapping):
        raw_rev = source.get("api_revision", 0)
        if type(raw_rev) is not int or raw_rev < 0:
            raise RexLayerValidationError(
                "invalid_api_revision",
                "capability",
                f"Expected non-negative integer api_revision (got {raw_rev!r}).",
            )
        api_revision = raw_rev
    elif type(source) is int and source >= 0:
        api_revision = source
    else:
        raise RexLayerValidationError(
            "invalid_api_revision",
            "capability",
            f"Unsupported capability source: {type(source).__name__}.",
        )

    if api_revision < required_revision:
        raise RexUnsupportedCapabilityError(
            api_revision=api_revision,
            required_revision=required_revision,
            capability="floating_layers",
        )
    return api_revision


def open_floating_layer(
    session_id: str,
    bounds: Bounds | Sequence[float] | Mapping[str, float],
    *,
    command: Sequence[str] | None = None,
    label: str | None = None,
    window_id: str | None = None,
    flavor: str = TERMINAL_SHELL_FLAVOR,
    shell: str | None = None,
    cwd: str | None = None,
    env: Mapping[str, str | int | float | bool | None] | None = None,
    keep_open: bool | None = None,
    initial_input: str | None = None,
    layout: Mapping[str, Any] | None = None,
    focus: bool = False,
    operation_id: str | None = None,
    idempotency_key: str | None = None,
    max_retries: int | None = None,
    retry_delay_seconds: float | None = None,
    check_capability: bool = True,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> FloatingLayerResult:
    return _resolve_client(client=client, server=server, caller=caller).open_floating_layer(
        session_id,
        bounds,
        command=command,
        label=label,
        window_id=window_id,
        flavor=flavor,
        shell=shell,
        cwd=cwd,
        env=env,
        keep_open=keep_open,
        initial_input=initial_input,
        layout=layout,
        focus=focus,
        operation_id=operation_id,
        idempotency_key=idempotency_key,
        max_retries=max_retries,
        retry_delay_seconds=retry_delay_seconds,
        check_capability=check_capability,
    )


def float_existing_block(
    session_id: str,
    block_id: str,
    bounds: Bounds | Sequence[float] | Mapping[str, float],
    *,
    check_capability: bool = True,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> FloatBlockResult:
    return _resolve_client(client=client, server=server, caller=caller).float_existing_block(
        session_id, block_id, bounds, check_capability=check_capability
    )


def resize_floating_layer(
    session_id: str,
    layer_id: str,
    bounds: Bounds | Sequence[float] | Mapping[str, float],
    *,
    check_capability: bool = True,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> RevisionResult:
    return _resolve_client(client=client, server=server, caller=caller).resize_floating_layer(
        session_id, layer_id, bounds, check_capability=check_capability
    )


def raise_floating_layer(
    session_id: str,
    layer_id: str,
    relative_layer_id: str | None = None,
    *,
    check_capability: bool = True,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> RevisionResult:
    return _resolve_client(client=client, server=server, caller=caller).raise_floating_layer(
        session_id,
        layer_id,
        relative_layer_id,
        check_capability=check_capability,
    )


def lower_floating_layer(
    session_id: str,
    layer_id: str,
    relative_layer_id: str | None = None,
    *,
    check_capability: bool = True,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> RevisionResult:
    return _resolve_client(client=client, server=server, caller=caller).lower_floating_layer(
        session_id,
        layer_id,
        relative_layer_id,
        check_capability=check_capability,
    )


def set_floating_layer_state(
    session_id: str,
    layer_id: str,
    state: LayerState | str,
    *,
    focus: bool = False,
    check_capability: bool = True,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> RevisionResult:
    return _resolve_client(
        client=client, server=server, caller=caller
    ).set_floating_layer_state(
        session_id,
        layer_id,
        state,
        focus=focus,
        check_capability=check_capability,
    )


def close_floating_layer(
    session_id: str,
    layer_id: str,
    *,
    check_capability: bool = True,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> RevisionResult:
    return _resolve_client(client=client, server=server, caller=caller).close_floating_layer(
        session_id, layer_id, check_capability=check_capability
    )


def detach_block(
    session_id: str,
    block_id: str,
    *,
    check_capability: bool = True,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> RevisionResult:
    return _resolve_client(client=client, server=server, caller=caller).detach_block(
        session_id, block_id, check_capability=check_capability
    )


def attach_detached_block(
    session_id: str,
    block_id: str,
    anchor_block_id: str,
    *,
    direction: SplitDirection | str = SplitDirection.HORIZONTAL,
    side: SplitSide | str = SplitSide.AFTER,
    ratio: float | None = None,
    check_capability: bool = True,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> MoveBlockResult:
    return _resolve_client(client=client, server=server, caller=caller).attach_detached_block(
        session_id,
        block_id,
        anchor_block_id,
        direction=direction,
        side=side,
        ratio=ratio,
        check_capability=check_capability,
    )


def set_block_label(
    session_id: str,
    block_id: str,
    label: str,
    *,
    allow_empty: bool = False,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> RevisionResult:
    return _resolve_client(client=client, server=server, caller=caller).set_block_label(
        session_id, block_id, label, allow_empty=allow_empty
    )


def describe_block(
    session_id: str,
    block_id: str,
    *,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> BlockDescription:
    return _resolve_client(client=client, server=server, caller=caller).describe_block(
        session_id, block_id
    )


def list_blocks(
    session_id: str,
    *,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> tuple[BlockInfo, ...]:
    return _resolve_client(client=client, server=server, caller=caller).list_blocks(session_id)


def session_view(
    session_id: str,
    *,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> dict[str, Any]:
    return _resolve_client(client=client, server=server, caller=caller).session_view(session_id)


def resolve_targets(
    kinds: str | Sequence[str],
    queries: str | Sequence[str],
    *,
    scope: Mapping[str, str] | None = None,
    context: Mapping[str, str] | None = None,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> tuple[TargetResolveEntry, ...]:
    return _resolve_client(client=client, server=server, caller=caller).resolve_targets(
        kinds, queries, scope=scope, context=context
    )


def resolve_target(
    kinds: str | Sequence[str],
    queries: str | Sequence[str],
    *,
    scope: Mapping[str, str] | None = None,
    context: Mapping[str, str] | None = None,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> tuple[ResolvedTarget, ...]:
    return _resolve_client(client=client, server=server, caller=caller).resolve_target(
        kinds, queries, scope=scope, context=context
    )


def resolve_one_target(
    kinds: str | Sequence[str],
    query: str,
    *,
    scope: Mapping[str, str] | None = None,
    context: Mapping[str, str] | None = None,
    client: RexLayerClient | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
) -> ResolvedTarget:
    return _resolve_client(client=client, server=server, caller=caller).resolve_one_target(
        kinds, query, scope=scope, context=context
    )
