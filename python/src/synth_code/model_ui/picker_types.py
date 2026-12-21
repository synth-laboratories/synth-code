"""Types, enums, formatters, and projections for the unified live model picker (SUB-615)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any

from ..model_capabilities import (
    AdapterSupport,
    ExclusionReason,
    ExecutionMode,
    ObservedWireSupport,
    ResolvedModelCapabilities,
    RoleModelPermissions,
    TransportKind,
    resolve_model_capabilities,
)
from ..model_catalog import (
    AvailabilityReason,
    CatalogFreshness,
    CatalogOrigin,
    FundingSource,
    Modality,
    ModelCatalogEntry,
    ModelLifecycle,
    ModelListResponse,
    PriceUnits,
    PrivacyPolicyRef,
    RetirementMetadata,
    SelectionApplyTiming,
    ServiceTier,
    SupportState,
)
from ..model_catalog import ReasoningEffort as CatalogEffort
from ..model_runtime.reasoning_policy import (
    ReasoningBinding,
    ReasoningEffort,
    RouteReasoningCapabilities,
    UpdateSupport,
    format_effort_label,
    parse_effort,
)
from ..model_runtime.reasoning_state import VERIFIED_PERSISTENT_MODELS

__all__ = [
    "CapabilityBadges",
    "DisabledReasonDetail",
    "PendingEffortView",
    "PermissionMode",
    "PickerError",
    "PickerErrorCode",
    "PickerModelOption",
    "PickerProjection",
    "PickerRoleKind",
    "RoleRouteConfig",
    "RoleSelectionBinding",
    "SelectionReceipt",
    "format_cost_basis",
    "format_provider_label",
    "format_service_tier_label",
]


class PickerErrorCode(StrEnum):
    """Typed errors for model picker operations."""

    UNKNOWN_ROLE = "unknown_role"
    MODEL_NOT_FOUND = "model_not_found"
    MODEL_UNAVAILABLE = "model_unavailable"
    MODEL_DISAPPEARED = "model_disappeared"
    REVISION_MISMATCH = "revision_mismatch"
    UNSUPPORTED_EFFORT = "unsupported_effort"
    REJECTED_EFFORT = "rejected_effort"
    UNSUPPORTED_SERVICE_TIER = "unsupported_service_tier"
    PERSISTENT_MODE_UNAVAILABLE = "persistent_mode_unavailable"
    NO_PENDING_EFFORT = "no_pending_effort"
    INVALID_PERMISSION_MODE = "invalid_permission_mode"
    INVALID_ROLE_TARGET = "invalid_role_target"
    STALE_ACCOUNT_EPOCH = "stale_account_epoch"


class PickerError(ValueError):
    """Typed failure raised when a picker action cannot be committed."""

    def __init__(self, code: PickerErrorCode, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class PickerRoleKind(StrEnum):
    """Distinct agent classes configurable independently."""

    CORE = "core"
    SIDE_AGENT = "side_agent"
    SUBAGENT = "subagent"


class PermissionMode(StrEnum):
    """Workspace permission mode, strictly independent of model selection."""

    READ_ONLY = "read_only"
    APPROVAL_REQUIRED = "approval_required"
    WORKSPACE_WRITE = "workspace_write"
    FULL_ACCESS = "full_access"


_PROVIDER_LABELS: Mapping[str, str] = {
    "inkling-2-mini": "Synth",
    "synth": "Synth",
    "chatgpt-subscription": "ChatGPT",
    "codex": "ChatGPT",
}

_FUNDING_LABELS: Mapping[FundingSource, str] = {
    FundingSource.SYNTH_FREE: "Synth Free",
    FundingSource.SYNTH_ALLOWANCE: "Synth Allowance",
    FundingSource.SYNTH_PAID: "Synth Paid",
    FundingSource.CHATGPT_SUBSCRIPTION: "ChatGPT Subscription",
    FundingSource.BYOK: "BYOK",
    FundingSource.LOCAL: "Local",
    FundingSource.UNKNOWN: "Unknown",
}

_TIER_LABELS: Mapping[ServiceTier, str] = {
    ServiceTier.STANDARD: "Standard",
    ServiceTier.FAST: "Fast",
    ServiceTier.ULTRAFAST: "Ultrafast",
    ServiceTier.PRO: "Pro",
}

EXCLUSION_LABELS: Mapping[ExclusionReason, str] = {
    ExclusionReason.ACCOUNT_REQUIRED: "Sign-in required",
    ExclusionReason.NO_TARGET_MODEL: "No model selected",
    ExclusionReason.NOT_IN_ACCOUNT_CATALOG: "Not in account catalog",
    ExclusionReason.NON_LIVE_CATALOG_ORIGIN: "Unverified cached catalog",
    ExclusionReason.ROLE_EXCLUDED: "Not permitted for this role",
    ExclusionReason.PROVIDER_MISMATCH: "Provider mismatch",
    ExclusionReason.MODEL_SHUT_DOWN: "Model shut down",
    ExclusionReason.MODEL_DEPRECATED: "Model deprecated",
    ExclusionReason.ALIAS_UNVERIFIED: "Snapshot alias unverified",
    ExclusionReason.ALLOWANCE_EXHAUSTED: "Allowance exhausted",
    ExclusionReason.UPGRADE_REQUIRED: "Plan upgrade required",
    ExclusionReason.PROVIDER_UNHEALTHY: "Provider unhealthy",
    ExclusionReason.DISPATCH_UNAUTHORIZED: "Dispatch unauthorized",
    ExclusionReason.PERSISTENT_MODE_UNVERIFIED: "Persistent mode unverified",
    ExclusionReason.CODE_MODE_ROLE_DENIED: "Code Mode denied for role",
}


def format_provider_label(provider_id: str) -> str:
    """Display label for a provider ID without restricting custom plugin providers."""
    return _PROVIDER_LABELS.get(provider_id, provider_id)


def format_service_tier_label(tier: ServiceTier) -> str:
    """Concise UI label for a service tier."""
    return _TIER_LABELS[tier]


def _format_micros(micros: int, currency: str) -> str:
    amount = (Decimal(micros) / Decimal(1_000_000)).quantize(Decimal("0.01"))
    prefix = "$" if currency == "USD" else f"{currency} "
    return f"{prefix}{amount}"


def format_cost_basis(
    funding_source: FundingSource,
    price_units: PriceUnits | None,
) -> str:
    """Concise cost basis label; missing price measurements are never coerced to zero."""
    base = _FUNDING_LABELS.get(funding_source, funding_source.value)
    if price_units is None:
        return base
    parts: list[str] = []
    if price_units.input_micros_per_unit is not None:
        parts.append(f"in {_format_micros(price_units.input_micros_per_unit, price_units.currency)}")
    if price_units.output_micros_per_unit is not None:
        parts.append(f"out {_format_micros(price_units.output_micros_per_unit, price_units.currency)}")
    if not parts:
        return base
    unit_label = price_units.unit.replace("per_", "/")
    return f"{base} · {' '.join(parts)} {unit_label}"


def to_runtime_effort(effort: CatalogEffort | ReasoningEffort | str) -> ReasoningEffort:
    if isinstance(effort, ReasoningEffort):
        return effort
    if isinstance(effort, CatalogEffort):
        return ReasoningEffort(effort.value)
    return parse_effort(effort)


def to_catalog_effort(effort: CatalogEffort | ReasoningEffort | str) -> CatalogEffort:
    if isinstance(effort, CatalogEffort):
        return effort
    parsed = to_runtime_effort(effort)
    return CatalogEffort(parsed.value)


def transport_to_reasoning_str(transport: TransportKind) -> str:
    if transport in (TransportKind.OPENAI_RESPONSES, TransportKind.CHATGPT_CODEX_RESPONSES):
        return "responses"
    return transport.value


@dataclass(frozen=True, slots=True)
class DisabledReasonDetail:
    """Explicit disabled state with machine code and concise UI label."""

    code: str
    label: str


@dataclass(frozen=True, slots=True)
class CapabilityBadges:
    """Resolved model capability summary displayed before dispatch."""

    modalities: tuple[Modality, ...]
    streaming: SupportState
    tool_calling: SupportState
    structured_output: SupportState
    code_mode: str
    context_tokens: int | None
    max_output_tokens: int | None
    long_context_threshold_tokens: int | None
    wire_enforces_output_limit: SupportState
    privacy_policy_ref: PrivacyPolicyRef | None = None

    def summary_tokens(self) -> tuple[str, ...]:
        tokens: list[str] = []
        if self.context_tokens is not None:
            tokens.append(f"{self.context_tokens // 1000}k ctx")
        if self.modalities:
            tokens.append("/".join(m.value for m in self.modalities))
        if self.tool_calling is SupportState.SUPPORTED:
            tokens.append("tools")
        if self.streaming is SupportState.SUPPORTED:
            tokens.append("stream")
        return tuple(tokens)


@dataclass(frozen=True, slots=True)
class PendingEffortView:
    """UI projection of a deferred effort change with explicit cancel/revise actions."""

    effective_effort: ReasoningEffort
    pending_effort: ReasoningEffort
    display_state: str
    can_cancel: bool = True
    can_revise: bool = True

    def to_payload(self) -> dict[str, Any]:
        return {
            "effective_effort": self.effective_effort.value,
            "pending_effort": self.pending_effort.value,
            "display_state": self.display_state,
            "can_cancel": self.can_cancel,
            "can_revise": self.can_revise,
            "actions": ["cancel", "revise"],
        }


@dataclass(frozen=True, slots=True)
class PickerModelOption:
    """One model row shared across Desktop, Pill, and TUI pickers."""

    provider_id: str
    provider_label: str
    model_id: str
    display_name: str
    snapshot_id: str | None
    description: str | None
    cost_basis: str
    funding_source: FundingSource
    price_units: PriceUnits | None
    capabilities: CapabilityBadges
    supported_efforts: tuple[ReasoningEffort, ...]
    default_effort: ReasoningEffort | None
    rejected_efforts: tuple[ReasoningEffort, ...]
    persistent_mode_available: bool
    persistent_mode_disabled_reason: str | None
    supported_tiers: tuple[ServiceTier, ...]
    default_tier: ServiceTier | None
    is_default: bool
    is_hidden: bool
    is_current: bool
    lifecycle: ModelLifecycle
    retirement: RetirementMetadata | None
    selectable: bool
    disabled_reason: str | None
    exclusion_reason: ExclusionReason | None
    sort_key: tuple[str, int, int, str]

    @property
    def canonical_key(self) -> tuple[str, str]:
        return (self.provider_id, self.model_id)

    def to_payload(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "provider_label": self.provider_label,
            "model_id": self.model_id,
            "display_name": self.display_name,
            "snapshot_id": self.snapshot_id,
            "description": self.description,
            "cost_basis": self.cost_basis,
            "funding_source": self.funding_source.value,
            "capabilities": {
                "modalities": [m.value for m in self.capabilities.modalities],
                "streaming": self.capabilities.streaming.value,
                "tool_calling": self.capabilities.tool_calling.value,
                "structured_output": self.capabilities.structured_output.value,
                "code_mode": self.capabilities.code_mode,
                "context_tokens": self.capabilities.context_tokens,
                "max_output_tokens": self.capabilities.max_output_tokens,
                "long_context_threshold_tokens": self.capabilities.long_context_threshold_tokens,
                "wire_enforces_output_limit": self.capabilities.wire_enforces_output_limit.value,
                "summary": list(self.capabilities.summary_tokens()),
            },
            "supported_efforts": [e.value for e in self.supported_efforts],
            "default_effort": self.default_effort.value if self.default_effort else None,
            "rejected_efforts": [e.value for e in self.rejected_efforts],
            "persistent_mode_available": self.persistent_mode_available,
            "persistent_mode_disabled_reason": self.persistent_mode_disabled_reason,
            "supported_tiers": [t.value for t in self.supported_tiers],
            "default_tier": self.default_tier.value if self.default_tier else None,
            "is_default": self.is_default,
            "is_hidden": self.is_hidden,
            "is_current": self.is_current,
            "lifecycle": self.lifecycle.value,
            "selectable": self.selectable,
            "disabled_reason": self.disabled_reason,
            "exclusion_reason": self.exclusion_reason.value if self.exclusion_reason else None,
        }


@dataclass(frozen=True, slots=True)
class RoleRouteConfig:
    """Adapter, permission, harness, and wire observation config for one role."""

    role: str
    role_kind: PickerRoleKind
    target_label: str
    harness: str
    transport: TransportKind
    adapter_support: AdapterSupport
    role_permissions: RoleModelPermissions
    observed_by_model: Mapping[tuple[str, str], ObservedWireSupport] = ()  # type: ignore[assignment]
    single_agent_responses: bool = True
    has_history: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.observed_by_model, Mapping):
            object.__setattr__(self, "observed_by_model", {})


@dataclass(frozen=True, slots=True)
class RoleSelectionBinding:
    """Effective runtime selection for one role (Core, side agent, or subagent)."""

    role: str
    role_kind: PickerRoleKind
    target_label: str
    provider_id: str | None
    provider_label: str | None
    account_id: str | None
    model_id: str | None
    display_name: str | None
    snapshot_id: str | None
    effort: ReasoningEffort | None
    pending_effort: PendingEffortView | None
    persistent_mode: bool
    service_tier: ServiceTier | None
    harness: str
    catalog_revision: str | None
    apply_timing: SelectionApplyTiming
    status: str
    status_detail: str | None = None

    @property
    def effort_display(self) -> str:
        if self.persistent_mode:
            return "Persistent"
        if self.pending_effort is not None:
            return self.pending_effort.display_state
        if self.effort is not None:
            return format_effort_label(self.effort)
        return "Standard"

    @property
    def tier_display(self) -> str:
        return format_service_tier_label(self.service_tier) if self.service_tier else "Standard"


@dataclass(frozen=True, slots=True)
class SelectionReceipt:
    """Authoritative runtime receipt confirming the effective selection."""

    receipt_id: str
    role: str
    role_kind: PickerRoleKind
    target_label: str
    provider_id: str
    account_id: str | None
    model_id: str
    display_name: str
    effort: ReasoningEffort | None
    pending_effort: ReasoningEffort | None
    effort_display: str
    persistent_mode: bool
    service_tier: ServiceTier | None
    harness: str
    catalog_revision: str
    apply_timing: SelectionApplyTiming

    def to_payload(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "role": self.role,
            "role_kind": self.role_kind.value,
            "target_label": self.target_label,
            "provider_id": self.provider_id,
            "account_id": self.account_id,
            "model_id": self.model_id,
            "display_name": self.display_name,
            "effort": self.effort.value if self.effort else None,
            "pending_effort": self.pending_effort.value if self.pending_effort else None,
            "effort_display": self.effort_display,
            "persistent_mode": self.persistent_mode,
            "service_tier": self.service_tier.value if self.service_tier else None,
            "harness": self.harness,
            "catalog_revision": self.catalog_revision,
            "apply_timing": self.apply_timing.value,
        }


@dataclass(frozen=True, slots=True)
class PickerProjection:
    """Single unified view consumed identically by Desktop, Pill, Agent Panel, and TUI."""

    role: str
    role_kind: PickerRoleKind
    target_label: str
    catalog_revision: str | None
    catalog_origin: CatalogOrigin | None
    catalog_freshness: CatalogFreshness | None
    account_id: str | None
    options: tuple[PickerModelOption, ...]
    binding: RoleSelectionBinding
    plus_role_target: str
    permission_mode: PermissionMode
    empty_state_reason: str | None

    def to_desktop_payload(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "role_kind": self.role_kind.value,
            "target_label": self.target_label,
            "catalog_revision": self.catalog_revision,
            "catalog_origin": self.catalog_origin.value if self.catalog_origin else None,
            "catalog_freshness": self.catalog_freshness.value if self.catalog_freshness else None,
            "account_id": self.account_id,
            "options": [opt.to_payload() for opt in self.options],
            "current": {
                "provider_id": self.binding.provider_id,
                "provider_label": self.binding.provider_label,
                "model_id": self.binding.model_id,
                "display_name": self.binding.display_name,
                "effort": self.binding.effort.value if self.binding.effort else None,
                "effort_display": self.binding.effort_display,
                "pending_effort": (
                    self.binding.pending_effort.to_payload()
                    if self.binding.pending_effort is not None
                    else None
                ),
                "persistent_mode": self.binding.persistent_mode,
                "service_tier": self.binding.service_tier.value if self.binding.service_tier else None,
                "tier_display": self.binding.tier_display,
                "harness": self.binding.harness,
                "status": self.binding.status,
                "status_detail": self.binding.status_detail,
            },
            "plus_role_target": self.plus_role_target,
            "permission_mode": self.permission_mode.value,
            "empty_state_reason": self.empty_state_reason,
        }

    def to_pill_payload(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "role_kind": self.role_kind.value,
            "target_label": self.target_label,
            "provider_id": self.binding.provider_id,
            "provider_label": self.binding.provider_label,
            "model_id": self.binding.model_id,
            "display_name": self.binding.display_name,
            "effort_display": self.binding.effort_display,
            "persistent_mode": self.binding.persistent_mode,
            "service_tier": self.binding.service_tier.value if self.binding.service_tier else None,
            "tier_display": self.binding.tier_display,
            "harness": self.binding.harness,
            "pending_effort": (
                self.binding.pending_effort.to_payload()
                if self.binding.pending_effort is not None
                else None
            ),
            "status": self.binding.status,
            "status_detail": self.binding.status_detail,
            "plus_role_target": self.plus_role_target,
            "permission_mode": self.permission_mode.value,
        }

    def to_agent_panel_payload(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "role_kind": self.role_kind.value,
            "target_label": self.target_label,
            "provider_id": self.binding.provider_id,
            "model_id": self.binding.model_id,
            "display_name": self.binding.display_name,
            "effort": self.binding.effort.value if self.binding.effort else None,
            "effort_display": self.binding.effort_display,
            "persistent_mode": self.binding.persistent_mode,
            "service_tier": self.binding.service_tier.value if self.binding.service_tier else None,
            "harness": self.binding.harness,
            "catalog_revision": self.binding.catalog_revision,
            "apply_timing": self.binding.apply_timing.value,
            "status": self.binding.status,
            "status_detail": self.binding.status_detail,
        }


def disabled_reason_label(
    entry: ModelCatalogEntry, exclusion: ExclusionReason | None
) -> str:
    if entry.authorization.reason_detail:
        return entry.authorization.reason_detail
    if exclusion is not None:
        return EXCLUSION_LABELS.get(exclusion, exclusion.value)
    if entry.authorization.availability is not AvailabilityReason.AVAILABLE:
        return entry.authorization.availability.value.replace("_", " ").capitalize()
    return "Unavailable"


def resolve_entry_for_route(
    route: RoleRouteConfig,
    response: ModelListResponse,
    entry: ModelCatalogEntry,
) -> ResolvedModelCapabilities:
    observed = route.observed_by_model.get(entry.identity.canonical_key)
    return resolve_model_capabilities(
        account=response.scope.account,
        provider=entry.identity.provider_id,
        transport=route.transport,
        revision=response.revision,
        role=route.role,
        mode=ExecutionMode.STANDARD,
        model_id=entry.identity.model_id,
        account_catalog=response.models,
        catalog_origin=response.origin,
        adapter_support=route.adapter_support,
        role_permissions=route.role_permissions,
        observed_wire_support=observed,
        timestamp=response.observed_at,
        expiry=response.expires_at,
    )


def build_picker_option(
    route: RoleRouteConfig,
    entry: ModelCatalogEntry,
    resolved: ResolvedModelCapabilities,
    *,
    is_current: bool,
) -> PickerModelOption:
    efforts = tuple(to_runtime_effort(e) for e in (resolved.allowed_efforts or ()))
    default_eff = to_runtime_effort(resolved.default_effort) if resolved.default_effort else None
    rejected_effs = tuple(to_runtime_effort(e) for e in resolved.rejected_efforts)
    tiers = tuple(resolved.allowed_tiers or ())
    default_tier = resolved.default_tier or (tiers[0] if tiers else None)

    is_astra = entry.identity.model_id in VERIFIED_PERSISTENT_MODELS
    persistent_ok = (
        is_astra
        and resolved.dispatch_authorized
        and resolved.affordances.persistent_reasoning is SupportState.SUPPORTED
        and route.role_permissions.allow_persistent_mode
    )
    persistent_disabled: str | None = None
    if not persistent_ok:
        if not is_astra:
            persistent_disabled = "Only available on verified gpt-6.3-astra routes"
        elif not route.role_permissions.allow_persistent_mode:
            persistent_disabled = "Role does not allow persistent reasoning"
        elif not resolved.dispatch_authorized:
            persistent_disabled = disabled_reason_label(entry, resolved.exclusion_reason)
        else:
            persistent_disabled = "Persistent reasoning unverified on this route"

    disabled_reason = (
        None if resolved.dispatch_authorized else disabled_reason_label(entry, resolved.exclusion_reason)
    )
    badges = CapabilityBadges(
        modalities=tuple(resolved.allowed_modalities or ()),
        streaming=resolved.streaming,
        tool_calling=resolved.tool_calling,
        structured_output=resolved.affordances.structured_output,
        code_mode=resolved.affordances.code_mode.value,
        context_tokens=resolved.limits.context_tokens,
        max_output_tokens=resolved.limits.max_output_tokens,
        long_context_threshold_tokens=resolved.limits.long_context_threshold_tokens,
        wire_enforces_output_limit=resolved.limits.wire_enforces_output_limit,
        privacy_policy_ref=entry.commercial.privacy_policy_ref,
    )
    return PickerModelOption(
        provider_id=entry.identity.provider_id,
        provider_label=format_provider_label(entry.identity.provider_id),
        model_id=entry.identity.model_id,
        display_name=entry.display_name,
        snapshot_id=entry.identity.snapshot_id,
        description=entry.description,
        cost_basis=format_cost_basis(
            entry.commercial.funding_source, entry.commercial.price_units
        ),
        funding_source=entry.commercial.funding_source,
        price_units=entry.commercial.price_units,
        capabilities=badges,
        supported_efforts=efforts,
        default_effort=default_eff,
        rejected_efforts=rejected_effs,
        persistent_mode_available=persistent_ok,
        persistent_mode_disabled_reason=persistent_disabled,
        supported_tiers=tiers,
        default_tier=default_tier,
        is_default=entry.visibility.default,
        is_hidden=entry.visibility.hidden,
        is_current=is_current,
        lifecycle=entry.visibility.lifecycle,
        retirement=entry.visibility.retirement,
        selectable=resolved.dispatch_authorized,
        disabled_reason=disabled_reason,
        exclusion_reason=resolved.exclusion_reason,
        sort_key=entry.sort_key,
    )


def build_route_reasoning_caps(
    route: RoleRouteConfig,
    response: ModelListResponse,
    option: PickerModelOption,
    resolved: ResolvedModelCapabilities,
    *,
    persistent_mode: bool,
) -> RouteReasoningCapabilities:
    update_support = (
        UpdateSupport.VERIFIED_CACHE_SAFE
        if resolved.affordances.cache_preserving_effort_change is SupportState.SUPPORTED
        else (
            UpdateSupport.UNSUPPORTED
            if resolved.affordances.cache_preserving_effort_change is SupportState.UNSUPPORTED
            else UpdateSupport.UNKNOWN
        )
    )
    binding = ReasoningBinding(
        account_id=response.scope.account or "anonymous",
        role=route.role,
        model_id=option.model_id,
        mode="persistent" if persistent_mode else "standard",
        transport=transport_to_reasoning_str(route.transport),
    )
    return RouteReasoningCapabilities(
        binding=binding,
        supported_efforts=frozenset(option.supported_efforts),
        default_effort=option.default_effort,
        update_support=update_support,
        single_agent_responses=route.single_agent_responses,
    )
