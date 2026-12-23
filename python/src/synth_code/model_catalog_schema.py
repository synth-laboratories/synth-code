"""Schema constants, typed errors, enums, and strict boundary validators for model catalogs."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import Any, TypeVar

from .limits import LIMITS

__all__ = [
    "DEFAULT_PAGE_LIMIT",
    "MAX_PAGE_LIMIT",
    "MODEL_CATALOG_SCHEMA_MAJOR",
    "MODEL_CATALOG_SCHEMA_VERSION",
    "AuthoritySource",
    "AvailabilityReason",
    "CatalogFreshness",
    "CatalogOrigin",
    "CatalogUpdateReason",
    "FundingSource",
    "Modality",
    "ModelCatalogError",
    "ModelCatalogErrorCode",
    "ModelLifecycle",
    "ReasoningEffort",
    "SelectionApplyTiming",
    "ServiceTier",
    "SupportState",
]

MODEL_CATALOG_SCHEMA_VERSION = "synth.model-catalog.v1"
MODEL_CATALOG_SCHEMA_MAJOR = 1
DEFAULT_PAGE_LIMIT = 50
MAX_PAGE_LIMIT = 200
_IDENTIFIER_MAX = LIMITS.wire_identifier_max
_DESCRIPTION_MAX = 4096
_CURSOR_BYTES_MAX = 2048
_ABSENT = object()
# The package supports Python 3.11, which has no `def f[E]` syntax.
E = TypeVar("E", bound=StrEnum)


class ModelCatalogErrorCode(StrEnum):
    SCHEMA_VERSION_INCOMPATIBLE = "schema_version_incompatible"
    UNKNOWN_FIELD = "unknown_field"
    MISSING_FIELD = "missing_field"
    WRONG_TYPE = "wrong_type"
    INVALID_VALUE = "invalid_value"
    INVALID_CURSOR = "invalid_cursor"
    REVISION_MISMATCH = "revision_mismatch"
    PLUGIN_AUTHORIZATION_FORBIDDEN = "plugin_authorization_forbidden"
    AUTHORIZATION_INVARIANT_VIOLATED = "authorization_invariant_violated"
    DISPATCH_DENIED = "dispatch_denied"
    MODEL_NOT_FOUND = "model_not_found"
    UNSUPPORTED_EFFORT = "unsupported_effort"
    REJECTED_EFFORT = "rejected_effort"
    UNSUPPORTED_SERVICE_TIER = "unsupported_service_tier"
    DUPLICATE_MODEL_IDENTITY = "duplicate_model_identity"


class ModelCatalogError(ValueError):
    """Typed boundary failure for model catalog parsing, validation, and selection."""

    def __init__(self, code: ModelCatalogErrorCode, path: str, detail: str) -> None:
        super().__init__(f"{code} at {path}: {detail}")
        self.code = code
        self.path = path
        self.detail = detail


class CatalogOrigin(StrEnum):
    LIVE = "live"
    CACHED = "cached"
    BUNDLED = "bundled"


class CatalogFreshness(StrEnum):
    FRESH = "fresh"
    STALE = "stale"
    EXPIRED = "expired"
    UNKNOWN = "unknown"


class ModelLifecycle(StrEnum):
    ACTIVE = "active"
    DEPRECATED = "deprecated"
    SHUT_DOWN = "shut_down"


class AvailabilityReason(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    UNHEALTHY = "unhealthy"
    EXCLUDED = "excluded"
    UPGRADE_REQUIRED = "upgrade_required"
    ALLOWANCE_EXHAUSTED = "allowance_exhausted"
    DEPRECATED = "deprecated"
    SHUT_DOWN = "shut_down"
    SIGN_IN_NEEDED = "sign_in_needed"
    # The list is built in or kept: nobody has asked the provider about this model now.
    NOT_CHECKED = "not_checked"


class ListFault(StrEnum):
    """Why the runtime has no fresh list from the provider."""

    SIGNED_OUT = "signed_out"
    NOT_ELIGIBLE = "not_eligible"
    ALLOWANCE_EXHAUSTED = "allowance_exhausted"
    RENEWAL_DUE = "renewal_due"
    UNVERIFIED_ROUTE = "unverified_route"
    ACCOUNT_CHANGED = "account_changed"
    UNREACHABLE = "unreachable"
    INVALID_LIST = "invalid_list"
    DAMAGED = "damaged"


class AuthoritySource(StrEnum):
    RUNTIME_POLICY = "runtime_policy"
    PROVIDER_ADVISORY = "provider_advisory"


class ReasoningEffort(StrEnum):
    NONE = "none"
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


class ServiceTier(StrEnum):
    STANDARD = "standard"
    FAST = "fast"
    ULTRAFAST = "ultrafast"
    PRO = "pro"


class Modality(StrEnum):
    TEXT = "text"
    IMAGE = "image"
    AUDIO = "audio"
    VIDEO = "video"
    PDF = "pdf"


class SupportState(StrEnum):
    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class FundingSource(StrEnum):
    SYNTH_FREE = "synth_free"
    SYNTH_ALLOWANCE = "synth_allowance"
    SYNTH_PAID = "synth_paid"
    CHATGPT_SUBSCRIPTION = "chatgpt_subscription"
    BYOK = "byok"
    LOCAL = "local"
    UNKNOWN = "unknown"


class SelectionApplyTiming(StrEnum):
    IMMEDIATE = "immediate"
    NEXT_TURN = "next_turn"
    AFTER_COMPACTION = "after_compaction"
    NO_THREAD = "no_thread"


class CatalogUpdateReason(StrEnum):
    REFRESH = "refresh"
    ACCOUNT_CHANGED = "account_changed"
    GRANT_CHANGED = "grant_changed"
    PROVIDER_CHANGED = "provider_changed"
    REVOKED = "revoked"
    RETIRED = "retired"


def check_mapping(raw: object, path: str, allowed: frozenset[str]) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        raise ModelCatalogError(
            ModelCatalogErrorCode.WRONG_TYPE, path, f"expected object, got {type(raw).__name__}"
        )
    for key in raw:
        if not isinstance(key, str):
            raise ModelCatalogError(ModelCatalogErrorCode.WRONG_TYPE, path, "keys must be strings")
        if key not in allowed:
            raise ModelCatalogError(
                ModelCatalogErrorCode.UNKNOWN_FIELD, f"{path}.{key}", f"unknown field {key!r}"
            )
    return raw


def check_nonempty_str(value: object, path: str, *, limit: int = _IDENTIFIER_MAX) -> str:
    if not isinstance(value, str):
        raise ModelCatalogError(
            ModelCatalogErrorCode.WRONG_TYPE, path, f"expected string, got {type(value).__name__}"
        )
    if not value or not value.strip():
        raise ModelCatalogError(ModelCatalogErrorCode.INVALID_VALUE, path, "must be non-empty")
    if len(value) > limit:
        raise ModelCatalogError(ModelCatalogErrorCode.INVALID_VALUE, path, f"exceeds {limit} chars")
    if any(ord(ch) < 32 and ch not in ("\n", "\t") for ch in value):
        raise ModelCatalogError(
            ModelCatalogErrorCode.INVALID_VALUE, path, "contains disallowed control characters"
        )
    return value


def req_str(raw: Mapping[str, Any], key: str, path: str, *, limit: int = _IDENTIFIER_MAX) -> str:
    value = raw.get(key, _ABSENT)
    if value is _ABSENT:
        raise ModelCatalogError(ModelCatalogErrorCode.MISSING_FIELD, path, "required field missing")
    return check_nonempty_str(value, path, limit=limit)


def opt_str(
    raw: Mapping[str, Any], key: str, path: str, *, limit: int = _IDENTIFIER_MAX
) -> str | None:
    value = raw.get(key)
    return None if value is None else check_nonempty_str(value, path, limit=limit)


def check_timestamp(value: str | None, path: str) -> str | None:
    if value is None:
        return None
    checked = check_nonempty_str(value, path, limit=LIMITS.wire_timestamp_chars_max)
    try:
        datetime.fromisoformat(checked)
    except ValueError as exc:
        raise ModelCatalogError(
            ModelCatalogErrorCode.INVALID_VALUE, path, "invalid ISO-8601 timestamp"
        ) from exc
    return checked


def req_bool(raw: Mapping[str, Any], key: str, path: str, *, default: object = _ABSENT) -> bool:
    value = raw.get(key, default)
    if value is _ABSENT:
        raise ModelCatalogError(ModelCatalogErrorCode.MISSING_FIELD, path, "required bool missing")
    if type(value) is not bool:
        raise ModelCatalogError(
            ModelCatalogErrorCode.WRONG_TYPE, path, f"expected bool, got {type(value).__name__}"
        )
    return value


def opt_int(raw: Mapping[str, Any], key: str, path: str, *, min_value: int = 1) -> int | None:
    value = raw.get(key)
    if value is None:
        return None
    if type(value) is not int:
        raise ModelCatalogError(
            ModelCatalogErrorCode.WRONG_TYPE, path, f"expected int, got {type(value).__name__}"
        )
    if value < min_value:
        raise ModelCatalogError(
            ModelCatalogErrorCode.INVALID_VALUE, path, f"must be >= {min_value}, got {value}"
        )
    return value


def req_enum(
    raw: Mapping[str, Any], key: str, path: str, enum_cls: type[E], *, default: object = _ABSENT
) -> E:
    value = raw.get(key, default)
    if value is _ABSENT:
        raise ModelCatalogError(ModelCatalogErrorCode.MISSING_FIELD, path, "required enum missing")
    if isinstance(value, enum_cls):
        return value
    if not isinstance(value, str):
        raise ModelCatalogError(
            ModelCatalogErrorCode.WRONG_TYPE, path, f"expected string, got {type(value).__name__}"
        )
    try:
        return enum_cls(value)
    except ValueError as exc:
        raise ModelCatalogError(
            ModelCatalogErrorCode.INVALID_VALUE, path, f"unrecognized {enum_cls.__name__} {value!r}"
        ) from exc


def opt_enum(
    raw: Mapping[str, Any], key: str, path: str, enum_cls: type[E]
) -> E | None:
    return None if raw.get(key) is None else req_enum(raw, key, path, enum_cls)


def opt_enum_tuple(
    raw: Mapping[str, Any], key: str, path: str, enum_cls: type[E]
) -> tuple[E, ...] | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise ModelCatalogError(
            ModelCatalogErrorCode.WRONG_TYPE, path, f"expected array, got {type(value).__name__}"
        )
    items: list[E] = []
    seen: set[E] = set()
    for idx, item in enumerate(value):
        item_path = f"{path}.{idx}"
        if isinstance(item, enum_cls):
            member = item
        elif isinstance(item, str):
            try:
                member = enum_cls(item)
            except ValueError as exc:
                raise ModelCatalogError(
                    ModelCatalogErrorCode.INVALID_VALUE,
                    item_path,
                    f"unrecognized {enum_cls.__name__} {item!r}",
                ) from exc
        else:
            raise ModelCatalogError(
                ModelCatalogErrorCode.WRONG_TYPE, item_path, "expected string enum value"
            )
        if member in seen:
            raise ModelCatalogError(
                ModelCatalogErrorCode.INVALID_VALUE, item_path, f"duplicate value {member!r}"
            )
        seen.add(member)
        items.append(member)
    return tuple(items)


def validate_schema_version(value: object, path: str = "schema_version") -> str:
    if not isinstance(value, str):
        raise ModelCatalogError(
            ModelCatalogErrorCode.SCHEMA_VERSION_INCOMPATIBLE, path, "schema_version must be string"
        )
    prefix = "synth.model-catalog.v"
    if not value.startswith(prefix):
        raise ModelCatalogError(
            ModelCatalogErrorCode.SCHEMA_VERSION_INCOMPATIBLE,
            path,
            f"incompatible schema_version {value!r}; expected {MODEL_CATALOG_SCHEMA_VERSION!r}",
        )
    suffix = value.removeprefix(prefix)
    parts = suffix.split(".", 1)
    if not parts[0].isdigit() or int(parts[0]) != MODEL_CATALOG_SCHEMA_MAJOR:
        raise ModelCatalogError(
            ModelCatalogErrorCode.SCHEMA_VERSION_INCOMPATIBLE,
            path,
            f"unsupported major version in {value!r}; runtime supports v{MODEL_CATALOG_SCHEMA_MAJOR}",
        )
    if len(parts) == 2 and not parts[1].isdigit():
        raise ModelCatalogError(
            ModelCatalogErrorCode.SCHEMA_VERSION_INCOMPATIBLE, path, f"malformed version {value!r}"
        )
    return value


def check_op(raw: Mapping[str, Any], expected: str, path: str) -> None:
    if "op" in raw and raw["op"] != expected:
        raise ModelCatalogError(
            ModelCatalogErrorCode.INVALID_VALUE,
            f"{path}.op",
            f"expected op {expected!r}, got {raw['op']!r}",
        )
