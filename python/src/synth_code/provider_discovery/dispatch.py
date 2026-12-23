"""Fail-closed per-turn dispatch revalidation and draft-preserving refusals (SUB-614).

Before every turn dispatch, revalidates live grants, funding source, capability
support (tools, streaming, effort, tier, modalities, wire ceilings, and long-context
budget warnings such as 272k on GPT-5.4), and catalog revision. Rejects stale,
revoked, or disallowed combinations BEFORE any charge or provider call, returning an
explicit typed `DispatchRefusal` with `preserve_draft=True` and NEVER silently
switching accounts, models, or billing.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
import time
from typing import Any

from ..model_capabilities import ExclusionReason, ObservedWireSupport, ResolvedModelCapabilities
from ..model_catalog import (
    AvailabilityReason,
    CatalogOrigin,
    FundingSource,
    Modality,
    ModelCatalogEntry,
    ModelLifecycle,
    SupportState,
)
from ..model_runtime.catalog_cache import CatalogAuthorizationError, ModelCatalogCache
from .adapters import (
    FeatureRefusal,
    FeatureRefusalCode,
    ProviderAdapterRegistry,
    ProviderAuthContext,
    ProviderDiscoveryError,
    ProviderDiscoveryResult,
    ProviderWireConstraints,
)
from .bindings import RoleBindingError, RoleBindingStore, RoleModelBinding

__all__ = [
    "BudgetWarningKind",
    "DispatchBudgetWarning",
    "DispatchOutcome",
    "DispatchPermit",
    "DispatchRefusal",
    "DispatchRefusalCode",
    "TurnDispatchRequest",
    "TurnDispatcher",
    "TurnDraft",
]


class DispatchRefusalCode(StrEnum):
    """Explicit fail-closed refusal codes emitted before any provider call or charge."""

    ADAPTER_NOT_REGISTERED = "adapter_not_registered"
    ACCOUNT_MISMATCH = "account_mismatch"
    AUTH_REQUIRED = "auth_required"
    CATALOG_UNAVAILABLE = "catalog_unavailable"
    CATALOG_NON_LIVE = "catalog_non_live"
    CATALOG_EXPIRED = "catalog_expired"
    CATALOG_REVISION_STALE = "catalog_revision_stale"
    GRANT_REVOKED = "grant_revoked"
    MODEL_REVOKED = "model_revoked"
    MODEL_NOT_IN_CATALOG = "model_not_in_catalog"
    MODEL_RETIRED = "model_retired"
    MODEL_SHUT_DOWN = "model_shut_down"
    MODEL_UNAVAILABLE = "model_unavailable"
    FUNDING_SOURCE_MISMATCH = "funding_source_mismatch"
    FUNDING_EXHAUSTED = "funding_exhausted"
    UPGRADE_REQUIRED = "upgrade_required"
    PROVIDER_UNHEALTHY = "provider_unhealthy"
    ROLE_PERMISSION_DENIED = "role_permission_denied"
    EFFORT_REJECTED = "effort_rejected"
    EFFORT_UNSUPPORTED = "effort_unsupported"
    SERVICE_TIER_UNSUPPORTED = "service_tier_unsupported"
    TOOLS_UNSUPPORTED = "tools_unsupported"
    PARALLEL_TOOLS_UNSUPPORTED = "parallel_tools_unsupported"
    STRUCTURED_OUTPUT_UNSUPPORTED = "structured_output_unsupported"
    STREAMING_UNSUPPORTED = "streaming_unsupported"
    STREAMING_REQUIRED = "streaming_required"
    MODALITY_UNSUPPORTED = "modality_unsupported"
    WIRE_LIMIT_EXCEEDED = "wire_limit_exceeded"
    METERED_CAP_UNSUPPORTED = "metered_cap_unsupported"
    EXECUTION_MODE_UNSUPPORTED = "execution_mode_unsupported"
    ALIAS_UNVERIFIED = "alias_unverified"
    LONG_CONTEXT_CONFIRMATION_REQUIRED = "long_context_confirmation_required"


class BudgetWarningKind(StrEnum):
    """Non-silent budget and wire-enforcement warnings surfaced before dispatch."""

    LONG_CONTEXT_PRICING_THRESHOLD = "long_context_pricing_threshold"
    AUTO_COMPACTION_THRESHOLD = "auto_compaction_threshold"
    OUTPUT_LIMIT_NOT_WIRE_ENFORCED = "output_limit_not_wire_enforced"


@dataclass(frozen=True, slots=True)
class DispatchBudgetWarning:
    """Budget or wire-limit warning emitted alongside a permit or refusal."""

    kind: BudgetWarningKind
    provider_id: str
    model_id: str
    estimated_tokens: int
    threshold_tokens: int
    funding_source: FundingSource
    detail: str
    long_context_input_micros_per_unit: int | None = None


@dataclass(frozen=True, slots=True)
class TurnDraft:
    """User's unsent turn draft preserved verbatim across refusals and refreshes."""

    draft_id: str
    text: str
    attachments: tuple[Modality, ...] = (Modality.TEXT,)
    focused_model_id: str | None = None


@dataclass(frozen=True, slots=True)
class TurnDispatchRequest:
    """Typed request submitted to `TurnDispatcher` before any provider call."""

    turn_id: str
    binding: RoleModelBinding
    draft: TurnDraft
    expected_funding_source: FundingSource | None = None
    tools_enabled: bool = False
    parallel_tool_calls: bool = False
    streaming: bool = True
    structured_output: bool = False
    estimated_input_tokens: int | None = None
    requested_max_output_tokens: int | None = None
    metered_dollar_cap_micros: int | None = None
    acknowledge_long_context_warning: bool = False


@dataclass(frozen=True, slots=True)
class DispatchRefusal:
    """Fail-closed typed refusal returned before any charge or provider call.

    Invariants enforced at construction:
    - `preserve_draft` is ALWAYS `True`
    - `switched_account`, `switched_model`, `switched_billing`, `charge_incurred`,
      and `provider_called` are ALWAYS `False`.
    """

    code: DispatchRefusalCode
    message: str
    provider_id: str
    account_id: str
    model_id: str
    role: str
    session_id: str
    expected_revision: str
    observed_revision: str | None
    preserved_draft: TurnDraft
    preserve_draft: bool = True
    switched_account: bool = False
    switched_model: bool = False
    switched_billing: bool = False
    charge_incurred: bool = False
    provider_called: bool = False
    warnings: tuple[DispatchBudgetWarning, ...] = ()
    detail_codes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.preserve_draft is not True:
            raise ValueError("DispatchRefusal must always preserve_draft=True")
        if (
            self.switched_account
            or self.switched_model
            or self.switched_billing
            or self.charge_incurred
            or self.provider_called
        ):
            raise ValueError("DispatchRefusal must never switch routes, call provider, or incur a charge")


@dataclass(frozen=True, slots=True)
class DispatchPermit:
    """Validated per-turn dispatch authorization handed to the provider executor."""

    turn_id: str
    binding: RoleModelBinding
    resolved_capabilities: ResolvedModelCapabilities
    funding_source: FundingSource
    catalog_revision: str
    grant_scope: str | None
    wire_constraints: ProviderWireConstraints
    warnings: tuple[DispatchBudgetWarning, ...]
    validated_at: str


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    """Result of `TurnDispatcher.dispatch_turn`."""

    admitted: bool
    permit: DispatchPermit | None = None
    refusal: DispatchRefusal | None = None
    provider_response: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.admitted:
            if self.permit is None or self.refusal is not None:
                raise ValueError("Admitted DispatchOutcome requires permit and no refusal")
        else:
            if self.refusal is None or self.permit is not None or self.provider_response is not None:
                raise ValueError("Refused DispatchOutcome requires refusal, no permit, and no provider response")


_FEATURE_TO_REFUSAL: Mapping[FeatureRefusalCode, DispatchRefusalCode] = {
    FeatureRefusalCode.EFFORT_REJECTED: DispatchRefusalCode.EFFORT_REJECTED,
    FeatureRefusalCode.EFFORT_UNSUPPORTED: DispatchRefusalCode.EFFORT_UNSUPPORTED,
    FeatureRefusalCode.SERVICE_TIER_UNSUPPORTED: DispatchRefusalCode.SERVICE_TIER_UNSUPPORTED,
    FeatureRefusalCode.STREAMING_REQUIRED: DispatchRefusalCode.STREAMING_REQUIRED,
    FeatureRefusalCode.STREAMING_UNSUPPORTED: DispatchRefusalCode.STREAMING_UNSUPPORTED,
    FeatureRefusalCode.TOOLS_UNSUPPORTED: DispatchRefusalCode.TOOLS_UNSUPPORTED,
    FeatureRefusalCode.PARALLEL_TOOLS_UNSUPPORTED: DispatchRefusalCode.PARALLEL_TOOLS_UNSUPPORTED,
    FeatureRefusalCode.STRUCTURED_OUTPUT_UNSUPPORTED: DispatchRefusalCode.STRUCTURED_OUTPUT_UNSUPPORTED,
    FeatureRefusalCode.MODALITY_UNSUPPORTED: DispatchRefusalCode.MODALITY_UNSUPPORTED,
    FeatureRefusalCode.METERED_CAP_UNSUPPORTED: DispatchRefusalCode.METERED_CAP_UNSUPPORTED,
    FeatureRefusalCode.OUTPUT_LIMIT_EXCEEDED: DispatchRefusalCode.WIRE_LIMIT_EXCEEDED,
    FeatureRefusalCode.EXECUTION_MODE_UNSUPPORTED: DispatchRefusalCode.EXECUTION_MODE_UNSUPPORTED,
}


def _availability_refusal(availability: AvailabilityReason, lifecycle: ModelLifecycle) -> DispatchRefusalCode:
    if lifecycle is ModelLifecycle.SHUT_DOWN or availability is AvailabilityReason.SHUT_DOWN:
        return DispatchRefusalCode.MODEL_SHUT_DOWN
    if lifecycle is ModelLifecycle.DEPRECATED or availability is AvailabilityReason.DEPRECATED:
        return DispatchRefusalCode.MODEL_RETIRED
    return {
        AvailabilityReason.ALLOWANCE_EXHAUSTED: DispatchRefusalCode.FUNDING_EXHAUSTED,
        AvailabilityReason.UPGRADE_REQUIRED: DispatchRefusalCode.UPGRADE_REQUIRED,
        AvailabilityReason.UNHEALTHY: DispatchRefusalCode.PROVIDER_UNHEALTHY,
        AvailabilityReason.EXCLUDED: DispatchRefusalCode.ROLE_PERMISSION_DENIED,
    }.get(availability, DispatchRefusalCode.MODEL_UNAVAILABLE)


def _exclusion_refusal(reason: ExclusionReason | None) -> DispatchRefusalCode:
    if reason is None:
        return DispatchRefusalCode.MODEL_UNAVAILABLE
    return {
        ExclusionReason.ACCOUNT_REQUIRED: DispatchRefusalCode.AUTH_REQUIRED,
        ExclusionReason.NOT_IN_ACCOUNT_CATALOG: DispatchRefusalCode.MODEL_NOT_IN_CATALOG,
        ExclusionReason.NON_LIVE_CATALOG_ORIGIN: DispatchRefusalCode.CATALOG_NON_LIVE,
        ExclusionReason.ROLE_EXCLUDED: DispatchRefusalCode.ROLE_PERMISSION_DENIED,
        ExclusionReason.MODEL_SHUT_DOWN: DispatchRefusalCode.MODEL_SHUT_DOWN,
        ExclusionReason.MODEL_DEPRECATED: DispatchRefusalCode.MODEL_RETIRED,
        ExclusionReason.ALIAS_UNVERIFIED: DispatchRefusalCode.ALIAS_UNVERIFIED,
        ExclusionReason.ALLOWANCE_EXHAUSTED: DispatchRefusalCode.FUNDING_EXHAUSTED,
        ExclusionReason.UPGRADE_REQUIRED: DispatchRefusalCode.UPGRADE_REQUIRED,
        ExclusionReason.PROVIDER_UNHEALTHY: DispatchRefusalCode.PROVIDER_UNHEALTHY,
        ExclusionReason.PERSISTENT_MODE_UNVERIFIED: DispatchRefusalCode.EXECUTION_MODE_UNSUPPORTED,
        ExclusionReason.CODE_MODE_ROLE_DENIED: DispatchRefusalCode.ROLE_PERMISSION_DENIED,
    }.get(reason, DispatchRefusalCode.MODEL_UNAVAILABLE)


def _cache_auth_refusal(code: str, entry: ModelCatalogEntry | None) -> DispatchRefusalCode:
    if code == "model_not_eligible" and entry is not None:
        return _availability_refusal(entry.authorization.availability, entry.visibility.lifecycle)
    return {
        "scope_mismatch": DispatchRefusalCode.ACCOUNT_MISMATCH,
        "grant_revoked": DispatchRefusalCode.GRANT_REVOKED,
        "model_grant_revoked": DispatchRefusalCode.MODEL_REVOKED,
        "catalog_unavailable": DispatchRefusalCode.CATALOG_UNAVAILABLE,
        "model_not_in_catalog": DispatchRefusalCode.MODEL_NOT_IN_CATALOG,
        "fresh_authorization_required": DispatchRefusalCode.CATALOG_NON_LIVE,
        "catalog_expired": DispatchRefusalCode.CATALOG_EXPIRED,
        "catalog_not_fresh": DispatchRefusalCode.CATALOG_EXPIRED,
        "stale_scope_epoch": DispatchRefusalCode.CATALOG_REVISION_STALE,
        "authorization_not_verified": DispatchRefusalCode.GRANT_REVOKED,
    }.get(code, DispatchRefusalCode.MODEL_UNAVAILABLE)


class TurnDispatcher:
    """Fail-closed per-turn validator and dispatcher across registered provider adapters."""

    def __init__(
        self,
        registry: ProviderAdapterRegistry,
        cache: ModelCatalogCache,
        bindings: RoleBindingStore,
    ) -> None:
        self._registry = registry
        self._cache = cache
        self._bindings = bindings

    def _refuse(
        self,
        request: TurnDispatchRequest,
        code: DispatchRefusalCode,
        message: str,
        *,
        observed_revision: str | None = None,
        warnings: tuple[DispatchBudgetWarning, ...] = (),
        detail_codes: tuple[str, ...] = (),
    ) -> DispatchRefusal:
        binding = request.binding
        self._cache.update_draft_state(
            focused_model_id=request.draft.focused_model_id or binding.model_id,
            unsent_draft=request.draft.text,
        )
        return DispatchRefusal(
            code=code,
            message=message,
            provider_id=binding.provider_id,
            account_id=binding.account_id,
            model_id=binding.model_id,
            role=binding.role,
            session_id=binding.session_id,
            expected_revision=binding.catalog_revision,
            observed_revision=observed_revision,
            preserved_draft=request.draft,
            preserve_draft=True,
            warnings=warnings,
            detail_codes=detail_codes,
        )

    def validate_turn(
        self,
        request: TurnDispatchRequest,
        *,
        auth: ProviderAuthContext,
        discovery: ProviderDiscoveryResult | None = None,
        live_funding_source: FundingSource | None = None,
        live_grant_scopes: frozenset[str] | None = None,
        observed_wire_support: ObservedWireSupport | None = None,
        require_long_context_confirmation: bool = False,
        now: float | None = None,
    ) -> DispatchPermit | DispatchRefusal:
        """Revalidate grants, funding, capabilities, and catalog revision before dispatch."""
        binding = request.binding
        current_time = time.time() if now is None else now

        # 1. Adapter lookup.
        try:
            adapter = self._registry.get(binding.provider_id)
        except ProviderDiscoveryError as exc:
            return self._refuse(
                request,
                DispatchRefusalCode.ADAPTER_NOT_REGISTERED,
                exc.detail,
            )

        # 2. Live authentication and account binding check (zero silent account switch).
        if not auth.authenticated:
            return self._refuse(
                request,
                DispatchRefusalCode.AUTH_REQUIRED,
                f"active credentials for {binding.provider_id!r} are not authenticated",
            )
        if auth.account_id != binding.account_id:
            return self._refuse(
                request,
                DispatchRefusalCode.ACCOUNT_MISMATCH,
                (
                    f"binding is scoped to account {binding.account_id!r}, "
                    f"but active account is {auth.account_id!r}; refusing without switching accounts"
                ),
            )

        # 3. Live catalog & cache authorization gate.
        active_discovery = (
            discovery
            if discovery is not None
            else adapter.discover(auth, self._cache, force_refresh=False, now=current_time)
        )
        if active_discovery.provider_id != binding.provider_id:
            return self._refuse(
                request,
                DispatchRefusalCode.MODEL_UNAVAILABLE,
                f"discovery provider {active_discovery.provider_id!r} != binding provider {binding.provider_id!r}",
                observed_revision=active_discovery.revision,
            )
        if active_discovery.partition.account_id != binding.account_id:
            return self._refuse(
                request,
                DispatchRefusalCode.ACCOUNT_MISMATCH,
                f"discovery account {active_discovery.partition.account_id!r} != binding account {binding.account_id!r}",
                observed_revision=active_discovery.revision,
            )
        if active_discovery.origin is not CatalogOrigin.LIVE or active_discovery.display_only:
            return self._refuse(
                request,
                DispatchRefusalCode.CATALOG_NON_LIVE,
                (
                    f"catalog origin={active_discovery.origin.value!r} is display-only "
                    "and cannot authorize live dispatch"
                ),
                observed_revision=active_discovery.revision,
            )

        entry = active_discovery.entry_for(binding.model_id)
        paid_or_restricted = (
            entry.commercial.funding_source is not FundingSource.LOCAL
            if entry is not None
            else binding.funding_source is not FundingSource.LOCAL
        )
        try:
            self._cache.require_dispatch_authorization(
                active_discovery.partition,
                binding.model_id,
                paid_or_restricted=paid_or_restricted,
                now=current_time,
            )
        except CatalogAuthorizationError as exc:
            return self._refuse(
                request,
                _cache_auth_refusal(exc.code, entry),
                exc.message,
                observed_revision=active_discovery.revision,
                detail_codes=(exc.code,),
            )

        # 4. Catalog revision check (fail closed on stale revision before charge).
        if active_discovery.revision != binding.catalog_revision:
            return self._refuse(
                request,
                DispatchRefusalCode.CATALOG_REVISION_STALE,
                (
                    f"binding targets catalog revision {binding.catalog_revision!r}, "
                    f"but live catalog is at {active_discovery.revision!r}"
                ),
                observed_revision=active_discovery.revision,
            )

        # 5. Live entry & grant scope revalidation.
        if entry is None:
            return self._refuse(
                request,
                DispatchRefusalCode.MODEL_NOT_IN_CATALOG,
                f"model {binding.model_id!r} is absent from live catalog {active_discovery.revision!r}",
                observed_revision=active_discovery.revision,
            )
        if not entry.authorization.authorized:
            return self._refuse(
                request,
                _availability_refusal(entry.authorization.availability, entry.visibility.lifecycle),
                entry.authorization.reason_detail
                or f"model {binding.model_id!r} is {entry.authorization.availability.value}",
                observed_revision=active_discovery.revision,
            )
        effective_grants = (
            live_grant_scopes
            if live_grant_scopes is not None
            else (auth.active_grants if auth.active_grants else None)
        )
        if (
            entry.authorization.grant_scope is not None
            and effective_grants is not None
            and entry.authorization.grant_scope not in effective_grants
        ):
            return self._refuse(
                request,
                DispatchRefusalCode.GRANT_REVOKED,
                (
                    f"required grant {entry.authorization.grant_scope!r} is no longer active "
                    f"for account {binding.account_id!r}"
                ),
                observed_revision=active_discovery.revision,
            )

        # 6. Funding source revalidation (zero silent billing switch).
        effective_funding = (
            live_funding_source
            if live_funding_source is not None
            else (
                entry.commercial.funding_source
                if entry.commercial.funding_source is not FundingSource.UNKNOWN
                else auth.funding_source
            )
        )
        if (
            binding.funding_source is not FundingSource.UNKNOWN
            and effective_funding is not binding.funding_source
        ):
            return self._refuse(
                request,
                DispatchRefusalCode.FUNDING_SOURCE_MISMATCH,
                (
                    f"binding requires funding_source={binding.funding_source.value!r}, "
                    f"but live funding is {effective_funding.value!r}; refusing without switching billing"
                ),
                observed_revision=active_discovery.revision,
            )
        if (
            request.expected_funding_source is not None
            and effective_funding is not request.expected_funding_source
        ):
            return self._refuse(
                request,
                DispatchRefusalCode.FUNDING_SOURCE_MISMATCH,
                (
                    f"turn requires funding_source={request.expected_funding_source.value!r}, "
                    f"but live funding is {effective_funding.value!r}; refusing without switching billing"
                ),
                observed_revision=active_discovery.revision,
            )

        # 7. Role permissions and Core capability intersection.
        try:
            descriptor = self._bindings.role_descriptor(binding.role)
        except RoleBindingError as exc:
            return self._refuse(
                request,
                DispatchRefusalCode.ROLE_PERMISSION_DENIED,
                exc.detail,
                observed_revision=active_discovery.revision,
            )

        resolved = adapter.resolve_model(
            active_discovery,
            account_id=binding.account_id,
            role=binding.role,
            model_id=binding.model_id,
            mode=binding.execution_mode,
            role_permissions=descriptor.permissions,
            observed_wire_support=observed_wire_support,
        )
        if not resolved.dispatch_authorized:
            return self._refuse(
                request,
                _exclusion_refusal(resolved.exclusion_reason),
                (
                    f"capability check excluded {binding.model_id!r} for role {binding.role!r} "
                    f"({resolved.exclusion_reason.value if resolved.exclusion_reason else 'unauthorized'})"
                ),
                observed_revision=active_discovery.revision,
            )

        # 8. Provider wire feature and constraint validation.
        feature_refusals: tuple[FeatureRefusal, ...] = adapter.validate_wire_features(
            resolved,
            effort=binding.effort,
            service_tier=binding.service_tier,
            streaming=request.streaming,
            tools_enabled=request.tools_enabled,
            parallel_tool_calls=request.parallel_tool_calls,
            modalities=request.draft.attachments,
            requested_max_output_tokens=request.requested_max_output_tokens,
            metered_dollar_cap_micros=request.metered_dollar_cap_micros,
            structured_output=request.structured_output,
        )
        if feature_refusals:
            primary = feature_refusals[0]
            return self._refuse(
                request,
                _FEATURE_TO_REFUSAL[primary.code],
                "; ".join(ref.detail for ref in feature_refusals),
                observed_revision=active_discovery.revision,
                detail_codes=tuple(ref.code.value for ref in feature_refusals),
            )

        # 9. Context limits and budget warnings (including 272k long-context pricing on GPT-5.4).
        warnings: list[DispatchBudgetWarning] = []
        est_tokens = request.estimated_input_tokens
        limits = resolved.limits
        if est_tokens is not None:
            hard_input_limit = limits.max_input_tokens or limits.context_tokens
            if hard_input_limit is not None and est_tokens > hard_input_limit:
                return self._refuse(
                    request,
                    DispatchRefusalCode.WIRE_LIMIT_EXCEEDED,
                    f"estimated_input_tokens={est_tokens} exceeds model input ceiling {hard_input_limit}",
                    observed_revision=active_discovery.revision,
                )
            if (
                limits.long_context_threshold_tokens is not None
                and est_tokens >= limits.long_context_threshold_tokens
            ):
                price_units = entry.commercial.price_units
                long_ctx_warning = DispatchBudgetWarning(
                    kind=BudgetWarningKind.LONG_CONTEXT_PRICING_THRESHOLD,
                    provider_id=binding.provider_id,
                    model_id=binding.model_id,
                    estimated_tokens=est_tokens,
                    threshold_tokens=limits.long_context_threshold_tokens,
                    funding_source=effective_funding,
                    detail=(
                        f"estimated input ({est_tokens:,} tokens) crosses long-context pricing "
                        f"threshold ({limits.long_context_threshold_tokens:,} tokens) for "
                        f"{binding.model_id} under {effective_funding.value}"
                    ),
                    long_context_input_micros_per_unit=(
                        price_units.long_context_input_micros_per_unit if price_units else None
                    ),
                )
                warnings.append(long_ctx_warning)
                if require_long_context_confirmation and not request.acknowledge_long_context_warning:
                    return self._refuse(
                        request,
                        DispatchRefusalCode.LONG_CONTEXT_CONFIRMATION_REQUIRED,
                        long_ctx_warning.detail,
                        observed_revision=active_discovery.revision,
                        warnings=tuple(warnings),
                    )
            if (
                limits.auto_compaction_threshold_tokens is not None
                and est_tokens >= limits.auto_compaction_threshold_tokens
            ):
                warnings.append(
                    DispatchBudgetWarning(
                        kind=BudgetWarningKind.AUTO_COMPACTION_THRESHOLD,
                        provider_id=binding.provider_id,
                        model_id=binding.model_id,
                        estimated_tokens=est_tokens,
                        threshold_tokens=limits.auto_compaction_threshold_tokens,
                        funding_source=effective_funding,
                        detail=(
                            f"estimated input ({est_tokens:,} tokens) meets or exceeds "
                            f"auto-compaction threshold ({limits.auto_compaction_threshold_tokens:,})"
                        ),
                    )
                )

        if (
            request.requested_max_output_tokens is not None
            and adapter.wire_constraints.enforces_max_output_tokens is SupportState.UNSUPPORTED
        ):
            warnings.append(
                DispatchBudgetWarning(
                    kind=BudgetWarningKind.OUTPUT_LIMIT_NOT_WIRE_ENFORCED,
                    provider_id=binding.provider_id,
                    model_id=binding.model_id,
                    estimated_tokens=request.requested_max_output_tokens,
                    threshold_tokens=limits.max_output_tokens or request.requested_max_output_tokens,
                    funding_source=effective_funding,
                    detail=(
                        adapter.wire_constraints.wire_cap_reason
                        or f"{binding.provider_id} does not enforce max_output_tokens on the wire"
                    ),
                )
            )

        return DispatchPermit(
            turn_id=request.turn_id,
            binding=binding,
            resolved_capabilities=resolved,
            funding_source=effective_funding,
            catalog_revision=active_discovery.revision,
            grant_scope=entry.authorization.grant_scope,
            wire_constraints=adapter.wire_constraints,
            warnings=tuple(warnings),
            validated_at=datetime.fromtimestamp(current_time, tz=UTC).isoformat(),
        )

    def dispatch_turn(
        self,
        request: TurnDispatchRequest,
        *,
        auth: ProviderAuthContext,
        executor: Callable[[DispatchPermit, TurnDispatchRequest], Mapping[str, Any]],
        discovery: ProviderDiscoveryResult | None = None,
        live_funding_source: FundingSource | None = None,
        live_grant_scopes: frozenset[str] | None = None,
        observed_wire_support: ObservedWireSupport | None = None,
        require_long_context_confirmation: bool = False,
        now: float | None = None,
    ) -> DispatchOutcome:
        """Validate fail-closed and invoke `executor` ONLY when a `DispatchPermit` is granted."""
        verdict = self.validate_turn(
            request,
            auth=auth,
            discovery=discovery,
            live_funding_source=live_funding_source,
            live_grant_scopes=live_grant_scopes,
            observed_wire_support=observed_wire_support,
            require_long_context_confirmation=require_long_context_confirmation,
            now=now,
        )
        if isinstance(verdict, DispatchRefusal):
            return DispatchOutcome(admitted=False, refusal=verdict)
        response = executor(verdict, request)
        self._bindings.record_turn_history(
            verdict.binding,
            turn_id=request.turn_id,
            lifecycle=verdict.resolved_capabilities.lifecycle,
            recorded_at=verdict.validated_at,
        )
        return DispatchOutcome(admitted=True, permit=verdict, provider_response=response)
