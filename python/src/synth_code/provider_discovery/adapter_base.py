"""Abstract `ProviderDiscoveryAdapter` interface and `ProviderAdapterRegistry` (SUB-614)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
import time
from typing import Any

from ..model_capabilities import (
    AdapterSupport,
    ExecutionMode,
    ObservedWireSupport,
    ResolvedModelCapabilities,
    RoleModelPermissions,
    TransportKind,
    resolve_model_capabilities,
)
from ..model_catalog import (
    CatalogFreshness,
    CatalogOrigin,
    FundingSource,
    Modality,
    ModelCatalogEntry,
    ModelIdentity,
    ReasoningEffort,
    ServiceTier,
    SupportState,
)
from ..model_runtime.catalog_cache import (
    AuthorizationState,
    CatalogFreshness as CacheFreshness,
    CatalogOrigin as CacheOrigin,
    CatalogPage,
    CatalogPartitionKey,
    FetchResponse,
    FetchStatus,
    ModelCatalogCache,
)
from .adapter_types import (
    FeatureRefusal,
    FeatureRefusalCode,
    ProviderAuthContext,
    ProviderCatalogPayload,
    ProviderDiscoveryError,
    ProviderDiscoveryErrorCode,
    ProviderDiscoveryResult,
    ProviderWireConstraints,
    catalog_entry_from_snapshot_entry,
    iso_from_epoch,
    map_freshness,
    map_origin,
    snapshot_entry_from_catalog_entry,
)

__all__ = [
    "ProviderAdapterRegistry",
    "ProviderDiscoveryAdapter",
]


class ProviderDiscoveryAdapter(ABC):
    """Unified contract for registered provider catalog discovery and capability checks."""

    @property
    @abstractmethod
    def provider_id(self) -> str: ...

    @property
    @abstractmethod
    def transport(self) -> TransportKind: ...

    @property
    @abstractmethod
    def adapter_support(self) -> AdapterSupport: ...

    @property
    @abstractmethod
    def wire_constraints(self) -> ProviderWireConstraints: ...

    @abstractmethod
    def _fetch_live_payload(
        self, auth: ProviderAuthContext, if_none_match: str | None
    ) -> ProviderCatalogPayload: ...

    @abstractmethod
    def _parse_live_entries(
        self, auth: ProviderAuthContext, rows: Sequence[Mapping[str, Any]]
    ) -> tuple[ModelCatalogEntry, ...]: ...

    def _display_metadata_entries(
        self, auth: ProviderAuthContext
    ) -> tuple[ModelCatalogEntry, ...]:
        """Optional display-only metadata entries (never authorized for dispatch)."""
        return ()

    def _requires_paid_or_restricted_auth(self, entry: ModelCatalogEntry) -> bool:
        return entry.commercial.funding_source is not FundingSource.LOCAL

    def build_partition(self, auth: ProviderAuthContext) -> CatalogPartitionKey:
        return CatalogPartitionKey(
            endpoint=auth.endpoint,
            provider=self.provider_id,
            account_id=auth.account_id,
            org_id=auth.org_id,
            workspace_id=auth.workspace_id,
            policy_rev=auth.policy_rev,
            client_rev=auth.client_rev,
        )

    def discover(
        self,
        auth: ProviderAuthContext,
        cache: ModelCatalogCache,
        *,
        force_refresh: bool = False,
        now: float | None = None,
    ) -> ProviderDiscoveryResult:
        """Discover scoped models through `ModelCatalogCache` with ETag revalidation."""
        partition = self.build_partition(auth)
        current_time = time.time() if now is None else now
        if cache.active_partition != partition:
            cache.activate_scope(partition)

        def _cache_fetcher(
            _part: CatalogPartitionKey, etag: str | None
        ) -> FetchResponse:
            payload = self._fetch_live_payload(auth, etag)
            if payload.status != FetchStatus.OK:
                return FetchResponse(
                    status=payload.status,
                    catalog_revision=payload.catalog_revision,
                    etag=payload.etag,
                    ttl_seconds=payload.ttl_seconds,
                    error_detail=payload.error_detail,
                )
            rev = payload.catalog_revision or f"{self.provider_id}-rev-{int(current_time)}"
            parsed_entries = self._parse_live_entries(auth, payload.rows)
            cache_items = tuple(
                snapshot_entry_from_catalog_entry(
                    e, requires_paid_or_restricted_auth=self._requires_paid_or_restricted_auth(e)
                )
                for e in parsed_entries
            )
            return FetchResponse(
                status=FetchStatus.OK,
                catalog_revision=rev,
                etag=payload.etag,
                pages=(
                    CatalogPage(
                        page_index=0,
                        total_pages=1,
                        catalog_revision=rev,
                        items=cache_items,
                        etag=payload.etag,
                    ),
                ),
                ttl_seconds=payload.ttl_seconds,
            )

        outcome = cache.refresh(partition, _cache_fetcher, force=force_refresh, now=current_time)
        snapshot = outcome.snapshot
        if snapshot is None:
            display_entries = self._display_metadata_entries(auth)
            return ProviderDiscoveryResult(
                provider_id=self.provider_id,
                partition=partition,
                revision="bundled-display-only" if display_entries else "unavailable",
                etag=None,
                origin=CatalogOrigin.BUNDLED,
                freshness=CatalogFreshness.STALE if display_entries else CatalogFreshness.UNKNOWN,
                observed_at=iso_from_epoch(current_time),
                expires_at=None,
                entries=display_entries,
                adapter_support=self.adapter_support,
                wire_constraints=self.wire_constraints,
                display_only=True,
                refresh_disposition=outcome.disposition,
                error_detail=outcome.discarded_reason,
            )

        rebuilt_entries = tuple(
            catalog_entry_from_snapshot_entry(item, snapshot=snapshot)
            for item in snapshot.models
        )
        is_display_only = (
            snapshot.origin != CacheOrigin.LIVE
            or snapshot.authorization != AuthorizationState.AUTHORIZED
            or snapshot.freshness != CacheFreshness.FRESH
        )
        return ProviderDiscoveryResult(
            provider_id=self.provider_id,
            partition=partition,
            revision=snapshot.catalog_revision,
            etag=snapshot.etag,
            origin=map_origin(snapshot.origin),
            freshness=map_freshness(snapshot.freshness),
            observed_at=iso_from_epoch(snapshot.fetched_at or current_time),
            expires_at=iso_from_epoch(snapshot.expires_at) if snapshot.expires_at > 0 else None,
            entries=rebuilt_entries,
            adapter_support=self.adapter_support,
            wire_constraints=self.wire_constraints,
            display_only=is_display_only,
            refresh_disposition=outcome.disposition,
            error_detail=outcome.discarded_reason or snapshot.stale_reason,
        )

    def resolve_model(
        self,
        discovery: ProviderDiscoveryResult,
        *,
        account_id: str | None,
        role: str,
        model_id: str,
        mode: ExecutionMode = ExecutionMode.STANDARD,
        role_permissions: RoleModelPermissions | None = None,
        observed_wire_support: ObservedWireSupport | None = None,
        historical_selection: ModelIdentity | None = None,
        timestamp: str | None = None,
    ) -> ResolvedModelCapabilities:
        """Resolve effective capabilities via `resolve_model_capabilities` without static allowlists."""
        if discovery.provider_id != self.provider_id:
            raise ProviderDiscoveryError(
                ProviderDiscoveryErrorCode.PROVIDER_MISMATCH,
                self.provider_id,
                f"discovery belongs to {discovery.provider_id!r}, expected {self.provider_id!r}",
            )
        return resolve_model_capabilities(
            account=account_id,
            provider=self.provider_id,
            transport=self.transport,
            revision=discovery.revision,
            role=role,
            mode=mode,
            model_id=model_id,
            account_catalog=discovery.entries,
            catalog_origin=discovery.origin,
            adapter_support=self.adapter_support,
            role_permissions=role_permissions,
            observed_wire_support=observed_wire_support,
            historical_selection=historical_selection,
            timestamp=timestamp or discovery.observed_at,
            expiry=discovery.expires_at,
        )

    def validate_wire_features(
        self,
        resolved: ResolvedModelCapabilities,
        *,
        effort: ReasoningEffort | None = None,
        service_tier: ServiceTier | None = None,
        streaming: bool = True,
        tools_enabled: bool = False,
        parallel_tool_calls: bool = False,
        modalities: Sequence[Modality] = (Modality.TEXT,),
        requested_max_output_tokens: int | None = None,
        metered_dollar_cap_micros: int | None = None,
        structured_output: bool = False,
    ) -> tuple[FeatureRefusal, ...]:
        """Validate requested turn features against resolved capabilities and wire constraints."""
        model_id = resolved.identity.model_id if resolved.identity else "<unknown>"
        refusals: list[FeatureRefusal] = []
        constraints = self.wire_constraints

        if effort is not None:
            if resolved.fixed_effort_omitted:
                refusals.append(
                    FeatureRefusal(
                        FeatureRefusalCode.EFFORT_UNSUPPORTED,
                        self.provider_id,
                        model_id,
                        "fixed effort must be omitted in persistent reasoning mode",
                    )
                )
            elif effort in resolved.rejected_efforts:
                refusals.append(
                    FeatureRefusal(
                        FeatureRefusalCode.EFFORT_REJECTED,
                        self.provider_id,
                        model_id,
                        f"model {model_id!r} explicitly rejects effort {effort.value!r}",
                    )
                )
            elif resolved.allowed_efforts is None or effort not in resolved.allowed_efforts:
                refusals.append(
                    FeatureRefusal(
                        FeatureRefusalCode.EFFORT_UNSUPPORTED,
                        self.provider_id,
                        model_id,
                        f"effort {effort.value!r} is not supported for {model_id!r} on {self.provider_id!r}",
                    )
                )

        if service_tier is not None and (
            resolved.allowed_tiers is None or service_tier not in resolved.allowed_tiers
        ):
            refusals.append(
                FeatureRefusal(
                    FeatureRefusalCode.SERVICE_TIER_UNSUPPORTED,
                    self.provider_id,
                    model_id,
                    f"service_tier {service_tier.value!r} is not supported for {model_id!r}",
                )
            )

        if constraints.requires_streaming and not streaming:
            refusals.append(
                FeatureRefusal(
                    FeatureRefusalCode.STREAMING_REQUIRED,
                    self.provider_id,
                    model_id,
                    f"provider {self.provider_id!r} requires streaming=True on this transport",
                )
            )
        elif streaming and resolved.streaming is SupportState.UNSUPPORTED:
            refusals.append(
                FeatureRefusal(
                    FeatureRefusalCode.STREAMING_UNSUPPORTED,
                    self.provider_id,
                    model_id,
                    f"model {model_id!r} does not support streaming",
                )
            )

        if tools_enabled and resolved.tool_calling is SupportState.UNSUPPORTED:
            refusals.append(
                FeatureRefusal(
                    FeatureRefusalCode.TOOLS_UNSUPPORTED,
                    self.provider_id,
                    model_id,
                    f"tool calling is not supported or not permitted for {model_id!r}",
                )
            )

        if parallel_tool_calls and resolved.affordances.parallel_tool_calls is not SupportState.SUPPORTED:
            refusals.append(
                FeatureRefusal(
                    FeatureRefusalCode.PARALLEL_TOOLS_UNSUPPORTED,
                    self.provider_id,
                    model_id,
                    f"parallel tool calls are not supported for {model_id!r} on {self.provider_id!r}",
                )
            )

        if structured_output and resolved.affordances.structured_output is not SupportState.SUPPORTED:
            refusals.append(
                FeatureRefusal(
                    FeatureRefusalCode.STRUCTURED_OUTPUT_UNSUPPORTED,
                    self.provider_id,
                    model_id,
                    f"structured output is not verified/supported for {model_id!r}",
                )
            )

        for mod in modalities:
            if resolved.allowed_modalities is None or mod not in resolved.allowed_modalities:
                refusals.append(
                    FeatureRefusal(
                        FeatureRefusalCode.MODALITY_UNSUPPORTED,
                        self.provider_id,
                        model_id,
                        f"modality {mod.value!r} is not supported for {model_id!r} on {self.provider_id!r}",
                    )
                )

        if metered_dollar_cap_micros is not None and constraints.rejects_metered_dollar_cap:
            refusals.append(
                FeatureRefusal(
                    FeatureRefusalCode.METERED_CAP_UNSUPPORTED,
                    self.provider_id,
                    model_id,
                    f"provider {self.provider_id!r} rejects metered USD caps on subscription transport",
                )
            )

        if (
            requested_max_output_tokens is not None
            and resolved.limits.max_output_tokens is not None
            and constraints.enforces_max_output_tokens is SupportState.SUPPORTED
            and requested_max_output_tokens > resolved.limits.max_output_tokens
        ):
            refusals.append(
                FeatureRefusal(
                    FeatureRefusalCode.OUTPUT_LIMIT_EXCEEDED,
                    self.provider_id,
                    model_id,
                    (
                        f"requested max_output_tokens={requested_max_output_tokens} exceeds "
                        f"wire ceiling {resolved.limits.max_output_tokens}"
                    ),
                )
            )

        return tuple(refusals)


class ProviderAdapterRegistry:
    """Explicit instance-owned registry of `ProviderDiscoveryAdapter` implementations."""

    def __init__(self, adapters: Sequence[ProviderDiscoveryAdapter] = ()) -> None:
        self._adapters: dict[str, ProviderDiscoveryAdapter] = {}
        for adapter in adapters:
            self.register(adapter)

    def register(self, adapter: ProviderDiscoveryAdapter) -> None:
        if adapter.provider_id in self._adapters:
            raise ProviderDiscoveryError(
                ProviderDiscoveryErrorCode.ADAPTER_ALREADY_REGISTERED,
                adapter.provider_id,
                f"provider adapter {adapter.provider_id!r} is already registered",
            )
        self._adapters[adapter.provider_id] = adapter

    def unregister(self, provider_id: str) -> ProviderDiscoveryAdapter:
        adapter = self._adapters.pop(provider_id, None)
        if adapter is None:
            raise ProviderDiscoveryError(
                ProviderDiscoveryErrorCode.ADAPTER_NOT_REGISTERED,
                provider_id,
                f"provider adapter {provider_id!r} is not registered",
            )
        return adapter

    def get(self, provider_id: str) -> ProviderDiscoveryAdapter:
        adapter = self._adapters.get(provider_id)
        if adapter is None:
            raise ProviderDiscoveryError(
                ProviderDiscoveryErrorCode.ADAPTER_NOT_REGISTERED,
                provider_id,
                f"provider adapter {provider_id!r} is not registered",
            )
        return adapter

    def registered_provider_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._adapters))

    def discover_provider(
        self,
        provider_id: str,
        auth: ProviderAuthContext,
        cache: ModelCatalogCache,
        *,
        force_refresh: bool = False,
        now: float | None = None,
    ) -> ProviderDiscoveryResult:
        return self.get(provider_id).discover(auth, cache, force_refresh=force_refresh, now=now)
