"""Shared types, wire constraints, cache converters, and row parsers for provider discovery (SUB-614)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from ..model_capabilities import AdapterSupport
from ..model_catalog import (
    DEFAULT_PAGE_LIMIT,
    AuthoritySource,
    AvailabilityReason,
    CatalogFreshness,
    CatalogOrigin,
    CatalogScope,
    CommercialMetadata,
    DispatchAuthorization,
    EffortSupport,
    FundingSource,
    Modality,
    ModelCatalogEntry,
    ModelIdentity,
    ModelLifecycle,
    ModelLimits,
    ModelListResponse,
    PickerVisibility,
    PriceUnits,
    PrivacyPolicyRef,
    ReasoningEffort,
    RetirementMetadata,
    ServiceTier,
    ServiceTierSupport,
    SupportState,
    paginate_catalog_entries,
)
from ..model_runtime.catalog_cache import (
    AuthorizationState,
    CatalogFreshness as CacheFreshness,
    CatalogModelEntry,
    CatalogOrigin as CacheOrigin,
    CatalogPartitionKey,
    CatalogSnapshot,
    FetchStatus,
    RefreshDisposition,
)
from ..versioning import HOST_RELEASE

__all__ = [
    "CHATGPT_PROVIDER_ID",
    "DEEPSEEK_PROVIDER_ID",
    "LOCAL_PROVIDER_ID",
    "SYNTH_PROVIDER_ID",
    "FeatureRefusal",
    "FeatureRefusalCode",
    "ProviderAuthContext",
    "ProviderCatalogPayload",
    "ProviderDiscoveryError",
    "ProviderDiscoveryErrorCode",
    "ProviderDiscoveryResult",
    "ProviderWireConstraints",
    "catalog_entry_from_snapshot_entry",
    "snapshot_entry_from_catalog_entry",
]

SYNTH_PROVIDER_ID = "inkling-2-mini"
CHATGPT_PROVIDER_ID = "chatgpt-subscription"
DEEPSEEK_PROVIDER_ID = "deepseek"
LOCAL_PROVIDER_ID = "local"


class ProviderDiscoveryErrorCode(StrEnum):
    """Typed failure codes for provider adapter registration and discovery."""

    ADAPTER_NOT_REGISTERED = "adapter_not_registered"
    ADAPTER_ALREADY_REGISTERED = "adapter_already_registered"
    INVALID_ENDPOINT = "invalid_endpoint"
    INVALID_CATALOG_PAYLOAD = "invalid_catalog_payload"
    ACCOUNT_REQUIRED = "account_required"
    PROVIDER_MISMATCH = "provider_mismatch"
    CATALOG_REFRESH_FAILED = "catalog_refresh_failed"


class ProviderDiscoveryError(RuntimeError):
    """Typed error raised by provider discovery adapters and registry."""

    def __init__(
        self,
        code: ProviderDiscoveryErrorCode,
        provider_id: str,
        detail: str,
    ) -> None:
        super().__init__(f"{code} ({provider_id}): {detail}")
        self.code = code
        self.provider_id = provider_id
        self.detail = detail


class FeatureRefusalCode(StrEnum):
    """Explicit refusal codes for unsupported provider wire features or limits."""

    EFFORT_REJECTED = "effort_rejected"
    EFFORT_UNSUPPORTED = "effort_unsupported"
    SERVICE_TIER_UNSUPPORTED = "service_tier_unsupported"
    STREAMING_REQUIRED = "streaming_required"
    STREAMING_UNSUPPORTED = "streaming_unsupported"
    TOOLS_UNSUPPORTED = "tools_unsupported"
    PARALLEL_TOOLS_UNSUPPORTED = "parallel_tools_unsupported"
    STRUCTURED_OUTPUT_UNSUPPORTED = "structured_output_unsupported"
    MODALITY_UNSUPPORTED = "modality_unsupported"
    METERED_CAP_UNSUPPORTED = "metered_cap_unsupported"
    OUTPUT_LIMIT_EXCEEDED = "output_limit_exceeded"
    EXECUTION_MODE_UNSUPPORTED = "execution_mode_unsupported"


@dataclass(frozen=True, slots=True)
class FeatureRefusal:
    """One explicit provider wire/capability refusal."""

    code: FeatureRefusalCode
    provider_id: str
    model_id: str
    detail: str


@dataclass(frozen=True, slots=True)
class ProviderAuthContext:
    """Scoped identity and endpoint authority for catalog discovery (no secrets)."""

    account_id: str
    org_id: str
    workspace_id: str
    endpoint: str
    policy_rev: str = "policy-v1"
    client_rev: str = HOST_RELEASE
    plan: str | None = None
    funding_source: FundingSource = FundingSource.UNKNOWN
    active_grants: frozenset[str] = frozenset()
    authenticated: bool = True

    def __post_init__(self) -> None:
        for field_name in ("account_id", "org_id", "workspace_id", "endpoint", "policy_rev", "client_rev"):
            val = getattr(self, field_name)
            if not isinstance(val, str) or not val.strip():
                raise ProviderDiscoveryError(
                    ProviderDiscoveryErrorCode.INVALID_ENDPOINT
                    if field_name == "endpoint"
                    else ProviderDiscoveryErrorCode.ACCOUNT_REQUIRED,
                    "provider",
                    f"{field_name} must be a non-empty string",
                )


@dataclass(frozen=True, slots=True)
class ProviderWireConstraints:
    """Provider-specific wire limits and protocol requirements."""

    enforces_max_output_tokens: SupportState
    enforces_max_tool_calls: SupportState
    rejects_metered_dollar_cap: bool = False
    requires_streaming: bool = False
    store_disabled: bool = False
    wire_cap_reason: str | None = None
    step_output_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class ProviderCatalogPayload:
    """Raw typed response returned by an adapter's live discovery transport."""

    status: FetchStatus
    catalog_revision: str | None = None
    etag: str | None = None
    rows: tuple[Mapping[str, Any], ...] = ()
    ttl_seconds: float | None = None
    error_detail: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderDiscoveryResult:
    """Result of one scoped provider catalog discovery pass."""

    provider_id: str
    partition: CatalogPartitionKey
    revision: str
    etag: str | None
    origin: CatalogOrigin
    freshness: CatalogFreshness
    observed_at: str
    expires_at: str | None
    entries: tuple[ModelCatalogEntry, ...]
    adapter_support: AdapterSupport
    wire_constraints: ProviderWireConstraints
    display_only: bool
    refresh_disposition: RefreshDisposition | None = None
    error_detail: str | None = None

    def entry_for(self, model_id: str) -> ModelCatalogEntry | None:
        for entry in self.entries:
            if entry.identity.model_id == model_id:
                return entry
        return None

    def to_list_response(
        self,
        scope: CatalogScope,
        *,
        include_hidden: bool = False,
        include_unavailable: bool = True,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> ModelListResponse:
        page, next_cursor, total = paginate_catalog_entries(
            self.entries,
            revision=self.revision,
            provider_filter=self.provider_id,
            include_hidden=include_hidden,
            include_unavailable=include_unavailable,
            cursor=cursor,
            limit=limit,
        )
        return ModelListResponse(
            scope=scope,
            revision=self.revision,
            freshness=self.freshness,
            origin=self.origin,
            models=page,
            total_count=total,
            next_cursor=next_cursor,
            observed_at=self.observed_at,
            expires_at=self.expires_at,
        )


def iso_from_epoch(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat()


def map_origin(origin: CacheOrigin) -> CatalogOrigin:
    return CatalogOrigin(origin.value)


def map_freshness(freshness: CacheFreshness) -> CatalogFreshness:
    if freshness == CacheFreshness.UNAVAILABLE:
        return CatalogFreshness.UNKNOWN
    return CatalogFreshness(freshness.value)


def parse_efforts(raw: object) -> tuple[ReasoningEffort, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise ValueError(f"efforts must be a sequence, got {type(raw).__name__}")
    return tuple(item if isinstance(item, ReasoningEffort) else ReasoningEffort(str(item)) for item in raw)


def parse_tiers(raw: object) -> tuple[ServiceTier, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise ValueError(f"service_tiers must be a sequence, got {type(raw).__name__}")
    return tuple(
        item if isinstance(item, ServiceTier) else ServiceTier("standard" if str(item) == "default" else str(item))
        for item in raw
    )


def parse_modalities(raw: object) -> tuple[Modality, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise ValueError(f"modalities must be a sequence, got {type(raw).__name__}")
    return tuple(item if isinstance(item, Modality) else Modality(str(item)) for item in raw)


def parse_support_state(raw: object, default: SupportState = SupportState.UNKNOWN) -> SupportState:
    if raw is None:
        return default
    if isinstance(raw, SupportState):
        return raw
    if isinstance(raw, bool):
        return SupportState.SUPPORTED if raw else SupportState.UNSUPPORTED
    return SupportState(str(raw))


def parse_limits(
    raw: Mapping[str, Any] | None, *, wire_enforces: SupportState, default_step_tokens: int | None
) -> ModelLimits:
    data = raw if isinstance(raw, Mapping) else {}
    context_tokens = data.get("context_tokens")
    if context_tokens is None:
        context_tokens = data.get("context_window")
    auto_compaction = data.get("auto_compaction_threshold_tokens")
    if auto_compaction is None:
        auto_compaction = data.get("auto_compaction_threshold")
    return ModelLimits(
        context_tokens=context_tokens,
        max_input_tokens=data.get("max_input_tokens"),
        max_output_tokens=data.get("max_output_tokens"),
        step_output_tokens=data.get("step_output_tokens", default_step_tokens),
        auto_compaction_threshold_tokens=auto_compaction,
        long_context_threshold_tokens=data.get("long_context_threshold_tokens"),
        wire_enforces_output_limit=parse_support_state(
            data.get("wire_enforces_output_limit"), default=wire_enforces
        ),
    )


# Canonical Core / Shoal `/internal/v1/shoal/catalog` and `/v1/models` wire funding strings.
_SHOAL_WIRE_FUNDING_MAP: Mapping[str, FundingSource] = {
    "credits": FundingSource.SYNTH_PAID,
    "included_allowance": FundingSource.SYNTH_ALLOWANCE,
    "covered": FundingSource.SYNTH_FREE,
    "session_budget": FundingSource.SYNTH_PAID,
    "operator_internal": FundingSource.SYNTH_PAID,
}


def parse_funding_source(raw: object, *, default: FundingSource) -> FundingSource:
    if raw is None:
        return default
    if isinstance(raw, FundingSource):
        return raw
    normalized = str(raw).strip()
    mapped = _SHOAL_WIRE_FUNDING_MAP.get(normalized)
    if mapped is not None:
        return mapped
    return FundingSource(normalized)


def parse_commercial(
    raw: Mapping[str, Any] | None, *, default_funding: FundingSource
) -> CommercialMetadata:
    data = raw if isinstance(raw, Mapping) else {}
    funding = parse_funding_source(data.get("funding_source"), default=default_funding)
    price_raw = data.get("price_units")
    price_units = PriceUnits.from_payload(price_raw) if isinstance(price_raw, Mapping) else None
    privacy_raw = data.get("privacy_policy_ref")
    privacy_ref = PrivacyPolicyRef.from_payload(privacy_raw) if isinstance(privacy_raw, Mapping) else None
    return CommercialMetadata(
        funding_source=funding,
        price_units=price_units,
        privacy_policy_ref=privacy_ref,
    )


def parse_retirement(raw: Mapping[str, Any] | None) -> RetirementMetadata | None:
    if not isinstance(raw, Mapping):
        return None
    return RetirementMetadata.from_payload(raw)


def snapshot_entry_from_catalog_entry(
    entry: ModelCatalogEntry,
    *,
    requires_paid_or_restricted_auth: bool = True,
) -> CatalogModelEntry:
    """Convert a `ModelCatalogEntry` into a secret-free `CatalogModelEntry` for cache storage."""
    payload = entry.to_payload()
    auth_block = payload.pop("authorization")
    payload["grant_state"] = {
        "availability": auth_block["availability"],
        "authority_source": auth_block["authority_source"],
        "reason_detail": auth_block.get("reason_detail"),
        "grant_scope": auth_block.get("grant_scope"),
    }
    return CatalogModelEntry(
        model_id=entry.identity.model_id,
        provider=entry.identity.provider_id,
        display_name=entry.display_name,
        efforts=tuple(e.value for e in entry.efforts.supported) if entry.efforts.supported else (),
        default_effort=entry.efforts.default.value if entry.efforts.default else None,
        service_tiers=(
            tuple(t.value for t in entry.service_tiers.supported)
            if entry.service_tiers.supported
            else ("standard",)
        ),
        requires_paid_or_restricted_auth=requires_paid_or_restricted_auth,
        eligible=entry.authorization.authorized,
        hidden=entry.visibility.hidden,
        deprecated=entry.visibility.lifecycle is ModelLifecycle.DEPRECATED,
        availability_reason=entry.authorization.availability.value,
        metadata=(("entry_record", payload),),
    )


def catalog_entry_from_snapshot_entry(
    item: CatalogModelEntry,
    *,
    snapshot: CatalogSnapshot,
) -> ModelCatalogEntry:
    """Reconstruct a `ModelCatalogEntry` from a partitioned cache snapshot.

    Cached, bundled, expired, or revoked snapshots ALWAYS produce `authorized=False`.
    """
    meta_map = dict(item.metadata)
    raw_record = meta_map.get("entry_record")
    is_live_authorized = (
        snapshot.origin == CacheOrigin.LIVE
        and snapshot.freshness == CacheFreshness.FRESH
        and snapshot.authorization == AuthorizationState.AUTHORIZED
        and item.eligible
        and item.model_id not in snapshot.revoked_model_ids
    )
    if isinstance(raw_record, Mapping):
        grant_state = raw_record.get("grant_state")
        grant_map = grant_state if isinstance(grant_state, Mapping) else {}
        stored_avail = grant_map.get("availability", item.availability_reason or "unavailable")
        availability = (
            AvailabilityReason.AVAILABLE
            if is_live_authorized
            else (
                AvailabilityReason.UNAVAILABLE
                if stored_avail == AvailabilityReason.AVAILABLE.value
                else AvailabilityReason(str(stored_avail))
            )
        )
        reason_detail = grant_map.get("reason_detail")
        if not is_live_authorized and reason_detail is None:
            if item.model_id in snapshot.revoked_model_ids or snapshot.authorization == AuthorizationState.REVOKED:
                reason_detail = snapshot.stale_reason or "model_grant_revoked"
            elif snapshot.origin != CacheOrigin.LIVE:
                reason_detail = f"origin={snapshot.origin.value} is display metadata only"
            elif snapshot.freshness != CacheFreshness.FRESH:
                reason_detail = snapshot.stale_reason or f"snapshot_{snapshot.freshness.value}"
        stored_authority = grant_map.get("authority_source")
        if is_live_authorized:
            authority = AuthoritySource.RUNTIME_POLICY
        elif snapshot.origin != CacheOrigin.LIVE:
            authority = AuthoritySource.PROVIDER_ADVISORY
        elif stored_authority is not None:
            authority = AuthoritySource(str(stored_authority))
        else:
            authority = AuthoritySource.RUNTIME_POLICY
        rebuilt = {k: v for k, v in raw_record.items() if k != "grant_state"}
        rebuilt["authorization"] = {
            "authorized": is_live_authorized,
            "availability": availability.value,
            "authority_source": authority.value,
            "reason_detail": reason_detail,
            "grant_scope": grant_map.get("grant_scope") if is_live_authorized else None,
        }
        return ModelCatalogEntry.from_payload(rebuilt, path=f"snapshot.{item.model_id}")

    availability = AvailabilityReason.AVAILABLE if is_live_authorized else AvailabilityReason.UNAVAILABLE
    return ModelCatalogEntry(
        identity=ModelIdentity(provider_id=item.provider, model_id=item.model_id),
        display_name=item.display_name,
        visibility=PickerVisibility(
            hidden=item.hidden,
            lifecycle=ModelLifecycle.DEPRECATED if item.deprecated else ModelLifecycle.ACTIVE,
        ),
        authorization=DispatchAuthorization(
            authorized=is_live_authorized,
            availability=availability,
            authority_source=(
                AuthoritySource.RUNTIME_POLICY
                if snapshot.origin == CacheOrigin.LIVE
                else AuthoritySource.PROVIDER_ADVISORY
            ),
            reason_detail=None if is_live_authorized else (item.availability_reason or "display_only"),
        ),
        efforts=EffortSupport(
            supported=tuple(ReasoningEffort(e) for e in item.efforts) if item.efforts else None,
            default=ReasoningEffort(item.default_effort) if item.default_effort else None,
        ),
        service_tiers=ServiceTierSupport(
            supported=tuple(ServiceTier(t) for t in item.service_tiers) if item.service_tiers else None,
        ),
    )
