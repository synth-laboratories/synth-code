"""Partitioned model catalog cache, ETag revalidation, and scope-fenced refresh (SUB-613).

Caches live, cached, and bundled model catalog snapshots strictly partitioned by
``(endpoint, provider, account_id, org_id, workspace_id, policy_rev, client_rev)``.
Cached and bundled entries provide display metadata only and never authorize paid
or restricted dispatch. Delayed replies from previous accounts, revoked grants, or
out-of-order pages are fenced and discarded without clobbering active focus or drafts.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

__all__ = [
    "AuthorizationState",
    "CatalogAuthorizationError",
    "CatalogCacheError",
    "CatalogCacheLimits",
    "CatalogFreshness",
    "CatalogModelEntry",
    "CatalogOrigin",
    "CatalogPage",
    "CatalogPageOrderError",
    "CatalogPartitionKey",
    "CatalogRefreshOutcome",
    "CatalogSecretError",
    "CatalogSnapshot",
    "CatalogUpdateEvent",
    "FetchResponse",
    "FetchStatus",
    "PickerDraftState",
    "RefreshDisposition",
]

_SCHEMA_VERSION = 1
_FORBIDDEN_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "authorization",
        "bearer",
        "client_secret",
        "cookie",
        "credential",
        "id_token",
        "password",
        "private_key",
        "refresh_token",
        "secret",
        "session_token",
        "token",
    }
)
_SECRET_VALUE_RE = re.compile(
    r"(?:^|\s)(?:Bearer\s+[A-Za-z0-9._\-+/=]{8,}|sk-[A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{12,}|"
    r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,})"
)


class CatalogOrigin(StrEnum):
    """Where a catalog snapshot originated."""

    LIVE = "live"
    CACHED = "cached"
    BUNDLED = "bundled"


class CatalogFreshness(StrEnum):
    """Freshness classification for a catalog snapshot."""

    FRESH = "fresh"
    STALE = "stale"
    EXPIRED = "expired"
    UNAVAILABLE = "unavailable"


class AuthorizationState(StrEnum):
    """Whether a catalog snapshot is authorized to back live model dispatch."""

    AUTHORIZED = "authorized"
    UNVERIFIED_DISPLAY_ONLY = "unverified_display_only"
    REAUTH_REQUIRED = "reauth_required"
    REVOKED = "revoked"


class FetchStatus(StrEnum):
    """Wire disposition returned by a catalog fetcher."""

    OK = "ok"
    NOT_MODIFIED = "not_modified"
    UNAUTHORIZED = "unauthorized"
    REVOKED = "revoked"
    OFFLINE = "offline"


class RefreshDisposition(StrEnum):
    """Outcome of a catalog refresh attempt."""

    UPDATED = "updated"
    REVALIDATED = "revalidated"
    DISCARDED_STALE = "discarded_stale"
    REVOKED = "revoked"
    OFFLINE_DEGRADED = "offline_degraded"


class CatalogCacheError(RuntimeError):
    """Typed base error for model catalog cache failures."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class CatalogSecretError(CatalogCacheError):
    """Raised when a catalog payload contains secret material."""

    def __init__(self, field_path: str) -> None:
        super().__init__(
            "catalog_secret_forbidden",
            f"Secret material is forbidden in model catalog cache ({field_path})",
        )
        self.field_path = field_path


class CatalogPageOrderError(CatalogCacheError):
    """Raised when paginated catalog responses arrive out of order or mismatched."""

    def __init__(self, detail: str) -> None:
        super().__init__("catalog_page_order_invalid", detail)


class CatalogAuthorizationError(CatalogCacheError):
    """Raised when dispatch requires fresh authorization not satisfied by current catalog."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        partition: CatalogPartitionKey,
        model_id: str,
    ) -> None:
        super().__init__(code, message)
        self.partition = partition
        self.model_id = model_id


def _require_non_empty(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CatalogCacheError("invalid_partition_field", f"{name} must be a non-empty string")
    if "\x00" in value or "\n" in value or "\r" in value:
        raise CatalogCacheError(
            "invalid_partition_field", f"{name} contains forbidden control characters"
        )
    return value


def _assert_no_secrets(obj: Any, path: str = "$") -> None:
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            key_str = str(key)
            normalized = key_str.lower().replace("-", "_")
            child_path = f"{path}.{key_str}"
            if normalized in _FORBIDDEN_SECRET_KEYS or normalized.endswith("_secret") or normalized.endswith("_token"):
                raise CatalogSecretError(child_path)
            _assert_no_secrets(value, child_path)
        return
    if isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_no_secrets(item, f"{path}[{idx}]")
        return
    if isinstance(obj, str) and _SECRET_VALUE_RE.search(obj):
        raise CatalogSecretError(path)


@dataclass(frozen=True, slots=True)
class CatalogCacheLimits:
    """Explicit resource and TTL bounds for catalog caching."""

    max_entry_bytes: int = 262_144
    max_entries: int = 64
    default_ttl_seconds: float = 300.0
    max_ttl_seconds: float = 3600.0
    max_models_per_entry: int = 256
    max_pages_per_refresh: int = 32

    def __post_init__(self) -> None:
        if self.max_entry_bytes <= 0:
            raise CatalogCacheError("invalid_limit", "max_entry_bytes must be positive")
        if self.max_entries <= 0:
            raise CatalogCacheError("invalid_limit", "max_entries must be positive")
        if self.default_ttl_seconds <= 0 or self.max_ttl_seconds < self.default_ttl_seconds:
            raise CatalogCacheError("invalid_limit", "invalid TTL bounds")
        if self.max_models_per_entry <= 0 or self.max_pages_per_refresh <= 0:
            raise CatalogCacheError("invalid_limit", "model and page limits must be positive")


@dataclass(frozen=True, slots=True)
class CatalogPartitionKey:
    """Strict 7-tuple partition key isolating memory and disk catalog entries."""

    endpoint: str
    provider: str
    account_id: str
    org_id: str
    workspace_id: str
    policy_rev: str
    client_rev: str

    def __post_init__(self) -> None:
        _require_non_empty("endpoint", self.endpoint)
        _require_non_empty("provider", self.provider)
        _require_non_empty("account_id", self.account_id)
        _require_non_empty("org_id", self.org_id)
        _require_non_empty("workspace_id", self.workspace_id)
        _require_non_empty("policy_rev", self.policy_rev)
        _require_non_empty("client_rev", self.client_rev)

    def as_tuple(self) -> tuple[str, str, str, str, str, str, str]:
        return (
            self.endpoint,
            self.provider,
            self.account_id,
            self.org_id,
            self.workspace_id,
            self.policy_rev,
            self.client_rev,
        )

    def digest(self) -> str:
        raw = json.dumps(self.as_tuple(), separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def to_dict(self) -> dict[str, str]:
        return {
            "endpoint": self.endpoint,
            "provider": self.provider,
            "account_id": self.account_id,
            "org_id": self.org_id,
            "workspace_id": self.workspace_id,
            "policy_rev": self.policy_rev,
            "client_rev": self.client_rev,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> CatalogPartitionKey:
        required = (
            "endpoint",
            "provider",
            "account_id",
            "org_id",
            "workspace_id",
            "policy_rev",
            "client_rev",
        )
        missing = [k for k in required if k not in payload]
        if missing:
            raise CatalogCacheError("corrupt_partition_key", f"Missing partition fields: {missing}")
        return cls(**{k: payload[k] for k in required})


@dataclass(frozen=True, slots=True)
class CatalogModelEntry:
    """One model entry inside a partitioned catalog snapshot."""

    model_id: str
    provider: str
    display_name: str
    efforts: tuple[str, ...] = ()
    default_effort: str | None = None
    service_tiers: tuple[str, ...] = ("standard",)
    requires_paid_or_restricted_auth: bool = False
    eligible: bool = False
    hidden: bool = False
    deprecated: bool = False
    availability_reason: str | None = None
    metadata: tuple[tuple[str, Any], ...] = ()

    def __post_init__(self) -> None:
        _require_non_empty("model_id", self.model_id)
        _require_non_empty("provider", self.provider)
        _require_non_empty("display_name", self.display_name)
        _assert_no_secrets(dict(self.metadata), path=f"model[{self.model_id}].metadata")

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "provider": self.provider,
            "display_name": self.display_name,
            "efforts": list(self.efforts),
            "default_effort": self.default_effort,
            "service_tiers": list(self.service_tiers),
            "requires_paid_or_restricted_auth": self.requires_paid_or_restricted_auth,
            "eligible": self.eligible,
            "hidden": self.hidden,
            "deprecated": self.deprecated,
            "availability_reason": self.availability_reason,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> CatalogModelEntry:
        _assert_no_secrets(payload, path="model")
        meta = payload.get("metadata") or {}
        if not isinstance(meta, Mapping):
            raise CatalogCacheError("corrupt_catalog_entry", "metadata must be an object")
        return cls(
            model_id=str(payload["model_id"]),
            provider=str(payload["provider"]),
            display_name=str(payload["display_name"]),
            efforts=tuple(str(e) for e in payload.get("efforts", ())),
            default_effort=(
                None if payload.get("default_effort") is None else str(payload["default_effort"])
            ),
            service_tiers=tuple(str(t) for t in payload.get("service_tiers", ("standard",))),
            requires_paid_or_restricted_auth=bool(
                payload.get("requires_paid_or_restricted_auth", False)
            ),
            eligible=bool(payload.get("eligible", False)),
            hidden=bool(payload.get("hidden", False)),
            deprecated=bool(payload.get("deprecated", False)),
            availability_reason=(
                None
                if payload.get("availability_reason") is None
                else str(payload["availability_reason"])
            ),
            metadata=tuple(sorted((str(k), v) for k, v in meta.items())),
        )


@dataclass(frozen=True, slots=True)
class CatalogPage:
    """One ordered page of a paginated catalog fetch."""

    page_index: int
    total_pages: int
    catalog_revision: str
    items: tuple[CatalogModelEntry, ...]
    etag: str | None = None

    def __post_init__(self) -> None:
        if self.page_index < 0 or self.total_pages <= 0 or self.page_index >= self.total_pages:
            raise CatalogPageOrderError(
                f"Invalid page bounds: page_index={self.page_index}, total_pages={self.total_pages}"
            )
        _require_non_empty("catalog_revision", self.catalog_revision)


@dataclass(frozen=True, slots=True)
class FetchResponse:
    """Typed result returned by a live catalog fetcher."""

    status: FetchStatus
    catalog_revision: str | None = None
    etag: str | None = None
    pages: tuple[CatalogPage, ...] = ()
    ttl_seconds: float | None = None
    error_detail: str | None = None


@dataclass(frozen=True, slots=True)
class CatalogSnapshot:
    """Immutable snapshot of models for one partition."""

    partition: CatalogPartitionKey
    origin: CatalogOrigin
    freshness: CatalogFreshness
    models: tuple[CatalogModelEntry, ...]
    catalog_revision: str
    etag: str | None
    fetched_at: float
    expires_at: float
    authorization: AuthorizationState
    scope_epoch: int
    revoked_model_ids: frozenset[str] = frozenset()
    stale_reason: str | None = None

    def model_by_id(self, model_id: str) -> CatalogModelEntry | None:
        for entry in self.models:
            if entry.model_id == model_id:
                return entry
        return None


@dataclass(frozen=True, slots=True)
class CatalogUpdateEvent:
    """Typed ``model/updated`` notification emitted strictly for the active scope."""

    partition: CatalogPartitionKey
    scope_epoch: int
    catalog_revision: str
    origin: CatalogOrigin
    model_ids: tuple[str, ...]
    emitted_at: float


@dataclass(frozen=True, slots=True)
class PickerDraftState:
    """UI focus and unsent draft preserved across refreshes, revocations, and switches."""

    focused_model_id: str | None = None
    unsent_draft: str | None = None


@dataclass(frozen=True, slots=True)
class CatalogRefreshOutcome:
    """Result returned to callers of ``ModelCatalogCache.refresh``."""

    disposition: RefreshDisposition
    snapshot: CatalogSnapshot | None
    coalesced: bool = False
    discarded_reason: str | None = None
    emitted_event: CatalogUpdateEvent | None = None


def _assemble_pages(
    pages: Sequence[CatalogPage],
    *,
    limits: CatalogCacheLimits,
) -> tuple[tuple[CatalogModelEntry, ...], str, str | None]:
    if not pages:
        raise CatalogPageOrderError("Empty page sequence for OK catalog fetch")
    if len(pages) > limits.max_pages_per_refresh:
        raise CatalogPageOrderError(
            f"Page count {len(pages)} exceeds max_pages_per_refresh={limits.max_pages_per_refresh}"
        )
    expected_total = pages[0].total_pages
    expected_rev = pages[0].catalog_revision
    etag = pages[0].etag
    if len(pages) != expected_total:
        raise CatalogPageOrderError(
            f"Incomplete page set: received {len(pages)} of expected {expected_total}"
        )
    models: list[CatalogModelEntry] = []
    seen_ids: set[str] = set()
    for expected_idx, page in enumerate(pages):
        if page.page_index != expected_idx:
            raise CatalogPageOrderError(
                f"Out-of-order page: expected index {expected_idx}, received {page.page_index}"
            )
        if page.total_pages != expected_total:
            raise CatalogPageOrderError(
                f"Inconsistent total_pages on page {expected_idx}: {page.total_pages} != {expected_total}"
            )
        if page.catalog_revision != expected_rev:
            raise CatalogPageOrderError(
                f"Mismatched catalog_revision on page {expected_idx}: "
                f"{page.catalog_revision!r} != {expected_rev!r}"
            )
        for item in page.items:
            if item.model_id in seen_ids:
                raise CatalogPageOrderError(f"Duplicate model_id {item.model_id!r} across pages")
            seen_ids.add(item.model_id)
            models.append(item)
    if len(models) > limits.max_models_per_entry:
        raise CatalogCacheError(
            "catalog_entry_too_many_models",
            f"Catalog returned {len(models)} models, max is {limits.max_models_per_entry}",
        )
    return tuple(models), expected_rev, etag
