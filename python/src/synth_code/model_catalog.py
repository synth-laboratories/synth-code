"""Authoritative shared model catalog contract envelopes and pagination (SUB-611).

Defines `model/list`, `model/inspect`, `model/select`, and `model/updated` envelopes
scoped by `(provider, account, workspace, session, role)` with revision, freshness,
origin (`live`/`cached`/`bundled`), stable pagination cursors, and deterministic ordering.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .model_catalog_schema import (
    _ABSENT,
    _CURSOR_BYTES_MAX,
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    MODEL_CATALOG_SCHEMA_MAJOR,
    MODEL_CATALOG_SCHEMA_VERSION,
    AuthoritySource,
    AvailabilityReason,
    CatalogFreshness,
    CatalogOrigin,
    CatalogUpdateReason,
    FundingSource,
    ListFault,
    Modality,
    ModelCatalogError,
    ModelCatalogErrorCode,
    ModelLifecycle,
    ReasoningEffort,
    SelectionApplyTiming,
    ServiceTier,
    SupportState,
    check_mapping,
    check_nonempty_str,
    check_op,
    check_timestamp,
    opt_enum,
    opt_int,
    opt_str,
    req_bool,
    req_enum,
    req_str,
    validate_schema_version,
)
from .model_catalog_types import (
    CatalogScope,
    CommercialMetadata,
    DispatchAuthorization,
    EffortSupport,
    FeatureSupport,
    ModalitySupport,
    ModelCatalogEntry,
    ModelIdentity,
    ModelLimits,
    PickerVisibility,
    PriceUnits,
    PrivacyPolicyRef,
    RetirementMetadata,
    ServiceTierSupport,
    parse_plugin_model_advertisement,
)

__all__ = [
    "DEFAULT_PAGE_LIMIT",
    "MAX_PAGE_LIMIT",
    "MODEL_CATALOG_SCHEMA_MAJOR",
    "MODEL_CATALOG_SCHEMA_VERSION",
    "AuthoritySource",
    "AvailabilityReason",
    "CatalogFreshness",
    "CatalogOrigin",
    "CatalogScope",
    "CatalogUpdateReason",
    "CommercialMetadata",
    "DispatchAuthorization",
    "EffortSupport",
    "FeatureSupport",
    "FundingSource",
    "ListFault",
    "Modality",
    "ModalitySupport",
    "ModelCatalogEntry",
    "ModelCatalogError",
    "ModelCatalogErrorCode",
    "ModelIdentity",
    "ModelInspectRequest",
    "ModelInspectResponse",
    "ModelLifecycle",
    "ModelLimits",
    "ModelListRequest",
    "ModelListResponse",
    "ModelSelectRequest",
    "ModelSelectResponse",
    "ModelUpdatedEvent",
    "PickerVisibility",
    "PriceUnits",
    "PrivacyPolicyRef",
    "ReasoningEffort",
    "RetirementMetadata",
    "SelectionApplyTiming",
    "ServiceTier",
    "ServiceTierSupport",
    "SupportState",
    "authorize_and_select",
    "decode_cursor",
    "degrade_for_older_client",
    "encode_cursor",
    "paginate_catalog_entries",
    "parse_plugin_model_advertisement",
]


def encode_cursor(revision: str, sort_key: tuple[str, int, int, str]) -> str:
    raw = json.dumps({"r": revision, "k": list(sort_key)}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_cursor(cursor: str, *, expected_revision: str) -> tuple[str, int, int, str]:
    if not isinstance(cursor, str) or not cursor or len(cursor) > _CURSOR_BYTES_MAX:
        raise ModelCatalogError(
            ModelCatalogErrorCode.INVALID_CURSOR, "cursor", "must be bounded non-empty string"
        )
    try:
        decoded = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ModelCatalogError(
            ModelCatalogErrorCode.INVALID_CURSOR, "cursor", "malformed cursor encoding"
        ) from exc
    if not isinstance(decoded, Mapping) or set(decoded.keys()) != {"r", "k"}:
        raise ModelCatalogError(
            ModelCatalogErrorCode.INVALID_CURSOR, "cursor", "malformed cursor structure"
        )
    if decoded["r"] != expected_revision:
        raise ModelCatalogError(
            ModelCatalogErrorCode.REVISION_MISMATCH,
            "cursor",
            f"cursor revision {decoded['r']!r} != catalog revision {expected_revision!r}",
        )
    key = decoded["k"]
    if (
        not isinstance(key, list)
        or len(key) != 4
        or not isinstance(key[0], str)
        or type(key[1]) is not int
        or type(key[2]) is not int
        or not isinstance(key[3], str)
    ):
        raise ModelCatalogError(ModelCatalogErrorCode.INVALID_CURSOR, "cursor", "invalid sort key")
    return (key[0], key[1], key[2], key[3])


def paginate_catalog_entries(
    entries: Sequence[ModelCatalogEntry],
    *,
    revision: str,
    provider_filter: str | None = None,
    include_hidden: bool = False,
    include_unavailable: bool = True,
    cursor: str | None = None,
    limit: int = DEFAULT_PAGE_LIMIT,
) -> tuple[tuple[ModelCatalogEntry, ...], str | None, int]:
    """Deterministically sort, deduplicate-check, filter, and paginate catalog entries."""
    if type(limit) is not int or not (1 <= limit <= MAX_PAGE_LIMIT):
        raise ModelCatalogError(
            ModelCatalogErrorCode.INVALID_VALUE, "limit", f"must be in 1..={MAX_PAGE_LIMIT}"
        )
    seen: set[tuple[str, str]] = set()
    filtered: list[ModelCatalogEntry] = []
    for entry in entries:
        key = entry.identity.canonical_key
        if key in seen:
            raise ModelCatalogError(
                ModelCatalogErrorCode.DUPLICATE_MODEL_IDENTITY, "models", f"duplicate {key!r}"
            )
        seen.add(key)
        if provider_filter is not None and entry.identity.provider_id != provider_filter:
            continue
        if not include_hidden and entry.visibility.hidden:
            continue
        if not include_unavailable and not entry.authorization.authorized:
            continue
        filtered.append(entry)
    ordered = sorted(filtered, key=lambda item: item.sort_key)
    total_count = len(ordered)
    if cursor is not None:
        after_key = decode_cursor(cursor, expected_revision=revision)
        ordered = [item for item in ordered if item.sort_key > after_key]
    page = tuple(ordered[:limit])
    next_cursor = encode_cursor(revision, page[-1].sort_key) if len(ordered) > limit else None
    return page, next_cursor, total_count


@dataclass(frozen=True, slots=True)
class ModelListRequest:
    scope: CatalogScope
    include_hidden: bool = False
    include_unavailable: bool = True
    cursor: str | None = None
    limit: int = DEFAULT_PAGE_LIMIT
    schema_version: str = MODEL_CATALOG_SCHEMA_VERSION
    refresh: bool = False  # Ask the provider for the account's list first.

    OP = "model/list"
    _KEYS = frozenset({
        "op",
        "schema_version",
        "scope",
        "include_hidden",
        "include_unavailable",
        "cursor",
        "limit",
        "refresh",
    })

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        if type(self.limit) is not int or not (1 <= self.limit <= MAX_PAGE_LIMIT):
            raise ModelCatalogError(
                ModelCatalogErrorCode.INVALID_VALUE, "limit", f"must be in 1..={MAX_PAGE_LIMIT}"
            )

    def to_payload(self, *, include_op: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "scope": self.scope.to_payload(),
            "include_hidden": self.include_hidden,
            "include_unavailable": self.include_unavailable,
            "cursor": self.cursor,
            "limit": self.limit,
            "refresh": self.refresh,
        }
        if include_op:
            out["op"] = self.OP
        return out

    @classmethod
    def from_payload(cls, raw: object, path: str = "model/list") -> ModelListRequest:
        d = check_mapping(raw, path, cls._KEYS)
        check_op(d, cls.OP, path)
        limit = opt_int(d, "limit", f"{path}.limit")
        return cls(
            schema_version=validate_schema_version(
                d.get("schema_version", MODEL_CATALOG_SCHEMA_VERSION), f"{path}.schema_version"
            ),
            scope=CatalogScope.from_payload(d.get("scope", {}), f"{path}.scope"),
            include_hidden=req_bool(d, "include_hidden", f"{path}.include_hidden", default=False),
            include_unavailable=req_bool(
                d, "include_unavailable", f"{path}.include_unavailable", default=True
            ),
            cursor=opt_str(d, "cursor", f"{path}.cursor", limit=_CURSOR_BYTES_MAX),
            limit=limit if limit is not None else DEFAULT_PAGE_LIMIT,
            refresh=req_bool(d, "refresh", f"{path}.refresh", default=False),
        )


@dataclass(frozen=True, slots=True)
class ModelListResponse:
    scope: CatalogScope
    revision: str
    freshness: CatalogFreshness
    origin: CatalogOrigin
    models: tuple[ModelCatalogEntry, ...]
    total_count: int
    next_cursor: str | None = None
    fault: ListFault | None = None  # Why the list is not fresh.
    observed_at: str | None = None
    expires_at: str | None = None
    schema_version: str = MODEL_CATALOG_SCHEMA_VERSION

    _KEYS = frozenset({
        "schema_version",
        "scope",
        "revision",
        "freshness",
        "origin",
        "fault",
        "observed_at",
        "expires_at",
        "models",
        "next_cursor",
        "total_count",
    })

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        check_nonempty_str(self.revision, "revision")
        check_timestamp(self.observed_at, "observed_at")
        check_timestamp(self.expires_at, "expires_at")
        if type(self.total_count) is not int or self.total_count < len(self.models):
            raise ModelCatalogError(
                ModelCatalogErrorCode.INVALID_VALUE, "total_count", "must be >= len(models)"
            )
        if self.origin is not CatalogOrigin.LIVE:
            for idx, entry in enumerate(self.models):
                if entry.authorization.authorized:
                    raise ModelCatalogError(
                        ModelCatalogErrorCode.AUTHORIZATION_INVARIANT_VIOLATED,
                        f"models.{idx}.authorization.authorized",
                        f"origin={self.origin.value!r} cannot carry authorized=True",
                    )

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "scope": self.scope.to_payload(),
            "revision": self.revision,
            "freshness": self.freshness.value,
            "origin": self.origin.value,
            "observed_at": self.observed_at,
            "expires_at": self.expires_at,
            "fault": self.fault.value if self.fault is not None else None,
            "models": [m.to_payload() for m in self.models],
            "next_cursor": self.next_cursor,
            "total_count": self.total_count,
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "model/list.response") -> ModelListResponse:
        d = check_mapping(raw, path, cls._KEYS)
        raw_models = d.get("models", _ABSENT)
        if not isinstance(raw_models, list):
            code = (
                ModelCatalogErrorCode.MISSING_FIELD
                if raw_models is _ABSENT
                else ModelCatalogErrorCode.WRONG_TYPE
            )
            raise ModelCatalogError(code, f"{path}.models", "models must be an array")
        total = opt_int(d, "total_count", f"{path}.total_count", min_value=0)
        if total is None:
            raise ModelCatalogError(ModelCatalogErrorCode.MISSING_FIELD, f"{path}.total_count", "required")
        return cls(
            schema_version=validate_schema_version(d.get("schema_version"), f"{path}.schema_version"),
            scope=CatalogScope.from_payload(d.get("scope"), f"{path}.scope"),
            revision=req_str(d, "revision", f"{path}.revision"),
            freshness=req_enum(d, "freshness", f"{path}.freshness", CatalogFreshness),
            origin=req_enum(d, "origin", f"{path}.origin", CatalogOrigin),
            observed_at=check_timestamp(opt_str(d, "observed_at", f"{path}.observed_at"), f"{path}.observed_at"),
            expires_at=check_timestamp(opt_str(d, "expires_at", f"{path}.expires_at"), f"{path}.expires_at"),
            fault=opt_enum(d, "fault", f"{path}.fault", ListFault),
            models=tuple(ModelCatalogEntry.from_payload(m, f"{path}.models.{i}") for i, m in enumerate(raw_models)),
            next_cursor=opt_str(d, "next_cursor", f"{path}.next_cursor", limit=_CURSOR_BYTES_MAX),
            total_count=total,
        )


@dataclass(frozen=True, slots=True)
class ModelInspectRequest:
    scope: CatalogScope
    provider_id: str
    model_id: str
    schema_version: str = MODEL_CATALOG_SCHEMA_VERSION

    OP = "model/inspect"
    _KEYS = frozenset({"op", "schema_version", "scope", "provider_id", "model_id"})

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        check_nonempty_str(self.provider_id, "provider_id")
        check_nonempty_str(self.model_id, "model_id")

    def to_payload(self, *, include_op: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "scope": self.scope.to_payload(),
            "provider_id": self.provider_id,
            "model_id": self.model_id,
        }
        if include_op:
            out["op"] = self.OP
        return out

    @classmethod
    def from_payload(cls, raw: object, path: str = "model/inspect") -> ModelInspectRequest:
        d = check_mapping(raw, path, cls._KEYS)
        check_op(d, cls.OP, path)
        return cls(
            schema_version=validate_schema_version(
                d.get("schema_version", MODEL_CATALOG_SCHEMA_VERSION), f"{path}.schema_version"
            ),
            scope=CatalogScope.from_payload(d.get("scope", {}), f"{path}.scope"),
            provider_id=req_str(d, "provider_id", f"{path}.provider_id"),
            model_id=req_str(d, "model_id", f"{path}.model_id"),
        )


@dataclass(frozen=True, slots=True)
class ModelInspectResponse:
    scope: CatalogScope
    revision: str
    freshness: CatalogFreshness
    origin: CatalogOrigin
    model: ModelCatalogEntry
    fault: ListFault | None = None
    observed_at: str | None = None
    expires_at: str | None = None
    schema_version: str = MODEL_CATALOG_SCHEMA_VERSION

    _KEYS = frozenset({
        "schema_version",
        "scope",
        "revision",
        "freshness",
        "origin",
        "fault",
        "observed_at",
        "expires_at",
        "model",
    })

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        check_nonempty_str(self.revision, "revision")
        check_timestamp(self.observed_at, "observed_at")
        check_timestamp(self.expires_at, "expires_at")
        if self.origin is not CatalogOrigin.LIVE and self.model.authorization.authorized:
            raise ModelCatalogError(
                ModelCatalogErrorCode.AUTHORIZATION_INVARIANT_VIOLATED,
                "model.authorization.authorized",
                f"origin={self.origin.value!r} cannot authorize dispatch",
            )

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "scope": self.scope.to_payload(),
            "revision": self.revision,
            "freshness": self.freshness.value,
            "origin": self.origin.value,
            "observed_at": self.observed_at,
            "expires_at": self.expires_at,
            "fault": self.fault.value if self.fault is not None else None,
            "model": self.model.to_payload(),
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "model/inspect.response") -> ModelInspectResponse:
        d = check_mapping(raw, path, cls._KEYS)
        return cls(
            schema_version=validate_schema_version(d.get("schema_version"), f"{path}.schema_version"),
            scope=CatalogScope.from_payload(d.get("scope"), f"{path}.scope"),
            revision=req_str(d, "revision", f"{path}.revision"),
            freshness=req_enum(d, "freshness", f"{path}.freshness", CatalogFreshness),
            origin=req_enum(d, "origin", f"{path}.origin", CatalogOrigin),
            observed_at=check_timestamp(opt_str(d, "observed_at", f"{path}.observed_at"), f"{path}.observed_at"),
            expires_at=check_timestamp(opt_str(d, "expires_at", f"{path}.expires_at"), f"{path}.expires_at"),
            fault=opt_enum(d, "fault", f"{path}.fault", ListFault),
            model=ModelCatalogEntry.from_payload(d.get("model"), f"{path}.model"),
        )


@dataclass(frozen=True, slots=True)
class ModelSelectRequest:
    scope: CatalogScope
    provider_id: str
    model_id: str
    effort: ReasoningEffort | None = None
    service_tier: ServiceTier | None = None
    expected_revision: str | None = None
    preserve_history_identity: bool = True
    schema_version: str = MODEL_CATALOG_SCHEMA_VERSION

    OP = "model/select"
    _KEYS = frozenset({
        "op",
        "schema_version",
        "scope",
        "provider_id",
        "model_id",
        "effort",
        "service_tier",
        "expected_revision",
        "preserve_history_identity",
    })

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        check_nonempty_str(self.provider_id, "provider_id")
        check_nonempty_str(self.model_id, "model_id")
        if self.expected_revision is not None:
            check_nonempty_str(self.expected_revision, "expected_revision")
        if type(self.preserve_history_identity) is not bool:
            raise ModelCatalogError(
                ModelCatalogErrorCode.WRONG_TYPE, "preserve_history_identity", "must be bool"
            )

    def to_payload(self, *, include_op: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "scope": self.scope.to_payload(),
            "provider_id": self.provider_id,
            "model_id": self.model_id,
            "effort": self.effort.value if self.effort is not None else None,
            "service_tier": self.service_tier.value if self.service_tier is not None else None,
            "expected_revision": self.expected_revision,
            "preserve_history_identity": self.preserve_history_identity,
        }
        if include_op:
            out["op"] = self.OP
        return out

    @classmethod
    def from_payload(cls, raw: object, path: str = "model/select") -> ModelSelectRequest:
        d = check_mapping(raw, path, cls._KEYS)
        check_op(d, cls.OP, path)
        return cls(
            schema_version=validate_schema_version(
                d.get("schema_version", MODEL_CATALOG_SCHEMA_VERSION), f"{path}.schema_version"
            ),
            scope=CatalogScope.from_payload(d.get("scope", {}), f"{path}.scope"),
            provider_id=req_str(d, "provider_id", f"{path}.provider_id"),
            model_id=req_str(d, "model_id", f"{path}.model_id"),
            effort=opt_enum(d, "effort", f"{path}.effort", ReasoningEffort),
            service_tier=opt_enum(d, "service_tier", f"{path}.service_tier", ServiceTier),
            expected_revision=opt_str(d, "expected_revision", f"{path}.expected_revision"),
            preserve_history_identity=req_bool(
                d, "preserve_history_identity", f"{path}.preserve_history_identity", default=True
            ),
        )


@dataclass(frozen=True, slots=True)
class ModelSelectResponse:
    scope: CatalogScope
    revision: str
    provider_id: str
    model_id: str
    applied: SelectionApplyTiming
    effort: ReasoningEffort | None = None
    service_tier: ServiceTier | None = None
    previous_provider_id: str | None = None
    previous_model_id: str | None = None
    history_preserved: bool = True
    schema_version: str = MODEL_CATALOG_SCHEMA_VERSION

    _KEYS = frozenset({
        "schema_version",
        "scope",
        "revision",
        "provider_id",
        "model_id",
        "effort",
        "service_tier",
        "applied",
        "previous_provider_id",
        "previous_model_id",
        "history_preserved",
    })

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "scope": self.scope.to_payload(),
            "revision": self.revision,
            "provider_id": self.provider_id,
            "model_id": self.model_id,
            "effort": self.effort.value if self.effort is not None else None,
            "service_tier": self.service_tier.value if self.service_tier is not None else None,
            "applied": self.applied.value,
            "previous_provider_id": self.previous_provider_id,
            "previous_model_id": self.previous_model_id,
            "history_preserved": self.history_preserved,
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "model/select.response") -> ModelSelectResponse:
        d = check_mapping(raw, path, cls._KEYS)
        return cls(
            schema_version=validate_schema_version(d.get("schema_version"), f"{path}.schema_version"),
            scope=CatalogScope.from_payload(d.get("scope"), f"{path}.scope"),
            revision=req_str(d, "revision", f"{path}.revision"),
            provider_id=req_str(d, "provider_id", f"{path}.provider_id"),
            model_id=req_str(d, "model_id", f"{path}.model_id"),
            effort=opt_enum(d, "effort", f"{path}.effort", ReasoningEffort),
            service_tier=opt_enum(d, "service_tier", f"{path}.service_tier", ServiceTier),
            applied=req_enum(d, "applied", f"{path}.applied", SelectionApplyTiming),
            previous_provider_id=opt_str(d, "previous_provider_id", f"{path}.previous_provider_id"),
            previous_model_id=opt_str(d, "previous_model_id", f"{path}.previous_model_id"),
            history_preserved=req_bool(d, "history_preserved", f"{path}.history_preserved", default=True),
        )


@dataclass(frozen=True, slots=True)
class ModelUpdatedEvent:
    """Scoped catalog update notification (`model/updated`)."""

    scope: CatalogScope
    revision: str
    freshness: CatalogFreshness
    origin: CatalogOrigin
    observed_at: str
    reason: CatalogUpdateReason
    previous_revision: str | None = None
    expires_at: str | None = None
    added: tuple[ModelIdentity, ...] = ()
    removed: tuple[ModelIdentity, ...] = ()
    changed: tuple[ModelIdentity, ...] = ()
    schema_version: str = MODEL_CATALOG_SCHEMA_VERSION

    OP = "model/updated"
    _KEYS = frozenset({
        "op",
        "schema_version",
        "scope",
        "revision",
        "previous_revision",
        "freshness",
        "origin",
        "observed_at",
        "expires_at",
        "reason",
        "added",
        "removed",
        "changed",
    })

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        check_nonempty_str(self.revision, "revision")
        if self.previous_revision is not None:
            check_nonempty_str(self.previous_revision, "previous_revision")
        check_timestamp(self.observed_at, "observed_at")
        check_timestamp(self.expires_at, "expires_at")

    def to_payload(self, *, include_op: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "scope": self.scope.to_payload(),
            "revision": self.revision,
            "previous_revision": self.previous_revision,
            "freshness": self.freshness.value,
            "origin": self.origin.value,
            "observed_at": self.observed_at,
            "expires_at": self.expires_at,
            "reason": self.reason.value,
            "added": [i.to_payload() for i in self.added],
            "removed": [i.to_payload() for i in self.removed],
            "changed": [i.to_payload() for i in self.changed],
        }
        if include_op:
            out["op"] = self.OP
        return out

    @classmethod
    def from_payload(cls, raw: object, path: str = "model/updated") -> ModelUpdatedEvent:
        d = check_mapping(raw, path, cls._KEYS)
        check_op(d, cls.OP, path)

        def _ids(field: str) -> tuple[ModelIdentity, ...]:
            items = d.get(field, [])
            if not isinstance(items, list):
                raise ModelCatalogError(ModelCatalogErrorCode.WRONG_TYPE, f"{path}.{field}", "array")
            return tuple(ModelIdentity.from_payload(x, f"{path}.{field}.{i}") for i, x in enumerate(items))

        observed = req_str(d, "observed_at", f"{path}.observed_at")
        return cls(
            schema_version=validate_schema_version(d.get("schema_version"), f"{path}.schema_version"),
            scope=CatalogScope.from_payload(d.get("scope"), f"{path}.scope"),
            revision=req_str(d, "revision", f"{path}.revision"),
            previous_revision=opt_str(d, "previous_revision", f"{path}.previous_revision"),
            freshness=req_enum(d, "freshness", f"{path}.freshness", CatalogFreshness),
            origin=req_enum(d, "origin", f"{path}.origin", CatalogOrigin),
            observed_at=check_timestamp(observed, f"{path}.observed_at") or observed,
            expires_at=check_timestamp(opt_str(d, "expires_at", f"{path}.expires_at"), f"{path}.expires_at"),
            reason=req_enum(d, "reason", f"{path}.reason", CatalogUpdateReason),
            added=_ids("added"),
            removed=_ids("removed"),
            changed=_ids("changed"),
        )


def authorize_and_select(
    entries: Sequence[ModelCatalogEntry],
    request: ModelSelectRequest,
    *,
    revision: str,
    origin: CatalogOrigin,
    current_selection: ModelIdentity | None = None,
    apply_timing: SelectionApplyTiming = SelectionApplyTiming.NO_THREAD,
) -> ModelSelectResponse:
    """Validate and execute `model/select` against runtime-authorized catalog entries."""
    if request.expected_revision is not None and request.expected_revision != revision:
        raise ModelCatalogError(
            ModelCatalogErrorCode.REVISION_MISMATCH,
            "expected_revision",
            f"expected revision {request.expected_revision!r}, current is {revision!r}",
        )
    entry = {e.identity.canonical_key: e for e in entries}.get((request.provider_id, request.model_id))
    if entry is None:
        raise ModelCatalogError(
            ModelCatalogErrorCode.MODEL_NOT_FOUND,
            "model_id",
            f"model {(request.provider_id, request.model_id)!r} not in scoped catalog",
        )
    if (
        origin is not CatalogOrigin.LIVE
        or not entry.authorization.authorized
        or entry.authorization.authority_source is not AuthoritySource.RUNTIME_POLICY
    ):
        raise ModelCatalogError(
            ModelCatalogErrorCode.DISPATCH_DENIED,
            "authorization",
            f"model {request.model_id!r} unavailable ({entry.authorization.availability.value})",
        )
    if request.effort is not None:
        if request.effort in entry.efforts.rejected:
            raise ModelCatalogError(
                ModelCatalogErrorCode.REJECTED_EFFORT,
                "effort",
                f"model {request.model_id!r} rejects effort {request.effort.value!r}",
            )
        if entry.efforts.supported is None or request.effort not in entry.efforts.supported:
            raise ModelCatalogError(
                ModelCatalogErrorCode.UNSUPPORTED_EFFORT,
                "effort",
                f"effort {request.effort.value!r} not supported for {request.model_id!r}",
            )
    if request.service_tier is not None and (
        entry.service_tiers.supported is None
        or request.service_tier not in entry.service_tiers.supported
    ):
        raise ModelCatalogError(
            ModelCatalogErrorCode.UNSUPPORTED_SERVICE_TIER,
            "service_tier",
            f"service_tier {request.service_tier.value!r} not supported for {request.model_id!r}",
        )
    return ModelSelectResponse(
        scope=request.scope,
        revision=revision,
        provider_id=entry.identity.provider_id,
        model_id=entry.identity.model_id,
        effort=request.effort,
        service_tier=request.service_tier,
        applied=apply_timing,
        previous_provider_id=current_selection.provider_id if current_selection else None,
        previous_model_id=current_selection.model_id if current_selection else None,
        history_preserved=request.preserve_history_identity,
    )


def degrade_for_older_client(entry: ModelCatalogEntry) -> dict[str, Any]:
    """Project a v1 catalog entry into legacy picker shape without coercing unknown values."""
    efforts = [e.value for e in entry.efforts.supported] if entry.efforts.supported is not None else []
    tiers = (
        {t.value: ("default" if t is ServiceTier.STANDARD else t.value) for t in entry.service_tiers.supported}
        if entry.service_tiers.supported is not None
        else {}
    )
    return {
        "provider_id": entry.identity.provider_id,
        "model_id": entry.identity.model_id,
        "label": entry.display_name,
        "efforts": efforts,
        "default": entry.efforts.default.value if entry.efforts.default is not None else None,
        "tier": entry.service_tiers.default.value if entry.service_tiers.default is not None else None,
        "service_tiers": tiers,
        "max_output_tokens": entry.limits.max_output_tokens,
        "wire_max_output_tokens": entry.limits.wire_enforces_output_limit is SupportState.SUPPORTED,
        "hidden": entry.visibility.hidden,
        "lifecycle": entry.visibility.lifecycle.value,
        "authorized": entry.authorization.authorized,
        "availability": entry.authorization.availability.value,
    }
