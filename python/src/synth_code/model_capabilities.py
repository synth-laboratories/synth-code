"""Core runtime capability resolution intersecting catalog, adapter, and role policy (SUB-628)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from .model_capability_matrix import (
    DOCUMENTED_MODEL_IDS,
    DOCUMENTED_MODELS,
    MATRIX_AS_OF,
    CodeModeSupport,
    DocumentedLifecycle,
    DocumentedModelCapability,
    DocumentedSignal,
    InterleavedReasoningSupport,
    ModelAffordances,
    documented_capability,
    documented_catalog_entry,
)
from .model_catalog import (
    AuthoritySource,
    AvailabilityReason,
    CatalogOrigin,
    Modality,
    ModelCatalogEntry,
    ModelIdentity,
    ModelLifecycle,
    ModelLimits,
    ReasoningEffort,
    ServiceTier,
    SupportState,
)
from .model_routes import CHATGPT, provider_routes

__all__ = [
    "DOCUMENTED_MODELS",
    "DOCUMENTED_MODEL_IDS",
    "MATRIX_AS_OF",
    "AdapterSupport",
    "CapabilityBindingKey",
    "CapabilitySource",
    "CodeModeSupport",
    "DocumentedLifecycle",
    "DocumentedModelCapability",
    "DocumentedSignal",
    "ExclusionReason",
    "ExecutionMode",
    "InterleavedReasoningSupport",
    "ModelAffordances",
    "ObservedWireSupport",
    "ResolvedModelCapabilities",
    "RoleModelPermissions",
    "TransportKind",
    "documented_capability",
    "documented_catalog_entry",
    "resolve_model_capabilities",
]


class CapabilitySource(StrEnum):
    LIVE_CATALOG = "live_catalog"
    CACHED_CATALOG = "cached_catalog"
    BUNDLED_DOCUMENTATION = "bundled_documentation"
    WIRE_OBSERVATION = "wire_observation"
    HISTORICAL_RECEIPT = "historical_receipt"


class ExecutionMode(StrEnum):
    STANDARD = "standard"
    PERSISTENT = "persistent"
    BACKGROUND = "background"
    CODE_MODE = "code_mode"


class TransportKind(StrEnum):
    SHOAL_STEP_V3 = "shoal_step_v3"
    CHATGPT_CODEX_RESPONSES = "chatgpt_codex_responses"
    OPENAI_RESPONSES = "openai_responses"
    OPENAI_CHAT_COMPLETIONS = "openai_chat_completions"
    CUSTOM = "custom"


class ExclusionReason(StrEnum):
    ACCOUNT_REQUIRED = "account_required"
    DEFAULT_EFFORT_UNAVAILABLE = "default_effort_unavailable"
    NO_TARGET_MODEL = "no_target_model"
    NOT_IN_ACCOUNT_CATALOG = "not_in_account_catalog"
    NON_LIVE_CATALOG_ORIGIN = "non_live_catalog_origin"
    ROLE_EXCLUDED = "role_excluded"
    PROVIDER_MISMATCH = "provider_mismatch"
    MODEL_SHUT_DOWN = "model_shut_down"
    MODEL_DEPRECATED = "model_deprecated"
    ALIAS_UNVERIFIED = "alias_unverified"
    ALLOWANCE_EXHAUSTED = "allowance_exhausted"
    UPGRADE_REQUIRED = "upgrade_required"
    PROVIDER_UNHEALTHY = "provider_unhealthy"
    DISPATCH_UNAUTHORIZED = "dispatch_unauthorized"
    PERSISTENT_MODE_UNVERIFIED = "persistent_mode_unverified"
    CODE_MODE_ROLE_DENIED = "code_mode_role_denied"


@dataclass(frozen=True, slots=True)
class CapabilityBindingKey:
    account: str | None
    provider: str
    transport: TransportKind
    revision: str
    role: str
    mode: ExecutionMode


@dataclass(frozen=True, slots=True)
class AdapterSupport:
    """Verified capabilities of the concrete adapter/transport route."""

    transport: TransportKind
    supported_efforts: tuple[ReasoningEffort, ...] | None = None
    rejected_efforts: tuple[ReasoningEffort, ...] = ()
    supported_tiers: tuple[ServiceTier, ...] | None = (ServiceTier.STANDARD,)
    supported_modalities: tuple[Modality, ...] | None = (Modality.TEXT,)
    streaming: SupportState = SupportState.UNKNOWN
    tool_calling: SupportState = SupportState.UNKNOWN
    parallel_tool_calls: SupportState = SupportState.UNSUPPORTED
    code_mode: CodeModeSupport = CodeModeSupport.PORTABLE
    async_tools: SupportState = SupportState.UNKNOWN
    cache_preserving_effort_change: SupportState = SupportState.UNKNOWN
    persistent_reasoning: SupportState = SupportState.UNKNOWN
    interleaved_reasoning: InterleavedReasoningSupport = InterleavedReasoningSupport.UNKNOWN
    enforces_output_limit: SupportState = SupportState.UNKNOWN
    step_output_tokens: int | None = None
    max_output_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class RoleModelPermissions:
    """Role-level policy intersected with catalog and adapter capabilities."""

    role: str
    allowed_providers: frozenset[str] | None = None
    allowed_models: frozenset[str] | None = None
    denied_models: frozenset[str] = frozenset()
    allow_tools: bool = True
    allow_code_mode: bool = True
    allowed_modalities: frozenset[Modality] | None = None
    allowed_tiers: frozenset[ServiceTier] | None = None
    allow_persistent_mode: bool = False
    max_output_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class ObservedWireSupport:
    """Live wire evidence recorded for a specific `(provider, model, transport, revision)`."""

    efforts_verified: tuple[ReasoningEffort, ...] | None = None
    efforts_rejected: tuple[ReasoningEffort, ...] = ()
    cache_preserving_effort_change: SupportState = SupportState.UNKNOWN
    async_tools: SupportState = SupportState.UNKNOWN
    persistent_reasoning: SupportState = SupportState.UNKNOWN
    interleaved_reasoning: InterleavedReasoningSupport = InterleavedReasoningSupport.UNKNOWN
    interleaved_reasoning_verified: bool = False
    wire_enforces_output_limit: SupportState = SupportState.UNKNOWN
    observed_at: str | None = None
    evidence_ref: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedModelCapabilities:
    """Immutable Core-resolved capability record shared by TUI, desktop, pill, and delegates."""

    binding: CapabilityBindingKey
    identity: ModelIdentity | None
    display_name: str | None
    lifecycle: ModelLifecycle
    hidden: bool
    identifiable_in_history: bool
    dispatch_authorized: bool
    source: CapabilitySource
    timestamp: str
    expiry: str | None
    exclusion_reason: ExclusionReason | None
    observed_wire_support: ObservedWireSupport | None
    allowed_efforts: tuple[ReasoningEffort, ...] | None
    default_effort: ReasoningEffort | None
    rejected_efforts: tuple[ReasoningEffort, ...]
    fixed_effort_omitted: bool
    allowed_tiers: tuple[ServiceTier, ...] | None
    default_tier: ServiceTier | None
    allowed_modalities: tuple[Modality, ...] | None
    streaming: SupportState
    tool_calling: SupportState
    affordances: ModelAffordances
    limits: ModelLimits


def _min_positive(*values: int | None) -> int | None:
    present = [v for v in values if v is not None]
    return min(present) if present else None


def _intersect_tri_state(adapter: SupportState, observed: SupportState) -> SupportState:
    if adapter is SupportState.UNSUPPORTED or observed is SupportState.UNSUPPORTED:
        return SupportState.UNSUPPORTED
    if adapter is SupportState.SUPPORTED and observed is SupportState.SUPPORTED:
        return SupportState.SUPPORTED
    return SupportState.UNKNOWN


def _availability_to_exclusion(reason: AvailabilityReason) -> ExclusionReason:
    return {
        AvailabilityReason.SHUT_DOWN: ExclusionReason.MODEL_SHUT_DOWN,
        AvailabilityReason.DEPRECATED: ExclusionReason.MODEL_DEPRECATED,
        AvailabilityReason.ALLOWANCE_EXHAUSTED: ExclusionReason.ALLOWANCE_EXHAUSTED,
        AvailabilityReason.UPGRADE_REQUIRED: ExclusionReason.UPGRADE_REQUIRED,
        AvailabilityReason.UNHEALTHY: ExclusionReason.PROVIDER_UNHEALTHY,
        AvailabilityReason.EXCLUDED: ExclusionReason.ROLE_EXCLUDED,
    }.get(reason, ExclusionReason.DISPATCH_UNAUTHORIZED)


def _select_target_model(
    target_provider: str,
    model_id: str | None,
    historical_selection: ModelIdentity | None,
    account_catalog: Sequence[ModelCatalogEntry],
) -> tuple[str, str | None]:
    if historical_selection is not None:
        return historical_selection.provider_id, historical_selection.model_id
    if model_id is not None:
        return target_provider, model_id
    if target_provider == CHATGPT:
        # An account's preferred entry cannot silently replace the installed route.
        return target_provider, provider_routes(CHATGPT).default_model
    candidates = sorted(
        (e for e in account_catalog if e.identity.provider_id == target_provider and not e.visibility.hidden),
        key=lambda e: e.sort_key,
    )
    default_entry = next((e for e in candidates if e.visibility.default), None)
    if default_entry is not None:
        return target_provider, default_entry.identity.model_id
    doc_default = next(
        (d.model_id for d in DOCUMENTED_MODELS.values() if d.provider_id == target_provider and d.route_default),
        None,
    )
    return target_provider, doc_default


def _resolve_affordances(
    doc: DocumentedModelCapability | None,
    catalog_entry: ModelCatalogEntry | None,
    adapter: AdapterSupport,
    perms: RoleModelPermissions,
    observed: ObservedWireSupport | None,
) -> ModelAffordances:
    base = doc.affordances if doc is not None else ModelAffordances(code_mode=CodeModeSupport.PORTABLE)
    obs_cache = observed.cache_preserving_effort_change if observed else SupportState.UNKNOWN
    obs_async = observed.async_tools if observed else SupportState.UNKNOWN
    obs_persist = observed.persistent_reasoning if observed else SupportState.UNKNOWN
    effective_interleaved = (
        observed.interleaved_reasoning
        if (observed is not None and observed.interleaved_reasoning is not InterleavedReasoningSupport.UNKNOWN)
        else (
            adapter.interleaved_reasoning
            if adapter.interleaved_reasoning is not InterleavedReasoningSupport.UNKNOWN
            else base.interleaved_reasoning
        )
    )
    interleaved_verified = bool(
        observed is not None
        and observed.interleaved_reasoning_verified
        and adapter.interleaved_reasoning is not InterleavedReasoningSupport.UNSUPPORTED
    )
    return ModelAffordances(
        code_mode=CodeModeSupport.UNSUPPORTED if (not perms.allow_tools or not perms.allow_code_mode) else adapter.code_mode,
        async_tools=SupportState.UNSUPPORTED if not perms.allow_tools else _intersect_tri_state(adapter.async_tools, obs_async),
        async_tools_documented=base.async_tools_documented,
        cache_preserving_effort_change=_intersect_tri_state(adapter.cache_preserving_effort_change, obs_cache),
        cache_preserving_effort_change_documented=base.cache_preserving_effort_change_documented,
        persistent_reasoning=(
            SupportState.UNSUPPORTED
            if not perms.allow_persistent_mode
            else _intersect_tri_state(adapter.persistent_reasoning, obs_persist)
        ),
        persistent_reasoning_documented=base.persistent_reasoning_documented,
        persistent_reasoning_separate_from_max=base.persistent_reasoning_separate_from_max,
        interleaved_reasoning=effective_interleaved,
        interleaved_reasoning_verified=interleaved_verified,
        structured_output=catalog_entry.features.structured_output if catalog_entry else base.structured_output,
        tool_search=base.tool_search,
        parallel_tool_calls=(
            SupportState.UNSUPPORTED
            if not perms.allow_tools
            else _intersect_tri_state(
                adapter.parallel_tool_calls,
                catalog_entry.features.parallel_tool_calls if catalog_entry else base.parallel_tool_calls,
            )
        ),
    )


def _resolve_efforts(
    doc: DocumentedModelCapability | None,
    catalog_entry: ModelCatalogEntry | None,
    adapter: AdapterSupport,
    observed: ObservedWireSupport | None,
    *,
    fixed_effort_omitted: bool,
    codex_default: bool,
) -> tuple[tuple[ReasoningEffort, ...] | None, ReasoningEffort | None, tuple[ReasoningEffort, ...]]:
    rejected_set: set[ReasoningEffort] = set(adapter.rejected_efforts)
    if doc is not None:
        # The public API matrix describes a different transport. Only the active
        # subscription default can take NONE from its authorized runtime list.
        documented = set(doc.rejected_efforts)
        if (
            codex_default and catalog_entry is not None
            and ReasoningEffort.NONE in (catalog_entry.efforts.supported or ())
            and ReasoningEffort.NONE in provider_routes(CHATGPT).efforts.levels
        ):
            documented.discard(ReasoningEffort.NONE)
        rejected_set.update(documented)
    if catalog_entry is not None:
        rejected_set.update(catalog_entry.efforts.rejected)
    if observed is not None:
        rejected_set.update(observed.efforts_rejected)
    rejected = tuple(e for e in ReasoningEffort if e in rejected_set)
    if fixed_effort_omitted:
        return (), None, rejected
    effort_sets: list[tuple[ReasoningEffort, ...]] = []
    if observed is not None and observed.efforts_verified is not None:
        effort_sets.append(observed.efforts_verified)
    elif catalog_entry is not None:
        # The list speaks for the model: when it names no efforts, the documentation adds none.
        if catalog_entry.efforts.supported is not None:
            effort_sets.append(catalog_entry.efforts.supported)
    elif doc is not None and doc.documented_efforts is not None:
        effort_sets.append(doc.documented_efforts)
    if adapter.supported_efforts is not None:
        effort_sets.append(adapter.supported_efforts)
    if not effort_sets:
        allowed: tuple[ReasoningEffort, ...] | None = None
    else:
        common = set(effort_sets[0])
        for candidate in effort_sets[1:]:
            common &= set(candidate)
        common -= rejected_set
        allowed = tuple(e for e in effort_sets[0] if e in common)
    cand_default = (
        catalog_entry.efforts.default
        if catalog_entry is not None and catalog_entry.efforts.default is not None
        else (doc.documented_default_effort if doc is not None else None)
    )
    default_effort = (
        cand_default
        if (cand_default is not None and cand_default not in rejected_set and (allowed is None or cand_default in allowed))
        else None
    )
    return allowed, default_effort, rejected


def _reported(entry: SupportState | None, adapter: SupportState, *, known: bool) -> SupportState:
    """What the list says, or the adapter's own state for a model this version knows.

    A model newer than this version stays unknown until its list says more.
    """
    if entry is not None and entry is not SupportState.UNKNOWN:
        return entry
    return adapter if known else SupportState.UNKNOWN


def resolve_model_capabilities(
    account: str | None,
    provider: str,
    transport: TransportKind | str,
    revision: str,
    role: str,
    mode: ExecutionMode | str = ExecutionMode.STANDARD,
    *,
    model_id: str | None = None,
    account_catalog: Sequence[ModelCatalogEntry] = (),
    catalog_origin: CatalogOrigin = CatalogOrigin.BUNDLED,
    adapter_support: AdapterSupport | None = None,
    role_permissions: RoleModelPermissions | None = None,
    observed_wire_support: ObservedWireSupport | None = None,
    historical_selection: ModelIdentity | None = None,
    timestamp: str | None = None,
    expiry: str | None = None,
) -> ResolvedModelCapabilities:
    """Resolve effective model capabilities once in Core without silent session migration."""
    transport_kind = transport if isinstance(transport, TransportKind) else TransportKind(transport)
    exec_mode = mode if isinstance(mode, ExecutionMode) else ExecutionMode(mode)
    resolved_at = timestamp or datetime.now(UTC).isoformat()
    binding = CapabilityBindingKey(account, provider, transport_kind, revision, role, exec_mode)
    adapter = adapter_support or AdapterSupport(transport=transport_kind)
    perms = role_permissions or RoleModelPermissions(role=role)
    observed = observed_wire_support

    target_provider, target_model_id = _select_target_model(
        provider, model_id, historical_selection, account_catalog
    )
    if target_model_id is None:
        return ResolvedModelCapabilities(
            binding=binding, identity=None, display_name=None, lifecycle=ModelLifecycle.ACTIVE,
            hidden=False, identifiable_in_history=False, dispatch_authorized=False,
            source=CapabilitySource.BUNDLED_DOCUMENTATION, timestamp=resolved_at, expiry=expiry,
            exclusion_reason=ExclusionReason.NO_TARGET_MODEL, observed_wire_support=observed,
            allowed_efforts=None, default_effort=None, rejected_efforts=(),
            fixed_effort_omitted=False, allowed_tiers=None, default_tier=None,
            allowed_modalities=None, streaming=SupportState.UNKNOWN, tool_calling=SupportState.UNKNOWN,
            affordances=ModelAffordances(), limits=ModelLimits(),
        )

    catalog_entry = {e.identity.canonical_key: e for e in account_catalog}.get((target_provider, target_model_id))
    doc = DOCUMENTED_MODELS.get(target_model_id)
    if doc is not None and doc.provider_id != target_provider:
        doc = None

    identity = (
        catalog_entry.identity
        if catalog_entry is not None
        else (historical_selection or ModelIdentity(provider_id=target_provider, model_id=target_model_id))
    )
    display_name = (
        catalog_entry.display_name
        if catalog_entry is not None
        else (doc.display_name if doc is not None else target_model_id)
    )
    lifecycle = (
        catalog_entry.visibility.lifecycle
        if catalog_entry is not None
        else (doc.catalog_lifecycle if doc is not None else ModelLifecycle.ACTIVE)
    )
    hidden = catalog_entry.visibility.hidden if catalog_entry is not None else (lifecycle is ModelLifecycle.SHUT_DOWN)
    source = (
        CapabilitySource.WIRE_OBSERVATION
        if observed is not None and observed.observed_at is not None
        else (
            CapabilitySource.LIVE_CATALOG
            if catalog_entry is not None and catalog_origin is CatalogOrigin.LIVE
            else (
                CapabilitySource.CACHED_CATALOG
                if catalog_entry is not None and catalog_origin is CatalogOrigin.CACHED
                else (
                    CapabilitySource.HISTORICAL_RECEIPT
                    if historical_selection is not None and catalog_entry is None and doc is None
                    else CapabilitySource.BUNDLED_DOCUMENTATION
                )
            )
        )
    )

    affordances = _resolve_affordances(doc, catalog_entry, adapter, perms, observed)

    exclusion: ExclusionReason | None = None
    if not account or not account.strip():
        exclusion = ExclusionReason.ACCOUNT_REQUIRED
    elif target_provider != provider:
        exclusion = ExclusionReason.PROVIDER_MISMATCH
    elif (
        (perms.allowed_providers is not None and target_provider not in perms.allowed_providers)
        or target_model_id in perms.denied_models
        or (perms.allowed_models is not None and target_model_id not in perms.allowed_models)
    ):
        exclusion = ExclusionReason.ROLE_EXCLUDED
    elif catalog_entry is None:
        exclusion = (
            ExclusionReason.MODEL_SHUT_DOWN
            if lifecycle is ModelLifecycle.SHUT_DOWN
            else (ExclusionReason.MODEL_DEPRECATED if lifecycle is ModelLifecycle.DEPRECATED else ExclusionReason.NOT_IN_ACCOUNT_CATALOG)
        )
    elif catalog_origin is not CatalogOrigin.LIVE:
        exclusion = ExclusionReason.NON_LIVE_CATALOG_ORIGIN
    elif (
        not catalog_entry.authorization.authorized
        or catalog_entry.authorization.authority_source is not AuthoritySource.RUNTIME_POLICY
    ):
        exclusion = _availability_to_exclusion(catalog_entry.authorization.availability)
    elif doc is not None and doc.alias_resolution_required and catalog_entry.identity.snapshot_id is None:
        exclusion = ExclusionReason.ALIAS_UNVERIFIED
    elif exec_mode is ExecutionMode.PERSISTENT and affordances.persistent_reasoning is not SupportState.SUPPORTED:
        exclusion = ExclusionReason.PERSISTENT_MODE_UNVERIFIED
    elif exec_mode is ExecutionMode.CODE_MODE and affordances.code_mode is CodeModeSupport.UNSUPPORTED:
        exclusion = ExclusionReason.CODE_MODE_ROLE_DENIED

    fixed_effort_omitted = exec_mode is ExecutionMode.PERSISTENT and exclusion is None
    allowed_efforts, default_effort, rejected_efforts = _resolve_efforts(
        doc, catalog_entry, adapter, observed, fixed_effort_omitted=fixed_effort_omitted,
        codex_default=(
            exclusion is None and provider == CHATGPT and exec_mode is ExecutionMode.STANDARD
            and not hidden and lifecycle is ModelLifecycle.ACTIVE
            and transport_kind is adapter.transport is TransportKind.CHATGPT_CODEX_RESPONSES
            and target_model_id == provider_routes(CHATGPT).default_model
        ),
    )

    if (
        provider == CHATGPT and model_id is None and historical_selection is None
        and not fixed_effort_omitted and exclusion is None
    ):
        requested = provider_routes(CHATGPT).efforts.default
        if hidden or lifecycle is not ModelLifecycle.ACTIVE:
            exclusion = ExclusionReason.DISPATCH_UNAUTHORIZED
        elif requested is None or not allowed_efforts or requested not in allowed_efforts:
            exclusion = ExclusionReason.DEFAULT_EFFORT_UNAVAILABLE
            default_effort = None
        else:
            default_effort = requested

    raw_tiers = (
        catalog_entry.service_tiers.supported
        if catalog_entry is not None and catalog_entry.service_tiers.supported is not None
        else (doc.harness_tiers if doc is not None else None)
    )
    if raw_tiers is None and adapter.supported_tiers is None:
        allowed_tiers: tuple[ServiceTier, ...] | None = None
    else:
        pool = list(raw_tiers if raw_tiers is not None else adapter.supported_tiers or ())
        if adapter.supported_tiers is not None:
            pool = [t for t in pool if t in adapter.supported_tiers]
        if perms.allowed_tiers is not None:
            pool = [t for t in pool if t in perms.allowed_tiers]
        if doc is not None and doc.unsupported_tiers:
            pool = [t for t in pool if t not in doc.unsupported_tiers]
        allowed_tiers = tuple(pool)
    tier_default = catalog_entry.service_tiers.default if catalog_entry else (allowed_tiers[0] if allowed_tiers else None)
    if tier_default is not None and allowed_tiers is not None and tier_default not in allowed_tiers:
        tier_default = None

    raw_modalities = (
        catalog_entry.modalities.inputs
        if catalog_entry is not None and catalog_entry.modalities.inputs is not None
        else (doc.registry_inputs if doc and doc.registry_inputs is not None else (doc.upstream_inputs if doc else None))
    )
    if raw_modalities is None:
        allowed_modalities: tuple[Modality, ...] | None = None
    else:
        mpool = list(raw_modalities)
        if adapter.supported_modalities is not None:
            mpool = [m for m in mpool if m in adapter.supported_modalities]
        if perms.allowed_modalities is not None:
            mpool = [m for m in mpool if m in perms.allowed_modalities]
        allowed_modalities = tuple(mpool)

    el = catalog_entry.limits if catalog_entry else ModelLimits()
    wire_enforces = (
        observed.wire_enforces_output_limit
        if (observed and observed.wire_enforces_output_limit is not SupportState.UNKNOWN)
        else (
            adapter.enforces_output_limit
            if adapter.enforces_output_limit is not SupportState.UNKNOWN
            else (
                el.wire_enforces_output_limit
                if el.wire_enforces_output_limit is not SupportState.UNKNOWN
                else ((SupportState.SUPPORTED if doc.send_output_limit else SupportState.UNSUPPORTED) if doc else SupportState.UNKNOWN)
            )
        )
    )
    limits = ModelLimits(
        context_tokens=_min_positive(el.context_tokens, doc.context_tokens if doc else None),
        max_input_tokens=_min_positive(el.max_input_tokens, doc.max_input_tokens if doc else None),
        max_output_tokens=_min_positive(el.max_output_tokens, doc.max_output_tokens if doc else None, adapter.max_output_tokens, perms.max_output_tokens),
        step_output_tokens=_min_positive(el.step_output_tokens, doc.step_output_tokens if doc else None, adapter.step_output_tokens),
        auto_compaction_threshold_tokens=el.auto_compaction_threshold_tokens if el.auto_compaction_threshold_tokens is not None else (doc.auto_compaction_threshold if doc else None),
        long_context_threshold_tokens=el.long_context_threshold_tokens if el.long_context_threshold_tokens is not None else (doc.long_context_threshold if doc else None),
        wire_enforces_output_limit=wire_enforces,
    )
    streaming = (
        SupportState.UNSUPPORTED
        if adapter.streaming is SupportState.UNSUPPORTED
        else _reported(catalog_entry and catalog_entry.features.streaming, adapter.streaming, known=doc is not None)
    )
    tool_calling = (
        SupportState.UNSUPPORTED
        if (not perms.allow_tools or adapter.tool_calling is SupportState.UNSUPPORTED)
        else _reported(catalog_entry and catalog_entry.features.tool_calling, adapter.tool_calling, known=doc is not None)
    )

    return ResolvedModelCapabilities(
        binding=binding, identity=identity, display_name=display_name, lifecycle=lifecycle,
        hidden=hidden, identifiable_in_history=True, dispatch_authorized=exclusion is None,
        source=source, timestamp=resolved_at, expiry=expiry, exclusion_reason=exclusion,
        observed_wire_support=observed, allowed_efforts=allowed_efforts, default_effort=default_effort,
        rejected_efforts=rejected_efforts, fixed_effort_omitted=fixed_effort_omitted,
        allowed_tiers=allowed_tiers, default_tier=tier_default, allowed_modalities=allowed_modalities,
        streaming=streaming, tool_calling=tool_calling, affordances=affordances, limits=limits,
    )
