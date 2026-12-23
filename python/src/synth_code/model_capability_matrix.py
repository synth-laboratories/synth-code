"""Static per-model capability documentation for all 10 Core-recognized models (SUB-628).

Mirrors `MODEL_CAPABILITY_MATRIX.json` (as of 2026-12-18). Documentation establishes
neither installed behavior nor route eligibility; null/unknown fields stay unknown.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from .model_catalog import (
    AuthoritySource,
    AvailabilityReason,
    CommercialMetadata,
    DispatchAuthorization,
    EffortSupport,
    FeatureSupport,
    FundingSource,
    Modality,
    ModalitySupport,
    ModelCatalogEntry,
    ModelCatalogError,
    ModelCatalogErrorCode,
    ModelIdentity,
    ModelLifecycle,
    ModelLimits,
    PickerVisibility,
    PrivacyPolicyRef,
    ReasoningEffort,
    RetirementMetadata,
    ServiceTier,
    ServiceTierSupport,
    SupportState,
)

__all__ = [
    "DOCUMENTED_MODELS",
    "DOCUMENTED_MODEL_IDS",
    "MATRIX_AS_OF",
    "CodeModeSupport",
    "DocumentedLifecycle",
    "DocumentedModelCapability",
    "DocumentedSignal",
    "InterleavedReasoningSupport",
    "ModelAffordances",
    "documented_capability",
    "documented_catalog_entry",
]

MATRIX_AS_OF = "2026-12-18"
_OPENAI_HARNESS_EFFORTS: tuple[ReasoningEffort, ...] = (
    ReasoningEffort.LOW,
    ReasoningEffort.MEDIUM,
    ReasoningEffort.HIGH,
    ReasoningEffort.XHIGH,
)


class CodeModeSupport(StrEnum):
    PORTABLE = "portable"
    NATIVE = "native"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class InterleavedReasoningSupport(StrEnum):
    RESPONSES_REPLAY = "responses_replay"
    CURRENT_TURN_REPLAY = "current_turn_replay"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class DocumentedLifecycle(StrEnum):
    CHECK_ROUTE = "check_route"
    DEPRECATED = "deprecated"
    SHUT_DOWN = "shut_down"
    SNAPSHOT_SHUT_DOWN_CHECK_ALIAS = "snapshot_shut_down_check_alias"


class DocumentedSignal(StrEnum):
    SUPPORTED = "supported"
    FAMILY_CANDIDATE = "family_candidate"
    DOCUMENTED_BETA = "documented_beta"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ModelAffordances:
    """Separate per-model runtime affordances; documented candidates never self-enable."""

    code_mode: CodeModeSupport = CodeModeSupport.UNKNOWN
    async_tools: SupportState = SupportState.UNKNOWN
    async_tools_documented: DocumentedSignal = DocumentedSignal.UNKNOWN
    cache_preserving_effort_change: SupportState = SupportState.UNKNOWN
    cache_preserving_effort_change_documented: DocumentedSignal = DocumentedSignal.UNKNOWN
    persistent_reasoning: SupportState = SupportState.UNKNOWN
    persistent_reasoning_documented: DocumentedSignal = DocumentedSignal.UNKNOWN
    persistent_reasoning_separate_from_max: bool = False
    interleaved_reasoning: InterleavedReasoningSupport = InterleavedReasoningSupport.UNKNOWN
    interleaved_reasoning_verified: bool = False
    structured_output: SupportState = SupportState.UNKNOWN
    tool_search: SupportState = SupportState.UNKNOWN
    parallel_tool_calls: SupportState = SupportState.UNKNOWN


@dataclass(frozen=True, slots=True)
class DocumentedModelCapability:
    """Static research inventory record for one model from `MODEL_CAPABILITY_MATRIX.json`."""

    model_id: str
    provider_id: str
    display_name: str
    route_default: bool
    document_url: str
    reference_scope: str
    documented_lifecycle: DocumentedLifecycle
    catalog_lifecycle: ModelLifecycle
    context_tokens: int | None
    max_input_tokens: int | None
    max_output_tokens: int | None
    step_output_tokens: int | None
    model_spec_output_tokens: int | None
    auto_compaction_threshold: int | None
    long_context_threshold: int | None
    send_output_limit: bool
    upstream_inputs: tuple[Modality, ...]
    registry_inputs: tuple[Modality, ...] | None
    harness_tiers: tuple[ServiceTier, ...]
    unsupported_tiers: tuple[ServiceTier, ...]
    documented_efforts: tuple[ReasoningEffort, ...] | None
    documented_default_effort: ReasoningEffort | None
    rejects_none: bool | None
    harness_picker_efforts: tuple[ReasoningEffort, ...]
    harness_default_effort: ReasoningEffort | None
    affordances: ModelAffordances
    effort_change_guidance: str
    note: str
    alias_resolution_required: bool = False
    upstream_alias_verified: bool = True
    rejected_alias_ids: tuple[str, ...] = ()
    live_verified: bool = False

    @property
    def rejected_efforts(self) -> tuple[ReasoningEffort, ...]:
        return (ReasoningEffort.NONE,) if self.rejects_none is True else ()


def _openai_doc(
    *,
    model_id: str,
    display_name: str,
    route_default: bool,
    documented_lifecycle: DocumentedLifecycle,
    catalog_lifecycle: ModelLifecycle,
    context_tokens: int,
    max_input_tokens: int | None,
    model_spec_output_tokens: int,
    upstream_inputs: tuple[Modality, ...],
    documented_efforts: tuple[ReasoningEffort, ...] | None,
    documented_default_effort: ReasoningEffort | None,
    rejects_none: bool | None,
    affordances: ModelAffordances,
    note: str,
    long_context_threshold: int | None = None,
    unsupported_tiers: tuple[ServiceTier, ...] = (),
    alias_resolution_required: bool = False,
) -> DocumentedModelCapability:
    return DocumentedModelCapability(
        model_id=model_id,
        provider_id="chatgpt-subscription",
        display_name=display_name,
        route_default=route_default,
        document_url=f"https://developers.openai.com/api/docs/models/{model_id}",
        reference_scope="OpenAI public API",
        documented_lifecycle=documented_lifecycle,
        catalog_lifecycle=catalog_lifecycle,
        context_tokens=context_tokens,
        max_input_tokens=max_input_tokens,
        max_output_tokens=128_000,
        step_output_tokens=32_768,
        model_spec_output_tokens=model_spec_output_tokens,
        auto_compaction_threshold=None,
        long_context_threshold=long_context_threshold,
        send_output_limit=False,
        upstream_inputs=upstream_inputs,
        registry_inputs=None,
        harness_tiers=(ServiceTier.STANDARD,),
        unsupported_tiers=unsupported_tiers,
        documented_efforts=documented_efforts,
        documented_default_effort=documented_default_effort,
        rejects_none=rejects_none,
        harness_picker_efforts=_OPENAI_HARNESS_EFFORTS,
        harness_default_effort=ReasoningEffort.MEDIUM,
        affordances=affordances,
        effort_change_guidance="after successful compaction unless verified safe",
        note=note,
        alias_resolution_required=alias_resolution_required,
        upstream_alias_verified=not alias_resolution_required,
        live_verified=False,
    )


_GPT6_FAMILY_AFFORDANCES = ModelAffordances(
    code_mode=CodeModeSupport.PORTABLE,
    async_tools=SupportState.UNKNOWN,
    async_tools_documented=DocumentedSignal.FAMILY_CANDIDATE,
    cache_preserving_effort_change=SupportState.UNKNOWN,
    cache_preserving_effort_change_documented=DocumentedSignal.FAMILY_CANDIDATE,
    persistent_reasoning=SupportState.UNKNOWN,
    interleaved_reasoning=InterleavedReasoningSupport.RESPONSES_REPLAY,
    interleaved_reasoning_verified=False,
    structured_output=SupportState.SUPPORTED,
    tool_search=SupportState.SUPPORTED,
    parallel_tool_calls=SupportState.UNSUPPORTED,
)

_GPT5_CODEX_AFFORDANCES = ModelAffordances(
    code_mode=CodeModeSupport.PORTABLE,
    interleaved_reasoning=InterleavedReasoningSupport.CURRENT_TURN_REPLAY,
    interleaved_reasoning_verified=False,
    structured_output=SupportState.SUPPORTED,
    tool_search=SupportState.UNKNOWN,
    parallel_tool_calls=SupportState.UNSUPPORTED,
)

_DOCUMENTED_LIST: tuple[DocumentedModelCapability, ...] = (
    DocumentedModelCapability(
        model_id="inkling-2-mini",
        provider_id="inkling-2-mini",
        display_name="Inkling 2 Mini",
        route_default=True,
        document_url="https://thinkingmachines.ai/model-card/inkling-2-mini/",
        reference_scope="Shoal v2 registry for limits and efforts, upstream card for modalities",
        documented_lifecycle=DocumentedLifecycle.CHECK_ROUTE,
        catalog_lifecycle=ModelLifecycle.ACTIVE,
        context_tokens=262_144,
        max_input_tokens=None,
        max_output_tokens=32_768,
        step_output_tokens=32_768,
        model_spec_output_tokens=None,
        auto_compaction_threshold=196_608,
        long_context_threshold=None,
        send_output_limit=True,
        upstream_inputs=(Modality.TEXT, Modality.IMAGE),
        registry_inputs=(Modality.TEXT,),
        harness_tiers=(ServiceTier.STANDARD,),
        unsupported_tiers=(),
        documented_efforts=(
            ReasoningEffort.NONE,
            ReasoningEffort.LOW,
            ReasoningEffort.MEDIUM,
            ReasoningEffort.HIGH,
            ReasoningEffort.XHIGH,
        ),
        documented_default_effort=None,
        rejects_none=False,
        harness_picker_efforts=(),
        harness_default_effort=None,
        affordances=ModelAffordances(
            code_mode=CodeModeSupport.PORTABLE, parallel_tool_calls=SupportState.UNSUPPORTED
        ),
        effort_change_guidance="no effort picker until verified",
        note="Registry advertises text only. Use the actual route limit despite the 1M upstream window.",
    ),
    DocumentedModelCapability(
        model_id="ember-1.1",
        provider_id="inkling-2-mini",
        display_name="Ember 1.1",
        route_default=False,
        document_url="https://dev.meta.ai/docs/muse-ember",
        reference_scope="Meta muse-ember-1.1 candidate only, alias unverified",
        documented_lifecycle=DocumentedLifecycle.CHECK_ROUTE,
        catalog_lifecycle=ModelLifecycle.ACTIVE,
        context_tokens=1_048_576,
        max_input_tokens=None,
        max_output_tokens=524_288,
        step_output_tokens=32_768,
        model_spec_output_tokens=None,
        auto_compaction_threshold=None,
        long_context_threshold=None,
        send_output_limit=True,
        upstream_inputs=(Modality.TEXT, Modality.IMAGE, Modality.VIDEO, Modality.AUDIO, Modality.PDF),
        registry_inputs=None,
        harness_tiers=(ServiceTier.STANDARD,),
        unsupported_tiers=(),
        documented_efforts=(
            ReasoningEffort.MINIMAL,
            ReasoningEffort.LOW,
            ReasoningEffort.MEDIUM,
            ReasoningEffort.HIGH,
            ReasoningEffort.XHIGH,
            ReasoningEffort.MAX,
        ),
        documented_default_effort=ReasoningEffort.MAX,
        rejects_none=True,
        harness_picker_efforts=(),
        harness_default_effort=None,
        affordances=ModelAffordances(
            code_mode=CodeModeSupport.PORTABLE, parallel_tool_calls=SupportState.UNSUPPORTED
        ),
        effort_change_guidance="no effort picker until verified",
        note="Verify upstream ID before inheriting any Meta features. An Inkling-only file grant excludes this model.",
        upstream_alias_verified=False,
        rejected_alias_ids=("muse-ember-1.1",),
    ),
    _openai_doc(
        model_id="gpt-6.3-astra",
        display_name="GPT-6.3 Astra",
        route_default=False,
        documented_lifecycle=DocumentedLifecycle.CHECK_ROUTE,
        catalog_lifecycle=ModelLifecycle.ACTIVE,
        context_tokens=1_050_000,
        max_input_tokens=922_000,
        model_spec_output_tokens=32_768,
        upstream_inputs=(Modality.TEXT, Modality.IMAGE, Modality.AUDIO),
        documented_efforts=(
            ReasoningEffort.LOW,
            ReasoningEffort.MEDIUM,
            ReasoningEffort.HIGH,
            ReasoningEffort.XHIGH,
            ReasoningEffort.MAX,
        ),
        documented_default_effort=None,
        rejects_none=True,
        unsupported_tiers=(ServiceTier.ULTRAFAST, ServiceTier.PRO),
        affordances=ModelAffordances(
            code_mode=CodeModeSupport.PORTABLE,
            async_tools=SupportState.UNKNOWN,
            async_tools_documented=DocumentedSignal.FAMILY_CANDIDATE,
            cache_preserving_effort_change=SupportState.UNKNOWN,
            cache_preserving_effort_change_documented=DocumentedSignal.FAMILY_CANDIDATE,
            persistent_reasoning=SupportState.UNKNOWN,
            persistent_reasoning_documented=DocumentedSignal.DOCUMENTED_BETA,
            persistent_reasoning_separate_from_max=True,
            interleaved_reasoning=InterleavedReasoningSupport.RESPONSES_REPLAY,
            interleaved_reasoning_verified=False,
            structured_output=SupportState.SUPPORTED,
            tool_search=SupportState.SUPPORTED,
            parallel_tool_calls=SupportState.UNSUPPORTED,
        ),
        note="Offer Persistent separately from max. Audio input, hosted video analysis and Fast are distinct. No Ultrafast or Pro.",
    ),
    _openai_doc(
        model_id="gpt-6.2-sol",
        display_name="GPT-6.2 Sol",
        route_default=True,
        documented_lifecycle=DocumentedLifecycle.CHECK_ROUTE,
        catalog_lifecycle=ModelLifecycle.ACTIVE,
        context_tokens=1_050_000,
        max_input_tokens=922_000,
        model_spec_output_tokens=32_768,
        upstream_inputs=(Modality.TEXT, Modality.IMAGE),
        documented_efforts=None,
        documented_default_effort=None,
        rejects_none=True,
        affordances=_GPT6_FAMILY_AFFORDANCES,
        note="Reject none. Probe max. Separate provider multi-agent beta and discounted background windows from local delegation.",
    ),
    _openai_doc(
        model_id="gpt-6.1-terra",
        display_name="GPT-6.1 Terra",
        route_default=False,
        documented_lifecycle=DocumentedLifecycle.CHECK_ROUTE,
        catalog_lifecycle=ModelLifecycle.ACTIVE,
        context_tokens=1_050_000,
        max_input_tokens=None,
        model_spec_output_tokens=32_768,
        upstream_inputs=(Modality.TEXT, Modality.IMAGE),
        documented_efforts=(
            ReasoningEffort.NONE,
            ReasoningEffort.LOW,
            ReasoningEffort.MEDIUM,
            ReasoningEffort.HIGH,
            ReasoningEffort.XHIGH,
            ReasoningEffort.MAX,
        ),
        documented_default_effort=ReasoningEffort.MEDIUM,
        rejects_none=False,
        affordances=_GPT6_FAMILY_AFFORDANCES,
        note="Check none and max. Use Responses for tools.",
    ),
    _openai_doc(
        model_id="gpt-6-luna",
        display_name="GPT-6 Luna",
        route_default=False,
        documented_lifecycle=DocumentedLifecycle.CHECK_ROUTE,
        catalog_lifecycle=ModelLifecycle.ACTIVE,
        context_tokens=1_050_000,
        max_input_tokens=None,
        model_spec_output_tokens=32_768,
        upstream_inputs=(Modality.TEXT, Modality.IMAGE),
        documented_efforts=(
            ReasoningEffort.NONE,
            ReasoningEffort.LOW,
            ReasoningEffort.MEDIUM,
            ReasoningEffort.HIGH,
            ReasoningEffort.XHIGH,
            ReasoningEffort.MAX,
        ),
        documented_default_effort=ReasoningEffort.MEDIUM,
        rejects_none=False,
        affordances=_GPT6_FAMILY_AFFORDANCES,
        note="Check none and max. Chat Completions function calling requires none.",
    ),
    _openai_doc(
        model_id="gpt-5.4",
        display_name="GPT-5.4",
        route_default=False,
        documented_lifecycle=DocumentedLifecycle.CHECK_ROUTE,
        catalog_lifecycle=ModelLifecycle.ACTIVE,
        context_tokens=1_050_000,
        max_input_tokens=None,
        model_spec_output_tokens=32_768,
        long_context_threshold=272_000,
        upstream_inputs=(Modality.TEXT, Modality.IMAGE),
        documented_efforts=(
            ReasoningEffort.NONE,
            ReasoningEffort.LOW,
            ReasoningEffort.MEDIUM,
            ReasoningEffort.HIGH,
            ReasoningEffort.XHIGH,
        ),
        documented_default_effort=ReasoningEffort.NONE,
        rejects_none=False,
        affordances=ModelAffordances(
            code_mode=CodeModeSupport.PORTABLE,
            interleaved_reasoning=InterleavedReasoningSupport.CURRENT_TURN_REPLAY,
            interleaved_reasoning_verified=False,
            structured_output=SupportState.SUPPORTED,
            tool_search=SupportState.SUPPORTED,
            parallel_tool_calls=SupportState.UNSUPPORTED,
        ),
        note="Check none. API default differs from harness medium. Budget long-context requests separately.",
    ),
    _openai_doc(
        model_id="gpt-5.3-codex",
        display_name="GPT-5.3 Codex",
        route_default=False,
        documented_lifecycle=DocumentedLifecycle.DEPRECATED,
        catalog_lifecycle=ModelLifecycle.DEPRECATED,
        context_tokens=400_000,
        max_input_tokens=None,
        model_spec_output_tokens=32_768,
        upstream_inputs=(Modality.TEXT, Modality.IMAGE),
        documented_efforts=_OPENAI_HARNESS_EFFORTS,
        documented_default_effort=None,
        rejects_none=False,
        affordances=_GPT5_CODEX_AFFORDANCES,
        note="Offer an explicit migration if unavailable. Preserve old run identity.",
    ),
    _openai_doc(
        model_id="gpt-5.2-codex",
        display_name="GPT-5.2 Codex",
        route_default=False,
        documented_lifecycle=DocumentedLifecycle.SHUT_DOWN,
        catalog_lifecycle=ModelLifecycle.SHUT_DOWN,
        context_tokens=400_000,
        max_input_tokens=None,
        model_spec_output_tokens=32_768,
        upstream_inputs=(Modality.TEXT, Modality.IMAGE),
        documented_efforts=_OPENAI_HARNESS_EFFORTS,
        documented_default_effort=None,
        rejects_none=False,
        affordances=_GPT5_CODEX_AFFORDANCES,
        note="Require positive subscription evidence before offering for new sessions.",
    ),
    _openai_doc(
        model_id="gpt-5-mini",
        display_name="GPT-5 Mini",
        route_default=False,
        documented_lifecycle=DocumentedLifecycle.SNAPSHOT_SHUT_DOWN_CHECK_ALIAS,
        catalog_lifecycle=ModelLifecycle.SHUT_DOWN,
        context_tokens=400_000,
        max_input_tokens=None,
        model_spec_output_tokens=16_384,
        upstream_inputs=(Modality.TEXT, Modality.IMAGE),
        documented_efforts=None,
        documented_default_effort=None,
        rejects_none=None,
        alias_resolution_required=True,
        affordances=_GPT5_CODEX_AFFORDANCES,
        note="Resolve the alias and verify efforts, especially xhigh, before advertising.",
    ),
)

DOCUMENTED_MODELS: Mapping[str, DocumentedModelCapability] = {
    item.model_id: item for item in _DOCUMENTED_LIST
}
DOCUMENTED_MODEL_IDS: tuple[str, ...] = tuple(DOCUMENTED_MODELS)


def documented_capability(model_id: str) -> DocumentedModelCapability | None:
    """Return the static documented capability record for `model_id`, or `None` if unseen."""
    return DOCUMENTED_MODELS.get(model_id)


def documented_catalog_entry(model_id: str) -> ModelCatalogEntry:
    """Project a documented model into a bundled, non-authorizing `ModelCatalogEntry`."""
    doc = DOCUMENTED_MODELS.get(model_id)
    if doc is None:
        raise ModelCatalogError(
            ModelCatalogErrorCode.MODEL_NOT_FOUND, "model_id", f"no documented record for {model_id!r}"
        )
    availability = (
        AvailabilityReason.SHUT_DOWN
        if doc.catalog_lifecycle is ModelLifecycle.SHUT_DOWN
        else (
            AvailabilityReason.DEPRECATED
            if doc.catalog_lifecycle is ModelLifecycle.DEPRECATED
            else AvailabilityReason.UNAVAILABLE
        )
    )
    retirement = (
        RetirementMetadata(migration_note=doc.note, requires_explicit_migration=True)
        if doc.catalog_lifecycle in (ModelLifecycle.DEPRECATED, ModelLifecycle.SHUT_DOWN)
        else None
    )
    inputs = doc.registry_inputs if doc.registry_inputs is not None else doc.upstream_inputs
    is_openai = doc.provider_id == "chatgpt-subscription"
    return ModelCatalogEntry(
        identity=ModelIdentity(provider_id=doc.provider_id, model_id=doc.model_id),
        display_name=doc.display_name,
        description=doc.note,
        visibility=PickerVisibility(
            hidden=doc.catalog_lifecycle is ModelLifecycle.SHUT_DOWN,
            default=doc.route_default,
            lifecycle=doc.catalog_lifecycle,
            retirement=retirement,
        ),
        authorization=DispatchAuthorization(
            authorized=False,
            availability=availability,
            authority_source=AuthoritySource.PROVIDER_ADVISORY,
            reason_detail="bundled documentation does not grant route eligibility",
        ),
        efforts=EffortSupport(
            supported=doc.documented_efforts,
            default=doc.documented_default_effort,
            rejected=doc.rejected_efforts,
        ),
        service_tiers=ServiceTierSupport(
            supported=doc.harness_tiers,
            default=doc.harness_tiers[0] if doc.harness_tiers else None,
        ),
        modalities=ModalitySupport(inputs=inputs, outputs=(Modality.TEXT,)),
        features=FeatureSupport(
            streaming=SupportState.SUPPORTED if is_openai else SupportState.UNKNOWN,
            tool_calling=SupportState.SUPPORTED if is_openai else SupportState.UNKNOWN,
            structured_output=doc.affordances.structured_output,
            parallel_tool_calls=doc.affordances.parallel_tool_calls,
        ),
        limits=ModelLimits(
            context_tokens=doc.context_tokens,
            max_input_tokens=doc.max_input_tokens,
            max_output_tokens=doc.max_output_tokens,
            step_output_tokens=doc.step_output_tokens,
            auto_compaction_threshold_tokens=doc.auto_compaction_threshold,
            long_context_threshold_tokens=doc.long_context_threshold,
            wire_enforces_output_limit=(
                SupportState.SUPPORTED if doc.send_output_limit else SupportState.UNSUPPORTED
            ),
        ),
        commercial=CommercialMetadata(
            funding_source=FundingSource.CHATGPT_SUBSCRIPTION if is_openai else FundingSource.UNKNOWN,
            privacy_policy_ref=PrivacyPolicyRef(
                policy_id=f"doc:{doc.model_id}",
                url=doc.document_url,
                zero_data_retention=SupportState.UNKNOWN,
                as_of=MATRIX_AS_OF,
            ),
        ),
    )
