"""Concrete registered provider discovery adapters (SUB-614).

Implements Synth (authenticated Shoal `/v1/models` + ETag), ChatGPT/Codex (account-scoped
discovery with bundled/cached `model/list` strictly display-only), DeepSeek, and Local
adapters through one `ProviderDiscoveryAdapter` interface.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from ..model_capabilities import (
    AdapterSupport,
    CodeModeSupport,
    InterleavedReasoningSupport,
    TransportKind,
)
from ..model_catalog import (
    AuthoritySource,
    AvailabilityReason,
    DispatchAuthorization,
    EffortSupport,
    FeatureSupport,
    FundingSource,
    Modality,
    ModalitySupport,
    ModelCatalogEntry,
    ModelIdentity,
    ModelLifecycle,
    PickerVisibility,
    ReasoningEffort,
    ServiceTier,
    ServiceTierSupport,
    SupportState,
)
from ..model_runtime.catalog_cache import FetchStatus
from .adapter_base import ProviderAdapterRegistry, ProviderDiscoveryAdapter
from .adapter_types import (
    CHATGPT_PROVIDER_ID,
    DEEPSEEK_PROVIDER_ID,
    LOCAL_PROVIDER_ID,
    SYNTH_PROVIDER_ID,
    FeatureRefusal,
    FeatureRefusalCode,
    ProviderAuthContext,
    ProviderCatalogPayload,
    ProviderDiscoveryError,
    ProviderDiscoveryErrorCode,
    ProviderDiscoveryResult,
    ProviderWireConstraints,
    catalog_entry_from_snapshot_entry,
    parse_commercial,
    parse_efforts,
    parse_limits,
    parse_modalities,
    parse_retirement,
    parse_support_state,
    parse_tiers,
    snapshot_entry_from_catalog_entry,
)

__all__ = [
    "CHATGPT_PROVIDER_ID",
    "DEEPSEEK_PROVIDER_ID",
    "LOCAL_PROVIDER_ID",
    "SYNTH_PROVIDER_ID",
    "ChatGPTCodexDiscoveryAdapter",
    "DeepSeekDiscoveryAdapter",
    "FeatureRefusal",
    "FeatureRefusalCode",
    "LocalProviderDiscoveryAdapter",
    "ProviderAdapterRegistry",
    "ProviderAuthContext",
    "ProviderCatalogPayload",
    "ProviderDiscoveryAdapter",
    "ProviderDiscoveryError",
    "ProviderDiscoveryErrorCode",
    "ProviderDiscoveryResult",
    "ProviderWireConstraints",
    "SynthShoalDiscoveryAdapter",
    "catalog_entry_from_snapshot_entry",
    "snapshot_entry_from_catalog_entry",
]

_CODEX_WIRE_CAP_REASON = "chatgpt_codex_responses_rejects_max_output_tokens"


class SynthShoalDiscoveryAdapter(ProviderDiscoveryAdapter):
    """Authenticated Synth Shoal `/v1/models` discovery adapter with ETag support."""

    def __init__(
        self,
        fetcher: Callable[[ProviderAuthContext, str | None], ProviderCatalogPayload],
        *,
        provider_id: str = SYNTH_PROVIDER_ID,
        step_output_tokens: int = 32_768,
    ) -> None:
        self._fetcher = fetcher
        self._provider_id = provider_id
        self._step_output_tokens = step_output_tokens
        self._wire_constraints = ProviderWireConstraints(
            enforces_max_output_tokens=SupportState.SUPPORTED,
            enforces_max_tool_calls=SupportState.SUPPORTED,
            rejects_metered_dollar_cap=False,
            requires_streaming=False,
            store_disabled=False,
            step_output_tokens=step_output_tokens,
        )
        self._adapter_support = AdapterSupport(
            transport=TransportKind.SHOAL_STEP_V3,
            supported_efforts=(
                ReasoningEffort.LOW,
                ReasoningEffort.MEDIUM,
                ReasoningEffort.HIGH,
                ReasoningEffort.XHIGH,
                ReasoningEffort.MAX,
            ),
            rejected_efforts=(),
            supported_tiers=(ServiceTier.STANDARD, ServiceTier.FAST),
            supported_modalities=(Modality.TEXT, Modality.IMAGE),
            streaming=SupportState.SUPPORTED,
            tool_calling=SupportState.SUPPORTED,
            parallel_tool_calls=SupportState.UNSUPPORTED,
            code_mode=CodeModeSupport.PORTABLE,
            enforces_output_limit=SupportState.SUPPORTED,
            step_output_tokens=step_output_tokens,
        )

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def transport(self) -> TransportKind:
        return TransportKind.SHOAL_STEP_V3

    @property
    def adapter_support(self) -> AdapterSupport:
        return self._adapter_support

    @property
    def wire_constraints(self) -> ProviderWireConstraints:
        return self._wire_constraints

    def _fetch_live_payload(
        self, auth: ProviderAuthContext, if_none_match: str | None
    ) -> ProviderCatalogPayload:
        if not auth.authenticated:
            return ProviderCatalogPayload(
                status=FetchStatus.UNAUTHORIZED, error_detail="synth_sign_in_required"
            )
        return self._fetcher(auth, if_none_match)

    def _parse_live_entries(
        self, auth: ProviderAuthContext, rows: Sequence[Mapping[str, Any]]
    ) -> tuple[ModelCatalogEntry, ...]:
        entries: list[ModelCatalogEntry] = []
        default_funding = (
            auth.funding_source
            if auth.funding_source is not FundingSource.UNKNOWN
            else FundingSource.SYNTH_FREE
        )
        for row in rows:
            model_id = row.get("id")
            if not isinstance(model_id, str) or not model_id.strip():
                raise ProviderDiscoveryError(
                    ProviderDiscoveryErrorCode.INVALID_CATALOG_PAYLOAD,
                    self._provider_id,
                    "Shoal /v1/models row missing non-empty 'id'",
                )
            shoal_meta = row.get("shoal") if isinstance(row.get("shoal"), Mapping) else {}
            qualified = shoal_meta.get("qualified") is True
            avail_block = (
                shoal_meta.get("availability")
                if isinstance(shoal_meta.get("availability"), Mapping)
                else {}
            )
            raw_avail = str(row.get("availability_state") or avail_block.get("state") or "unavailable")
            availability = (
                AvailabilityReason(raw_avail)
                if raw_avail in {item.value for item in AvailabilityReason}
                else AvailabilityReason.UNAVAILABLE
            )
            allowed_actions = row.get("allowed_actions")
            dispatch_action_ok = not isinstance(allowed_actions, (list, tuple)) or "dispatch" in allowed_actions
            grant_scope = avail_block.get("grant_scope") or shoal_meta.get("grant_scope")
            grant_ok = (
                grant_scope is None
                or not auth.active_grants
                or str(grant_scope) in auth.active_grants
            )
            lifecycle = ModelLifecycle(str(row.get("lifecycle") or shoal_meta.get("lifecycle") or "active"))
            authorized = (
                qualified
                and dispatch_action_ok
                and availability is AvailabilityReason.AVAILABLE
                and lifecycle is not ModelLifecycle.SHUT_DOWN
                and grant_ok
            )
            effective_availability = (
                AvailabilityReason.AVAILABLE
                if authorized
                else (
                    AvailabilityReason.EXCLUDED
                    if not grant_ok
                    else (
                        AvailabilityReason.UNAVAILABLE
                        if availability is AvailabilityReason.AVAILABLE
                        else availability
                    )
                )
            )
            efforts_map = shoal_meta.get("efforts") if isinstance(shoal_meta.get("efforts"), Mapping) else {}
            tiers_map = shoal_meta.get("service_tiers") if isinstance(shoal_meta.get("service_tiers"), Mapping) else {}
            mods_map = shoal_meta.get("modalities") if isinstance(shoal_meta.get("modalities"), Mapping) else {}
            feats_map = shoal_meta.get("features") if isinstance(shoal_meta.get("features"), Mapping) else {}
            raw_efforts = row.get("supported_efforts") if row.get("supported_efforts") is not None else efforts_map.get("supported")
            raw_default_effort = row.get("default_effort") if row.get("default_effort") is not None else efforts_map.get("default")
            raw_tiers = row.get("service_tiers") if row.get("service_tiers") is not None else tiers_map.get("supported")
            raw_mods = row.get("modalities") if row.get("modalities") is not None else mods_map.get("inputs")
            raw_limits = shoal_meta.get("limits") or {
                "context_window": row.get("context_window") or shoal_meta.get("context_window"),
                "max_output_tokens": row.get("max_output_tokens") or shoal_meta.get("max_output_tokens"),
                "auto_compaction_threshold": row.get("auto_compaction_threshold"),
            }
            raw_comm = shoal_meta.get("commercial") or (
                {"funding_source": row.get("funding_source")} if row.get("funding_source") else None
            )
            entries.append(
                ModelCatalogEntry(
                    identity=ModelIdentity(
                        provider_id=self._provider_id,
                        model_id=model_id,
                        snapshot_id=shoal_meta.get("snapshot_id"),
                        alias_of=shoal_meta.get("alias_of"),
                    ),
                    display_name=str(shoal_meta.get("display_name") or row.get("display_name") or model_id),
                    description=shoal_meta.get("description") or row.get("description"),
                    visibility=PickerVisibility(
                        hidden=bool(row.get("hidden", shoal_meta.get("hidden", lifecycle is ModelLifecycle.SHUT_DOWN))),
                        default=bool(row.get("default", shoal_meta.get("default", False))),
                        lifecycle=lifecycle,
                        retirement=parse_retirement(shoal_meta.get("retirement")),
                    ),
                    authorization=DispatchAuthorization(
                        authorized=authorized,
                        availability=effective_availability,
                        authority_source=AuthoritySource.RUNTIME_POLICY,
                        reason_detail=(
                            None
                            if authorized
                            else str(
                                row.get("availability_reason")
                                or avail_block.get("reason")
                                or ("grant_scope_missing" if not grant_ok else f"shoal_{effective_availability.value}")
                            )
                        ),
                        grant_scope=str(grant_scope) if grant_scope is not None else None,
                    ),
                    efforts=EffortSupport(
                        supported=parse_efforts(raw_efforts),
                        default=ReasoningEffort(str(raw_default_effort)) if raw_default_effort is not None else None,
                        rejected=parse_efforts(efforts_map.get("rejected")) or (),
                    ),
                    service_tiers=ServiceTierSupport(
                        supported=parse_tiers(raw_tiers) or (ServiceTier.STANDARD,),
                        default=ServiceTier(str(tiers_map["default"])) if tiers_map.get("default") is not None else ServiceTier.STANDARD,
                    ),
                    modalities=ModalitySupport(
                        inputs=parse_modalities(raw_mods) or (Modality.TEXT,),
                        outputs=parse_modalities(mods_map.get("outputs")) or (Modality.TEXT,),
                    ),
                    features=FeatureSupport(
                        streaming=parse_support_state(row.get("supports_streaming", feats_map.get("streaming")), SupportState.SUPPORTED),
                        tool_calling=parse_support_state(row.get("supports_tools", feats_map.get("tool_calling")), SupportState.SUPPORTED),
                        structured_output=parse_support_state(feats_map.get("structured_output"), SupportState.UNKNOWN),
                        parallel_tool_calls=parse_support_state(feats_map.get("parallel_tool_calls"), SupportState.UNSUPPORTED),
                    ),
                    limits=parse_limits(
                        raw_limits,
                        wire_enforces=SupportState.SUPPORTED,
                        default_step_tokens=self._step_output_tokens,
                    ),
                    commercial=parse_commercial(raw_comm, default_funding=default_funding),
                )
            )
        return tuple(entries)


class ChatGPTCodexDiscoveryAdapter(ProviderDiscoveryAdapter):
    """Account-scoped ChatGPT/Codex discovery adapter.

    Bundled/cached Codex `model/list` entries are treated strictly as display metadata
    and NEVER authorize dispatch. Preserves Codex wire constraints explicitly.
    """

    def __init__(
        self,
        fetcher: Callable[[ProviderAuthContext, str | None], ProviderCatalogPayload],
        *,
        codex_display_metadata: Sequence[ModelCatalogEntry] = (),
        provider_id: str = CHATGPT_PROVIDER_ID,
    ) -> None:
        self._fetcher = fetcher
        self._provider_id = provider_id
        self._display_metadata: dict[str, ModelCatalogEntry] = {
            entry.identity.model_id: self._strip_display_authority(entry)
            for entry in codex_display_metadata
        }
        self._wire_constraints = ProviderWireConstraints(
            enforces_max_output_tokens=SupportState.UNSUPPORTED,
            enforces_max_tool_calls=SupportState.UNSUPPORTED,
            rejects_metered_dollar_cap=True,
            requires_streaming=True,
            store_disabled=True,
            wire_cap_reason=_CODEX_WIRE_CAP_REASON,
            step_output_tokens=32_768,
        )
        self._adapter_support = AdapterSupport(
            transport=TransportKind.CHATGPT_CODEX_RESPONSES,
            supported_efforts=(
                ReasoningEffort.NONE,
                ReasoningEffort.LOW,
                ReasoningEffort.MEDIUM,
                ReasoningEffort.HIGH,
                ReasoningEffort.XHIGH,
                ReasoningEffort.MAX,
            ),
            rejected_efforts=(),
            supported_tiers=(ServiceTier.STANDARD, ServiceTier.FAST),
            supported_modalities=(Modality.TEXT, Modality.IMAGE, Modality.AUDIO),
            streaming=SupportState.SUPPORTED,
            tool_calling=SupportState.SUPPORTED,
            parallel_tool_calls=SupportState.UNSUPPORTED,
            code_mode=CodeModeSupport.PORTABLE,
            cache_preserving_effort_change=SupportState.SUPPORTED,
            # The step loop carries text and tool calls between steps, never reasoning items.
            interleaved_reasoning=InterleavedReasoningSupport.UNSUPPORTED,
            enforces_output_limit=SupportState.UNSUPPORTED,
            step_output_tokens=32_768,
        )

    @staticmethod
    def _strip_display_authority(entry: ModelCatalogEntry) -> ModelCatalogEntry:
        """Guarantee bundled/cached Codex `model/list` entries are display metadata only."""
        return replace(
            entry,
            authorization=DispatchAuthorization(
                authorized=False,
                availability=(
                    AvailabilityReason.UNAVAILABLE
                    if entry.authorization.availability is AvailabilityReason.AVAILABLE
                    else entry.authorization.availability
                ),
                authority_source=AuthoritySource.PROVIDER_ADVISORY,
                reason_detail="codex_model_list_display_metadata_only",
                grant_scope=None,
            ),
        )

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def transport(self) -> TransportKind:
        return TransportKind.CHATGPT_CODEX_RESPONSES

    @property
    def adapter_support(self) -> AdapterSupport:
        return self._adapter_support

    @property
    def wire_constraints(self) -> ProviderWireConstraints:
        return self._wire_constraints

    def _display_metadata_entries(self, auth: ProviderAuthContext) -> tuple[ModelCatalogEntry, ...]:
        return tuple(self._display_metadata.values())

    def _fetch_live_payload(
        self, auth: ProviderAuthContext, if_none_match: str | None
    ) -> ProviderCatalogPayload:
        if not auth.authenticated:
            return ProviderCatalogPayload(
                status=FetchStatus.UNAUTHORIZED, error_detail="codex_auth_missing"
            )
        return self._fetcher(auth, if_none_match)

    def _parse_live_entries(
        self, auth: ProviderAuthContext, rows: Sequence[Mapping[str, Any]]
    ) -> tuple[ModelCatalogEntry, ...]:
        entries: list[ModelCatalogEntry] = []
        seen_ids: set[str] = set()
        for row in rows:
            model_id = row.get("slug") or row.get("id")
            if not isinstance(model_id, str) or not model_id.strip():
                raise ProviderDiscoveryError(
                    ProviderDiscoveryErrorCode.INVALID_CATALOG_PAYLOAD,
                    self._provider_id,
                    "ChatGPT account discovery row missing 'slug'/'id'",
                )
            seen_ids.add(model_id)
            meta = self._display_metadata.get(model_id)
            eligible = row.get("eligible", True) is True
            lifecycle = ModelLifecycle(str(row.get("lifecycle", "active")))
            availability = AvailabilityReason(str(row.get("availability", "available" if eligible else "unavailable")))
            grant_scope = row.get("grant_scope") or f"chatgpt:{auth.account_id}"
            grant_ok = not auth.active_grants or str(grant_scope) in auth.active_grants
            authorized = (
                eligible
                and availability is AvailabilityReason.AVAILABLE
                and lifecycle is not ModelLifecycle.SHUT_DOWN
                and grant_ok
            )
            efforts = parse_efforts(row.get("supported_efforts"))
            rejected = parse_efforts(row.get("rejected_efforts")) or ()
            default_eff_raw = row.get("default_effort")
            default_eff = (
                ReasoningEffort(str(default_eff_raw))
                if default_eff_raw is not None
                else (meta.efforts.default if meta and meta.efforts.default not in rejected else None)
            )
            tiers = parse_tiers(row.get("service_tiers")) or (ServiceTier.STANDARD,)
            default_tier = (
                ServiceTier(str(row["default_service_tier"]))
                if row.get("default_service_tier")
                else tiers[0]
            )
            inputs = parse_modalities(row.get("input_modalities")) or (
                meta.modalities.inputs if meta and meta.modalities.inputs else (Modality.TEXT,)
            )
            limits = replace(
                parse_limits(
                    row.get("limits"),
                    wire_enforces=SupportState.UNSUPPORTED,
                    default_step_tokens=32_768,
                ),
                wire_enforces_output_limit=SupportState.UNSUPPORTED,
            )
            entries.append(
                ModelCatalogEntry(
                    identity=ModelIdentity(
                        provider_id=self._provider_id,
                        model_id=model_id,
                        snapshot_id=row.get("snapshot_id"),
                        alias_of=row.get("alias_of"),
                    ),
                    display_name=str(row.get("display_name") or (meta.display_name if meta else model_id)),
                    description=row.get("description") or (meta.description if meta else None),
                    visibility=PickerVisibility(
                        hidden=bool(row.get("hidden", lifecycle is ModelLifecycle.SHUT_DOWN)),
                        default=bool(row.get("default", False)),
                        lifecycle=lifecycle,
                        retirement=parse_retirement(row.get("retirement"))
                        or (meta.visibility.retirement if meta else None),
                    ),
                    authorization=DispatchAuthorization(
                        authorized=authorized,
                        availability=(
                            AvailabilityReason.AVAILABLE
                            if authorized
                            else (
                                AvailabilityReason.EXCLUDED
                                if not grant_ok
                                else (
                                    AvailabilityReason.UNAVAILABLE
                                    if availability is AvailabilityReason.AVAILABLE
                                    else availability
                                )
                            )
                        ),
                        authority_source=AuthoritySource.RUNTIME_POLICY,
                        reason_detail=(
                            None
                            if authorized
                            else str(row.get("reason") or "not_authorized_for_chatgpt_account")
                        ),
                        grant_scope=str(grant_scope),
                    ),
                    efforts=EffortSupport(
                        supported=efforts,
                        default=default_eff if (efforts is None or default_eff in efforts) else None,
                        rejected=rejected,
                    ),
                    service_tiers=ServiceTierSupport(supported=tiers, default=default_tier),
                    modalities=ModalitySupport(inputs=inputs, outputs=(Modality.TEXT,)),
                    features=FeatureSupport(
                        streaming=parse_support_state(row.get("streaming"), SupportState.SUPPORTED),
                        tool_calling=parse_support_state(row.get("tool_calling"), SupportState.SUPPORTED),
                        structured_output=parse_support_state(row.get("structured_output"), SupportState.SUPPORTED),
                        parallel_tool_calls=parse_support_state(
                            row.get("parallel_tool_calls"), SupportState.UNSUPPORTED
                        ),
                    ),
                    limits=limits,
                    commercial=parse_commercial(
                        row.get("commercial"), default_funding=FundingSource.CHATGPT_SUBSCRIPTION
                    ),
                )
            )
        for model_id, display_entry in self._display_metadata.items():
            if model_id not in seen_ids:
                entries.append(display_entry)
        return tuple(entries)


class DeepSeekDiscoveryAdapter(ProviderDiscoveryAdapter):
    """Separate DeepSeek provider discovery adapter over the shared contract."""

    def __init__(
        self,
        fetcher: Callable[[ProviderAuthContext, str | None], ProviderCatalogPayload],
        *,
        provider_id: str = DEEPSEEK_PROVIDER_ID,
        transport: TransportKind = TransportKind.OPENAI_CHAT_COMPLETIONS,
    ) -> None:
        self._fetcher = fetcher
        self._provider_id = provider_id
        self._transport = transport
        self._wire_constraints = ProviderWireConstraints(
            enforces_max_output_tokens=SupportState.SUPPORTED,
            enforces_max_tool_calls=SupportState.UNKNOWN,
            rejects_metered_dollar_cap=False,
            requires_streaming=False,
            store_disabled=False,
        )
        self._adapter_support = AdapterSupport(
            transport=transport,
            supported_efforts=(
                ReasoningEffort.NONE,
                ReasoningEffort.LOW,
                ReasoningEffort.MEDIUM,
                ReasoningEffort.HIGH,
            ),
            rejected_efforts=(),
            supported_tiers=(ServiceTier.STANDARD,),
            supported_modalities=(Modality.TEXT,),
            streaming=SupportState.SUPPORTED,
            tool_calling=SupportState.SUPPORTED,
            parallel_tool_calls=SupportState.UNSUPPORTED,
            code_mode=CodeModeSupport.PORTABLE,
            enforces_output_limit=SupportState.SUPPORTED,
        )

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def transport(self) -> TransportKind:
        return self._transport

    @property
    def adapter_support(self) -> AdapterSupport:
        return self._adapter_support

    @property
    def wire_constraints(self) -> ProviderWireConstraints:
        return self._wire_constraints

    def _fetch_live_payload(
        self, auth: ProviderAuthContext, if_none_match: str | None
    ) -> ProviderCatalogPayload:
        if not auth.authenticated:
            return ProviderCatalogPayload(
                status=FetchStatus.UNAUTHORIZED, error_detail="deepseek_api_key_missing"
            )
        return self._fetcher(auth, if_none_match)

    def _parse_live_entries(
        self, auth: ProviderAuthContext, rows: Sequence[Mapping[str, Any]]
    ) -> tuple[ModelCatalogEntry, ...]:
        default_funding = (
            auth.funding_source if auth.funding_source is not FundingSource.UNKNOWN else FundingSource.BYOK
        )
        entries: list[ModelCatalogEntry] = []
        for row in rows:
            model_id = row.get("id")
            if not isinstance(model_id, str) or not model_id.strip():
                raise ProviderDiscoveryError(
                    ProviderDiscoveryErrorCode.INVALID_CATALOG_PAYLOAD,
                    self._provider_id,
                    "DeepSeek model row missing non-empty 'id'",
                )
            eligible = row.get("eligible", True) is True
            lifecycle = ModelLifecycle(str(row.get("lifecycle", "active")))
            grant_scope = row.get("grant_scope")
            grant_ok = (
                grant_scope is None
                or not auth.active_grants
                or str(grant_scope) in auth.active_grants
            )
            authorized = eligible and lifecycle is not ModelLifecycle.SHUT_DOWN and grant_ok
            efforts = parse_efforts(row.get("supported_efforts"))
            rejected = parse_efforts(row.get("rejected_efforts")) or ()
            default_eff = (
                ReasoningEffort(str(row["default_effort"]))
                if row.get("default_effort") is not None
                else None
            )
            tiers = parse_tiers(row.get("service_tiers")) or (ServiceTier.STANDARD,)
            entries.append(
                ModelCatalogEntry(
                    identity=ModelIdentity(
                        provider_id=self._provider_id,
                        model_id=model_id,
                        snapshot_id=row.get("snapshot_id"),
                    ),
                    display_name=str(row.get("display_name") or model_id),
                    description=row.get("description"),
                    visibility=PickerVisibility(
                        hidden=bool(row.get("hidden", lifecycle is ModelLifecycle.SHUT_DOWN)),
                        default=bool(row.get("default", False)),
                        lifecycle=lifecycle,
                        retirement=parse_retirement(row.get("retirement")),
                    ),
                    authorization=DispatchAuthorization(
                        authorized=authorized,
                        availability=(
                            AvailabilityReason.AVAILABLE
                            if authorized
                            else (
                                AvailabilityReason.EXCLUDED
                                if not grant_ok
                                else AvailabilityReason(str(row.get("availability", "unavailable")))
                            )
                        ),
                        authority_source=AuthoritySource.RUNTIME_POLICY,
                        reason_detail=None if authorized else str(row.get("reason") or "deepseek_unavailable"),
                        grant_scope=str(grant_scope) if grant_scope is not None else None,
                    ),
                    efforts=EffortSupport(supported=efforts, default=default_eff, rejected=rejected),
                    service_tiers=ServiceTierSupport(supported=tiers, default=tiers[0]),
                    modalities=ModalitySupport(
                        inputs=parse_modalities(row.get("input_modalities")) or (Modality.TEXT,),
                        outputs=(Modality.TEXT,),
                    ),
                    features=FeatureSupport(
                        streaming=parse_support_state(row.get("streaming"), SupportState.SUPPORTED),
                        tool_calling=parse_support_state(row.get("tool_calling"), SupportState.SUPPORTED),
                        structured_output=parse_support_state(row.get("structured_output"), SupportState.UNKNOWN),
                        parallel_tool_calls=parse_support_state(
                            row.get("parallel_tool_calls"), SupportState.UNSUPPORTED
                        ),
                    ),
                    limits=parse_limits(
                        row.get("limits"),
                        wire_enforces=SupportState.SUPPORTED,
                        default_step_tokens=None,
                    ),
                    commercial=parse_commercial(row.get("commercial"), default_funding=default_funding),
                )
            )
        return tuple(entries)


class LocalProviderDiscoveryAdapter(ProviderDiscoveryAdapter):
    """Separate local-runtime provider discovery adapter over the shared contract.

    Requires an explicit configured endpoint on `ProviderAuthContext.endpoint`.
    """

    def __init__(
        self,
        fetcher: Callable[[ProviderAuthContext, str | None], ProviderCatalogPayload],
        *,
        provider_id: str = LOCAL_PROVIDER_ID,
        transport: TransportKind = TransportKind.CUSTOM,
    ) -> None:
        self._fetcher = fetcher
        self._provider_id = provider_id
        self._transport = transport
        self._wire_constraints = ProviderWireConstraints(
            enforces_max_output_tokens=SupportState.SUPPORTED,
            enforces_max_tool_calls=SupportState.UNSUPPORTED,
            rejects_metered_dollar_cap=False,
            requires_streaming=False,
            store_disabled=True,
        )
        self._adapter_support = AdapterSupport(
            transport=transport,
            supported_efforts=(ReasoningEffort.NONE, ReasoningEffort.LOW, ReasoningEffort.MEDIUM),
            rejected_efforts=(ReasoningEffort.XHIGH, ReasoningEffort.MAX),
            supported_tiers=(ServiceTier.STANDARD,),
            supported_modalities=(Modality.TEXT, Modality.IMAGE),
            streaming=SupportState.SUPPORTED,
            tool_calling=SupportState.SUPPORTED,
            parallel_tool_calls=SupportState.UNSUPPORTED,
            code_mode=CodeModeSupport.PORTABLE,
            persistent_reasoning=SupportState.UNSUPPORTED,
            enforces_output_limit=SupportState.SUPPORTED,
        )

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def transport(self) -> TransportKind:
        return self._transport

    @property
    def adapter_support(self) -> AdapterSupport:
        return self._adapter_support

    @property
    def wire_constraints(self) -> ProviderWireConstraints:
        return self._wire_constraints

    def _fetch_live_payload(
        self, auth: ProviderAuthContext, if_none_match: str | None
    ) -> ProviderCatalogPayload:
        return self._fetcher(auth, if_none_match)

    def _parse_live_entries(
        self, auth: ProviderAuthContext, rows: Sequence[Mapping[str, Any]]
    ) -> tuple[ModelCatalogEntry, ...]:
        entries: list[ModelCatalogEntry] = []
        for row in rows:
            model_id = row.get("id") or row.get("name")
            if not isinstance(model_id, str) or not model_id.strip():
                raise ProviderDiscoveryError(
                    ProviderDiscoveryErrorCode.INVALID_CATALOG_PAYLOAD,
                    self._provider_id,
                    "Local provider model row missing non-empty 'id'/'name'",
                )
            ready = row.get("ready", True) is True
            lifecycle = ModelLifecycle(str(row.get("lifecycle", "active")))
            authorized = ready and lifecycle is not ModelLifecycle.SHUT_DOWN
            efforts = parse_efforts(row.get("supported_efforts"))
            rejected = parse_efforts(row.get("rejected_efforts")) or ()
            default_eff = (
                ReasoningEffort(str(row["default_effort"]))
                if row.get("default_effort") is not None
                else None
            )
            entries.append(
                ModelCatalogEntry(
                    identity=ModelIdentity(
                        provider_id=self._provider_id,
                        model_id=model_id,
                        snapshot_id=row.get("digest"),
                    ),
                    display_name=str(row.get("display_name") or model_id),
                    description=row.get("description"),
                    visibility=PickerVisibility(
                        hidden=bool(row.get("hidden", lifecycle is ModelLifecycle.SHUT_DOWN)),
                        default=bool(row.get("default", False)),
                        lifecycle=lifecycle,
                        retirement=parse_retirement(row.get("retirement")),
                    ),
                    authorization=DispatchAuthorization(
                        authorized=authorized,
                        availability=(
                            AvailabilityReason.AVAILABLE
                            if authorized
                            else AvailabilityReason(str(row.get("availability", "unavailable")))
                        ),
                        authority_source=AuthoritySource.RUNTIME_POLICY,
                        reason_detail=None if authorized else str(row.get("reason") or "local_model_not_ready"),
                        grant_scope="local:runtime" if authorized else None,
                    ),
                    efforts=EffortSupport(supported=efforts, default=default_eff, rejected=rejected),
                    service_tiers=ServiceTierSupport(
                        supported=(ServiceTier.STANDARD,),
                        default=ServiceTier.STANDARD,
                    ),
                    modalities=ModalitySupport(
                        inputs=parse_modalities(row.get("input_modalities")) or (Modality.TEXT,),
                        outputs=(Modality.TEXT,),
                    ),
                    features=FeatureSupport(
                        streaming=parse_support_state(row.get("streaming"), SupportState.SUPPORTED),
                        tool_calling=parse_support_state(row.get("tool_calling"), SupportState.UNSUPPORTED),
                        structured_output=parse_support_state(row.get("structured_output"), SupportState.UNKNOWN),
                        parallel_tool_calls=parse_support_state(
                            row.get("parallel_tool_calls"), SupportState.UNSUPPORTED
                        ),
                    ),
                    limits=parse_limits(
                        row.get("limits"),
                        wire_enforces=SupportState.SUPPORTED,
                        default_step_tokens=None,
                    ),
                    commercial=parse_commercial(row.get("commercial"), default_funding=FundingSource.LOCAL),
                )
            )
        return tuple(entries)
