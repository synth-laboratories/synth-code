"""Core entry structs and plugin ingress boundary for the shared model catalog (SUB-611)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from .model_catalog_schema import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    MODEL_CATALOG_SCHEMA_MAJOR,
    MODEL_CATALOG_SCHEMA_VERSION,
    _ABSENT,
    _CURSOR_BYTES_MAX,
    _DESCRIPTION_MAX,
    AuthoritySource,
    AvailabilityReason,
    CatalogFreshness,
    CatalogOrigin,
    CatalogUpdateReason,
    FundingSource,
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
    opt_enum_tuple,
    opt_int,
    opt_str,
    req_bool,
    req_enum,
    req_str,
    validate_schema_version,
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
    "Modality",
    "ModalitySupport",
    "ModelCatalogEntry",
    "ModelCatalogError",
    "ModelCatalogErrorCode",
    "ModelIdentity",
    "ModelLifecycle",
    "ModelLimits",
    "PickerVisibility",
    "PriceUnits",
    "PrivacyPolicyRef",
    "ReasoningEffort",
    "RetirementMetadata",
    "SelectionApplyTiming",
    "ServiceTier",
    "ServiceTierSupport",
    "SupportState",
    "parse_plugin_model_advertisement",
]


@dataclass(frozen=True, slots=True)
class CatalogScope:
    """Identity scope for all model catalog reads, selections, and updates."""

    provider: str | None = None
    account: str | None = None
    workspace: str | None = None
    session: str | None = None
    role: str | None = None

    _KEYS = frozenset({"provider", "account", "workspace", "session", "role"})

    def __post_init__(self) -> None:
        for name in ("provider", "account", "workspace", "session", "role"):
            val = getattr(self, name)
            if val is not None:
                check_nonempty_str(val, f"scope.{name}")

    def to_payload(self) -> dict[str, str | None]:
        return {
            "provider": self.provider,
            "account": self.account,
            "workspace": self.workspace,
            "session": self.session,
            "role": self.role,
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "scope") -> CatalogScope:
        d = check_mapping(raw, path, cls._KEYS)
        return cls(
            provider=opt_str(d, "provider", f"{path}.provider"),
            account=opt_str(d, "account", f"{path}.account"),
            workspace=opt_str(d, "workspace", f"{path}.workspace"),
            session=opt_str(d, "session", f"{path}.session"),
            role=opt_str(d, "role", f"{path}.role"),
        )


@dataclass(frozen=True, slots=True)
class ModelIdentity:
    """Stable provider-qualified model identity; separate from visibility and auth."""

    provider_id: str
    model_id: str
    snapshot_id: str | None = None
    alias_of: str | None = None

    _KEYS = frozenset({"provider_id", "model_id", "snapshot_id", "alias_of"})

    def __post_init__(self) -> None:
        check_nonempty_str(self.provider_id, "identity.provider_id")
        check_nonempty_str(self.model_id, "identity.model_id")
        if self.snapshot_id is not None:
            check_nonempty_str(self.snapshot_id, "identity.snapshot_id")
        if self.alias_of is not None:
            check_nonempty_str(self.alias_of, "identity.alias_of")

    @property
    def canonical_key(self) -> tuple[str, str]:
        return (self.provider_id, self.model_id)

    def to_payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {"provider_id": self.provider_id, "model_id": self.model_id}
        if self.snapshot_id is not None:
            out["snapshot_id"] = self.snapshot_id
        if self.alias_of is not None:
            out["alias_of"] = self.alias_of
        return out

    @classmethod
    def from_payload(cls, raw: object, path: str = "identity") -> ModelIdentity:
        d = check_mapping(raw, path, cls._KEYS)
        return cls(
            provider_id=req_str(d, "provider_id", f"{path}.provider_id"),
            model_id=req_str(d, "model_id", f"{path}.model_id"),
            snapshot_id=opt_str(d, "snapshot_id", f"{path}.snapshot_id"),
            alias_of=opt_str(d, "alias_of", f"{path}.alias_of"),
        )


@dataclass(frozen=True, slots=True)
class RetirementMetadata:
    """Deprecation, shutdown, and explicit upgrade/migration metadata."""

    retired_at: str | None = None
    shutdown_at: str | None = None
    replacement_provider_id: str | None = None
    replacement_model_id: str | None = None
    migration_note: str | None = None
    requires_explicit_migration: bool = True

    _KEYS = frozenset({
        "retired_at", "shutdown_at", "replacement_provider_id",
        "replacement_model_id", "migration_note", "requires_explicit_migration",
    })

    def __post_init__(self) -> None:
        check_timestamp(self.retired_at, "retirement.retired_at")
        check_timestamp(self.shutdown_at, "retirement.shutdown_at")
        if self.replacement_provider_id is not None:
            check_nonempty_str(self.replacement_provider_id, "retirement.replacement_provider_id")
        if self.replacement_model_id is not None:
            check_nonempty_str(self.replacement_model_id, "retirement.replacement_model_id")
        if self.migration_note is not None:
            check_nonempty_str(self.migration_note, "retirement.migration_note", limit=_DESCRIPTION_MAX)
        if type(self.requires_explicit_migration) is not bool:
            raise ModelCatalogError(
                ModelCatalogErrorCode.WRONG_TYPE, "retirement.requires_explicit_migration", "bool"
            )

    def to_payload(self) -> dict[str, Any]:
        return {
            "retired_at": self.retired_at,
            "shutdown_at": self.shutdown_at,
            "replacement_provider_id": self.replacement_provider_id,
            "replacement_model_id": self.replacement_model_id,
            "migration_note": self.migration_note,
            "requires_explicit_migration": self.requires_explicit_migration,
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "retirement") -> RetirementMetadata:
        d = check_mapping(raw, path, cls._KEYS)
        return cls(
            retired_at=check_timestamp(opt_str(d, "retired_at", f"{path}.retired_at"), f"{path}.retired_at"),
            shutdown_at=check_timestamp(opt_str(d, "shutdown_at", f"{path}.shutdown_at"), f"{path}.shutdown_at"),
            replacement_provider_id=opt_str(d, "replacement_provider_id", f"{path}.replacement_provider_id"),
            replacement_model_id=opt_str(d, "replacement_model_id", f"{path}.replacement_model_id"),
            migration_note=opt_str(d, "migration_note", f"{path}.migration_note", limit=_DESCRIPTION_MAX),
            requires_explicit_migration=req_bool(
                d, "requires_explicit_migration", f"{path}.requires_explicit_migration", default=True
            ),
        )


@dataclass(frozen=True, slots=True)
class PickerVisibility:
    """Picker visibility and lifecycle; strictly separate from identity and authorization."""

    hidden: bool = False
    default: bool = False
    lifecycle: ModelLifecycle = ModelLifecycle.ACTIVE
    retirement: RetirementMetadata | None = None

    _KEYS = frozenset({"hidden", "default", "lifecycle", "retirement"})

    def __post_init__(self) -> None:
        if type(self.hidden) is not bool or type(self.default) is not bool:
            raise ModelCatalogError(ModelCatalogErrorCode.WRONG_TYPE, "visibility", "flags must be bool")
        if not isinstance(self.lifecycle, ModelLifecycle):
            raise ModelCatalogError(ModelCatalogErrorCode.WRONG_TYPE, "visibility.lifecycle", "enum")
        if self.default and self.lifecycle is ModelLifecycle.SHUT_DOWN:
            raise ModelCatalogError(
                ModelCatalogErrorCode.INVALID_VALUE, "visibility.default", "shut_down cannot be default"
            )

    def to_payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "hidden": self.hidden,
            "default": self.default,
            "lifecycle": self.lifecycle.value,
        }
        if self.retirement is not None:
            out["retirement"] = self.retirement.to_payload()
        return out

    @classmethod
    def from_payload(cls, raw: object, path: str = "visibility") -> PickerVisibility:
        d = check_mapping(raw, path, cls._KEYS)
        ret = d.get("retirement")
        return cls(
            hidden=req_bool(d, "hidden", f"{path}.hidden", default=False),
            default=req_bool(d, "default", f"{path}.default", default=False),
            lifecycle=req_enum(d, "lifecycle", f"{path}.lifecycle", ModelLifecycle, default=ModelLifecycle.ACTIVE),
            retirement=RetirementMetadata.from_payload(ret, f"{path}.retirement") if ret is not None else None,
        )


@dataclass(frozen=True, slots=True)
class DispatchAuthorization:
    """Runtime-owned dispatch authorization and explicit availability reason."""

    authorized: bool = False
    availability: AvailabilityReason = AvailabilityReason.UNAVAILABLE
    authority_source: AuthoritySource = AuthoritySource.PROVIDER_ADVISORY
    reason_detail: str | None = None
    grant_scope: str | None = None

    _KEYS = frozenset({"authorized", "availability", "authority_source", "reason_detail", "grant_scope"})

    def __post_init__(self) -> None:
        if type(self.authorized) is not bool:
            raise ModelCatalogError(ModelCatalogErrorCode.WRONG_TYPE, "authorization.authorized", "bool")
        if not isinstance(self.availability, AvailabilityReason):
            raise ModelCatalogError(ModelCatalogErrorCode.WRONG_TYPE, "authorization.availability", "enum")
        if not isinstance(self.authority_source, AuthoritySource):
            raise ModelCatalogError(ModelCatalogErrorCode.WRONG_TYPE, "authorization.authority_source", "enum")
        if self.authorized and self.authority_source is not AuthoritySource.RUNTIME_POLICY:
            raise ModelCatalogError(
                ModelCatalogErrorCode.PLUGIN_AUTHORIZATION_FORBIDDEN,
                "authorization.authority_source",
                "only runtime_policy may grant dispatch authorization",
            )
        if self.authorized and self.availability is not AvailabilityReason.AVAILABLE:
            raise ModelCatalogError(
                ModelCatalogErrorCode.AUTHORIZATION_INVARIANT_VIOLATED,
                "authorization.availability",
                f"authorized model requires availability='available', got {self.availability!r}",
            )
        if self.reason_detail is not None:
            check_nonempty_str(self.reason_detail, "authorization.reason_detail", limit=_DESCRIPTION_MAX)
        if self.grant_scope is not None:
            check_nonempty_str(self.grant_scope, "authorization.grant_scope")

    def to_payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "authorized": self.authorized,
            "availability": self.availability.value,
            "authority_source": self.authority_source.value,
        }
        if self.reason_detail is not None:
            out["reason_detail"] = self.reason_detail
        if self.grant_scope is not None:
            out["grant_scope"] = self.grant_scope
        return out

    @classmethod
    def from_payload(cls, raw: object, path: str = "authorization") -> DispatchAuthorization:
        d = check_mapping(raw, path, cls._KEYS)
        return cls(
            authorized=req_bool(d, "authorized", f"{path}.authorized", default=False),
            availability=req_enum(
                d, "availability", f"{path}.availability", AvailabilityReason, default=AvailabilityReason.UNAVAILABLE
            ),
            authority_source=req_enum(
                d,
                "authority_source",
                f"{path}.authority_source",
                AuthoritySource,
                default=AuthoritySource.PROVIDER_ADVISORY,
            ),
            reason_detail=opt_str(d, "reason_detail", f"{path}.reason_detail", limit=_DESCRIPTION_MAX),
            grant_scope=opt_str(d, "grant_scope", f"{path}.grant_scope"),
        )


@dataclass(frozen=True, slots=True)
class EffortSupport:
    """Reasoning effort contract; `supported=None` means unverified/unknown."""

    supported: tuple[ReasoningEffort, ...] | None = None
    default: ReasoningEffort | None = None
    rejected: tuple[ReasoningEffort, ...] = ()

    _KEYS = frozenset({"supported", "default", "rejected"})

    def __post_init__(self) -> None:
        rejected_set = set(self.rejected)
        if len(rejected_set) != len(self.rejected):
            raise ModelCatalogError(ModelCatalogErrorCode.INVALID_VALUE, "efforts.rejected", "duplicate")
        if self.supported is not None:
            supported_set = set(self.supported)
            if len(supported_set) != len(self.supported):
                raise ModelCatalogError(ModelCatalogErrorCode.INVALID_VALUE, "efforts.supported", "duplicate")
            if supported_set & rejected_set:
                raise ModelCatalogError(
                    ModelCatalogErrorCode.INVALID_VALUE, "efforts.supported", "overlaps rejected"
                )
        if self.default is not None:
            if self.default in rejected_set:
                raise ModelCatalogError(ModelCatalogErrorCode.INVALID_VALUE, "efforts.default", "is rejected")
            if self.supported is not None and self.default not in self.supported:
                raise ModelCatalogError(
                    ModelCatalogErrorCode.INVALID_VALUE, "efforts.default", "not in supported"
                )

    def to_payload(self) -> dict[str, Any]:
        return {
            "supported": [e.value for e in self.supported] if self.supported is not None else None,
            "default": self.default.value if self.default is not None else None,
            "rejected": [e.value for e in self.rejected],
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "efforts") -> EffortSupport:
        d = check_mapping(raw, path, cls._KEYS)
        rejected = opt_enum_tuple(d, "rejected", f"{path}.rejected", ReasoningEffort)
        return cls(
            supported=opt_enum_tuple(d, "supported", f"{path}.supported", ReasoningEffort),
            default=opt_enum(d, "default", f"{path}.default", ReasoningEffort),
            rejected=rejected if rejected is not None else (),
        )


@dataclass(frozen=True, slots=True)
class ServiceTierSupport:
    supported: tuple[ServiceTier, ...] | None = None
    default: ServiceTier | None = None

    _KEYS = frozenset({"supported", "default"})

    def __post_init__(self) -> None:
        if self.default is not None and self.supported is not None and self.default not in self.supported:
            raise ModelCatalogError(
                ModelCatalogErrorCode.INVALID_VALUE, "service_tiers.default", "not in supported"
            )

    def to_payload(self) -> dict[str, Any]:
        return {
            "supported": [t.value for t in self.supported] if self.supported is not None else None,
            "default": self.default.value if self.default is not None else None,
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "service_tiers") -> ServiceTierSupport:
        d = check_mapping(raw, path, cls._KEYS)
        return cls(
            supported=opt_enum_tuple(d, "supported", f"{path}.supported", ServiceTier),
            default=opt_enum(d, "default", f"{path}.default", ServiceTier),
        )


@dataclass(frozen=True, slots=True)
class ModalitySupport:
    inputs: tuple[Modality, ...] | None = None
    outputs: tuple[Modality, ...] | None = None

    _KEYS = frozenset({"inputs", "outputs"})

    def to_payload(self) -> dict[str, Any]:
        return {
            "inputs": [m.value for m in self.inputs] if self.inputs is not None else None,
            "outputs": [m.value for m in self.outputs] if self.outputs is not None else None,
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "modalities") -> ModalitySupport:
        d = check_mapping(raw, path, cls._KEYS)
        return cls(
            inputs=opt_enum_tuple(d, "inputs", f"{path}.inputs", Modality),
            outputs=opt_enum_tuple(d, "outputs", f"{path}.outputs", Modality),
        )


@dataclass(frozen=True, slots=True)
class FeatureSupport:
    streaming: SupportState = SupportState.UNKNOWN
    tool_calling: SupportState = SupportState.UNKNOWN
    structured_output: SupportState = SupportState.UNKNOWN
    parallel_tool_calls: SupportState = SupportState.UNKNOWN

    _KEYS = frozenset({"streaming", "tool_calling", "structured_output", "parallel_tool_calls"})

    def to_payload(self) -> dict[str, str]:
        return {
            "streaming": self.streaming.value,
            "tool_calling": self.tool_calling.value,
            "structured_output": self.structured_output.value,
            "parallel_tool_calls": self.parallel_tool_calls.value,
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "features") -> FeatureSupport:
        d = check_mapping(raw, path, cls._KEYS)
        return cls(
            streaming=req_enum(d, "streaming", f"{path}.streaming", SupportState, default=SupportState.UNKNOWN),
            tool_calling=req_enum(d, "tool_calling", f"{path}.tool_calling", SupportState, default=SupportState.UNKNOWN),
            structured_output=req_enum(
                d, "structured_output", f"{path}.structured_output", SupportState, default=SupportState.UNKNOWN
            ),
            parallel_tool_calls=req_enum(
                d, "parallel_tool_calls", f"{path}.parallel_tool_calls", SupportState, default=SupportState.UNKNOWN
            ),
        )


@dataclass(frozen=True, slots=True)
class ModelLimits:
    """Positive token ceilings; absent/unknown limits remain `None`, never `0`."""

    context_tokens: int | None = None
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    step_output_tokens: int | None = None
    auto_compaction_threshold_tokens: int | None = None
    long_context_threshold_tokens: int | None = None
    wire_enforces_output_limit: SupportState = SupportState.UNKNOWN

    _KEYS = frozenset({
        "context_tokens", "max_input_tokens", "max_output_tokens", "step_output_tokens",
        "auto_compaction_threshold_tokens", "long_context_threshold_tokens", "wire_enforces_output_limit",
    })

    def __post_init__(self) -> None:
        for name in (
            "context_tokens", "max_input_tokens", "max_output_tokens",
            "step_output_tokens", "auto_compaction_threshold_tokens", "long_context_threshold_tokens",
        ):
            val = getattr(self, name)
            if val is not None and (type(val) is not int or val <= 0):
                raise ModelCatalogError(
                    ModelCatalogErrorCode.INVALID_VALUE, f"limits.{name}", "must be positive int or None"
                )

    def to_payload(self) -> dict[str, Any]:
        return {
            "context_tokens": self.context_tokens,
            "max_input_tokens": self.max_input_tokens,
            "max_output_tokens": self.max_output_tokens,
            "step_output_tokens": self.step_output_tokens,
            "auto_compaction_threshold_tokens": self.auto_compaction_threshold_tokens,
            "long_context_threshold_tokens": self.long_context_threshold_tokens,
            "wire_enforces_output_limit": self.wire_enforces_output_limit.value,
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "limits") -> ModelLimits:
        d = check_mapping(raw, path, cls._KEYS)
        return cls(
            context_tokens=opt_int(d, "context_tokens", f"{path}.context_tokens"),
            max_input_tokens=opt_int(d, "max_input_tokens", f"{path}.max_input_tokens"),
            max_output_tokens=opt_int(d, "max_output_tokens", f"{path}.max_output_tokens"),
            step_output_tokens=opt_int(d, "step_output_tokens", f"{path}.step_output_tokens"),
            auto_compaction_threshold_tokens=opt_int(
                d, "auto_compaction_threshold_tokens", f"{path}.auto_compaction_threshold_tokens"
            ),
            long_context_threshold_tokens=opt_int(
                d, "long_context_threshold_tokens", f"{path}.long_context_threshold_tokens"
            ),
            wire_enforces_output_limit=req_enum(
                d, "wire_enforces_output_limit", f"{path}.wire_enforces_output_limit", SupportState, default=SupportState.UNKNOWN
            ),
        )


@dataclass(frozen=True, slots=True)
class PriceUnits:
    """Explicit monetary price units in integer micros; unknown rates remain `None`."""

    unit: str
    currency: str = "USD"
    input_micros_per_unit: int | None = None
    output_micros_per_unit: int | None = None
    cached_input_micros_per_unit: int | None = None
    long_context_input_micros_per_unit: int | None = None

    _KEYS = frozenset({
        "unit", "currency", "input_micros_per_unit", "output_micros_per_unit",
        "cached_input_micros_per_unit", "long_context_input_micros_per_unit",
    })

    def __post_init__(self) -> None:
        check_nonempty_str(self.unit, "price_units.unit")
        check_nonempty_str(self.currency, "price_units.currency", limit=16)
        for name in (
            "input_micros_per_unit", "output_micros_per_unit",
            "cached_input_micros_per_unit", "long_context_input_micros_per_unit",
        ):
            val = getattr(self, name)
            if val is not None and (type(val) is not int or val < 0):
                raise ModelCatalogError(
                    ModelCatalogErrorCode.INVALID_VALUE, f"price_units.{name}", "must be >= 0 or None"
                )

    def to_payload(self) -> dict[str, Any]:
        return {
            "unit": self.unit,
            "currency": self.currency,
            "input_micros_per_unit": self.input_micros_per_unit,
            "output_micros_per_unit": self.output_micros_per_unit,
            "cached_input_micros_per_unit": self.cached_input_micros_per_unit,
            "long_context_input_micros_per_unit": self.long_context_input_micros_per_unit,
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "price_units") -> PriceUnits:
        d = check_mapping(raw, path, cls._KEYS)
        return cls(
            unit=req_str(d, "unit", f"{path}.unit"),
            currency=opt_str(d, "currency", f"{path}.currency", limit=16) or "USD",
            input_micros_per_unit=opt_int(d, "input_micros_per_unit", f"{path}.input_micros_per_unit", min_value=0),
            output_micros_per_unit=opt_int(d, "output_micros_per_unit", f"{path}.output_micros_per_unit", min_value=0),
            cached_input_micros_per_unit=opt_int(
                d, "cached_input_micros_per_unit", f"{path}.cached_input_micros_per_unit", min_value=0
            ),
            long_context_input_micros_per_unit=opt_int(
                d, "long_context_input_micros_per_unit", f"{path}.long_context_input_micros_per_unit", min_value=0
            ),
        )


@dataclass(frozen=True, slots=True)
class PrivacyPolicyRef:
    policy_id: str
    url: str | None = None
    summary: str | None = None
    zero_data_retention: SupportState = SupportState.UNKNOWN
    as_of: str | None = None

    _KEYS = frozenset({"policy_id", "url", "summary", "zero_data_retention", "as_of"})

    def __post_init__(self) -> None:
        check_nonempty_str(self.policy_id, "privacy_policy_ref.policy_id")
        if self.url is not None:
            check_nonempty_str(self.url, "privacy_policy_ref.url")
        if self.summary is not None:
            check_nonempty_str(self.summary, "privacy_policy_ref.summary", limit=_DESCRIPTION_MAX)
        if self.as_of is not None:
            check_nonempty_str(self.as_of, "privacy_policy_ref.as_of", limit=64)

    def to_payload(self) -> dict[str, Any]:
        return {
            "policy_id": self.policy_id,
            "url": self.url,
            "summary": self.summary,
            "zero_data_retention": self.zero_data_retention.value,
            "as_of": self.as_of,
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "privacy_policy_ref") -> PrivacyPolicyRef:
        d = check_mapping(raw, path, cls._KEYS)
        return cls(
            policy_id=req_str(d, "policy_id", f"{path}.policy_id"),
            url=opt_str(d, "url", f"{path}.url"),
            summary=opt_str(d, "summary", f"{path}.summary", limit=_DESCRIPTION_MAX),
            zero_data_retention=req_enum(
                d, "zero_data_retention", f"{path}.zero_data_retention", SupportState, default=SupportState.UNKNOWN
            ),
            as_of=opt_str(d, "as_of", f"{path}.as_of", limit=64),
        )


@dataclass(frozen=True, slots=True)
class CommercialMetadata:
    funding_source: FundingSource = FundingSource.UNKNOWN
    price_units: PriceUnits | None = None
    privacy_policy_ref: PrivacyPolicyRef | None = None

    _KEYS = frozenset({"funding_source", "price_units", "privacy_policy_ref"})

    def to_payload(self) -> dict[str, Any]:
        return {
            "funding_source": self.funding_source.value,
            "price_units": self.price_units.to_payload() if self.price_units is not None else None,
            "privacy_policy_ref": (
                self.privacy_policy_ref.to_payload() if self.privacy_policy_ref is not None else None
            ),
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "commercial") -> CommercialMetadata:
        d = check_mapping(raw, path, cls._KEYS)
        p, pr = d.get("price_units"), d.get("privacy_policy_ref")
        return cls(
            funding_source=req_enum(
                d, "funding_source", f"{path}.funding_source", FundingSource, default=FundingSource.UNKNOWN
            ),
            price_units=PriceUnits.from_payload(p, f"{path}.price_units") if p is not None else None,
            privacy_policy_ref=(
                PrivacyPolicyRef.from_payload(pr, f"{path}.privacy_policy_ref") if pr is not None else None
            ),
        )


@dataclass(frozen=True, slots=True)
class ModelCatalogEntry:
    """One model advertised in a scoped catalog response."""

    identity: ModelIdentity
    display_name: str
    description: str | None = None
    visibility: PickerVisibility = PickerVisibility()
    authorization: DispatchAuthorization = DispatchAuthorization()
    efforts: EffortSupport = EffortSupport()
    service_tiers: ServiceTierSupport = ServiceTierSupport()
    modalities: ModalitySupport = ModalitySupport()
    features: FeatureSupport = FeatureSupport()
    limits: ModelLimits = ModelLimits()
    commercial: CommercialMetadata = CommercialMetadata()

    _KEYS = frozenset({
        "identity", "display_name", "description", "visibility", "authorization",
        "efforts", "service_tiers", "modalities", "features", "limits", "commercial",
    })

    def __post_init__(self) -> None:
        check_nonempty_str(self.display_name, "entry.display_name")
        if self.description is not None:
            check_nonempty_str(self.description, "entry.description", limit=_DESCRIPTION_MAX)

    @property
    def sort_key(self) -> tuple[str, int, int, str]:
        return (
            self.identity.provider_id,
            0 if self.visibility.default else 1,
            0 if not self.visibility.hidden else 1,
            self.identity.model_id,
        )

    def with_runtime_authorization(
        self,
        *,
        authorized: bool,
        availability: AvailabilityReason,
        origin: CatalogOrigin,
        reason_detail: str | None = None,
        grant_scope: str | None = None,
    ) -> ModelCatalogEntry:
        """Apply trusted runtime dispatch authorization (never granted from cached/bundled origins)."""
        if authorized and origin is not CatalogOrigin.LIVE:
            raise ModelCatalogError(
                ModelCatalogErrorCode.AUTHORIZATION_INVARIANT_VIOLATED,
                "authorization.authorized",
                f"origin={origin.value!r} cannot grant dispatch authorization; live evidence required",
            )
        return replace(
            self,
            authorization=DispatchAuthorization(
                authorized=authorized,
                availability=availability,
                authority_source=AuthoritySource.RUNTIME_POLICY,
                reason_detail=reason_detail,
                grant_scope=grant_scope,
            ),
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "identity": self.identity.to_payload(),
            "display_name": self.display_name,
            "description": self.description,
            "visibility": self.visibility.to_payload(),
            "authorization": self.authorization.to_payload(),
            "efforts": self.efforts.to_payload(),
            "service_tiers": self.service_tiers.to_payload(),
            "modalities": self.modalities.to_payload(),
            "features": self.features.to_payload(),
            "limits": self.limits.to_payload(),
            "commercial": self.commercial.to_payload(),
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "entry") -> ModelCatalogEntry:
        d = check_mapping(raw, path, cls._KEYS)
        if "identity" not in d:
            raise ModelCatalogError(ModelCatalogErrorCode.MISSING_FIELD, f"{path}.identity", "required")
        return cls(
            identity=ModelIdentity.from_payload(d["identity"], f"{path}.identity"),
            display_name=req_str(d, "display_name", f"{path}.display_name"),
            description=opt_str(d, "description", f"{path}.description", limit=_DESCRIPTION_MAX),
            visibility=PickerVisibility.from_payload(d["visibility"], f"{path}.visibility") if d.get("visibility") is not None else PickerVisibility(),
            authorization=DispatchAuthorization.from_payload(d["authorization"], f"{path}.authorization") if d.get("authorization") is not None else DispatchAuthorization(),
            efforts=EffortSupport.from_payload(d["efforts"], f"{path}.efforts") if d.get("efforts") is not None else EffortSupport(),
            service_tiers=ServiceTierSupport.from_payload(d["service_tiers"], f"{path}.service_tiers") if d.get("service_tiers") is not None else ServiceTierSupport(),
            modalities=ModalitySupport.from_payload(d["modalities"], f"{path}.modalities") if d.get("modalities") is not None else ModalitySupport(),
            features=FeatureSupport.from_payload(d["features"], f"{path}.features") if d.get("features") is not None else FeatureSupport(),
            limits=ModelLimits.from_payload(d["limits"], f"{path}.limits") if d.get("limits") is not None else ModelLimits(),
            commercial=CommercialMetadata.from_payload(d["commercial"], f"{path}.commercial") if d.get("commercial") is not None else CommercialMetadata(),
        )


def parse_plugin_model_advertisement(
    raw: Mapping[str, Any], *, expected_provider_id: str | None = None, path: str = "plugin_entry"
) -> ModelCatalogEntry:
    """Ingest a plugin-supplied model entry; rejects any attempt to self-grant dispatch access."""
    entry = ModelCatalogEntry.from_payload(raw, path=path)
    if expected_provider_id is not None and entry.identity.provider_id != expected_provider_id:
        raise ModelCatalogError(
            ModelCatalogErrorCode.INVALID_VALUE,
            f"{path}.identity.provider_id",
            f"plugin for {expected_provider_id!r} cannot advertise {entry.identity.provider_id!r}",
        )
    if entry.authorization.authorized or entry.authorization.authority_source is AuthoritySource.RUNTIME_POLICY:
        raise ModelCatalogError(
            ModelCatalogErrorCode.PLUGIN_AUTHORIZATION_FORBIDDEN,
            f"{path}.authorization",
            "provider plugin cannot assert runtime_policy or grant itself dispatch access",
        )
    advisory_availability = (
        AvailabilityReason.UNAVAILABLE
        if entry.authorization.availability is AvailabilityReason.AVAILABLE
        else entry.authorization.availability
    )
    return replace(
        entry,
        authorization=DispatchAuthorization(
            authorized=False,
            availability=advisory_availability,
            authority_source=AuthoritySource.PROVIDER_ADVISORY,
            reason_detail=entry.authorization.reason_detail,
            grant_scope=None,
        ),
    )
