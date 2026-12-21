"""Independent per-role model binding, effort policy integration, and history preservation (SUB-614).

Resolves Core, Manager, Advisor, Visualizer, user-defined roles (e.g. Statistician),
and subagents independently. Every selection is bound to the exact 9-tuple
`(provider_id, account_id, model_id, effort, service_tier, execution_mode, role,
session_id, catalog_revision)`. Integrates `ReasoningEffortController` (SUB-631) and
preserves historical selections cleanly after model retirement or hiding without ever
silently migrating prior runs.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from ..model_capabilities import (
    ExecutionMode,
    ObservedWireSupport,
    ResolvedModelCapabilities,
    RoleModelPermissions,
    TransportKind,
)
from ..model_catalog import (
    CatalogScope,
    FundingSource,
    ModelCatalogEntry,
    ModelCatalogError,
    ModelIdentity,
    ModelLifecycle,
    ModelSelectRequest,
    ModelSelectResponse,
    ReasoningEffort,
    RetirementMetadata,
    SelectionApplyTiming,
    ServiceTier,
    SupportState,
    authorize_and_select,
)
from ..model_runtime.reasoning_policy import (
    CompactionMode,
    CompactionOutcome,
    ConfigurationUpdateItem,
    EffortChangeDecision,
    EffortChangeDisposition,
    ReasoningBinding,
    ReasoningEffort as PolicyReasoningEffort,
    ReasoningEffortController,
    RouteReasoningCapabilities,
    UpdateSupport,
    format_effort_label,
)
from .adapters import ProviderDiscoveryAdapter, ProviderDiscoveryResult

__all__ = [
    "BUILTIN_ROLES",
    "HistoricalBindingRecord",
    "RetiredBindingView",
    "RoleBindingError",
    "RoleBindingErrorCode",
    "RoleBindingSnapshot",
    "RoleBindingStore",
    "RoleDescriptor",
    "RoleKind",
    "RoleModelBinding",
    "SelectionTransition",
    "default_builtin_role_descriptors",
]

BUILTIN_ROLES: tuple[str, ...] = ("core", "manager", "advisor", "visualizer")


class RoleKind(StrEnum):
    """Canonical role categories; user-defined roles and subagents are first-class."""

    CORE = "core"
    MANAGER = "manager"
    ADVISOR = "advisor"
    VISUALIZER = "visualizer"
    USER_ROLE = "user_role"
    SUBAGENT = "subagent"


class RoleBindingErrorCode(StrEnum):
    """Typed error codes for per-role selection and binding operations."""

    UNKNOWN_ROLE = "unknown_role"
    INVALID_BINDING = "invalid_binding"
    MODEL_NOT_AUTHORIZED = "model_not_authorized"
    UNSUPPORTED_EFFORT = "unsupported_effort"
    REJECTED_EFFORT = "rejected_effort"
    UNSUPPORTED_SERVICE_TIER = "unsupported_service_tier"
    REVISION_MISMATCH = "revision_mismatch"
    ROLE_PERMISSION_DENIED = "role_permission_denied"
    ACCOUNT_MISMATCH = "account_mismatch"
    EFFORT_CONTROLLER_ABSENT = "effort_controller_absent"


class RoleBindingError(ValueError):
    """Typed boundary error raised on invalid per-role model bindings."""

    def __init__(self, code: RoleBindingErrorCode, role: str, detail: str) -> None:
        super().__init__(f"{code} (role={role}): {detail}")
        self.code = code
        self.role = role
        self.detail = detail


@dataclass(frozen=True, slots=True)
class RoleDescriptor:
    """Registered role metadata and independent model permissions."""

    role: str
    kind: RoleKind
    display_name: str
    permissions: RoleModelPermissions
    parent_role: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.role, str) or not self.role.strip():
            raise RoleBindingError(RoleBindingErrorCode.INVALID_BINDING, "<empty>", "role must be non-empty")
        if not isinstance(self.display_name, str) or not self.display_name.strip():
            raise RoleBindingError(
                RoleBindingErrorCode.INVALID_BINDING, self.role, "display_name must be non-empty"
            )
        if self.permissions.role != self.role:
            raise RoleBindingError(
                RoleBindingErrorCode.INVALID_BINDING,
                self.role,
                f"permissions.role {self.permissions.role!r} != role {self.role!r}",
            )


def default_builtin_role_descriptors() -> tuple[RoleDescriptor, ...]:
    """Return independent default descriptors for Core, Manager, Advisor, and Visualizer."""
    return (
        RoleDescriptor(
            role="core",
            kind=RoleKind.CORE,
            display_name="Core",
            permissions=RoleModelPermissions(role="core", allow_tools=True, allow_code_mode=True),
        ),
        RoleDescriptor(
            role="manager",
            kind=RoleKind.MANAGER,
            display_name="Manager",
            permissions=RoleModelPermissions(role="manager", allow_tools=True, allow_code_mode=True),
        ),
        RoleDescriptor(
            role="advisor",
            kind=RoleKind.ADVISOR,
            display_name="Advisor",
            permissions=RoleModelPermissions(role="advisor", allow_tools=False, allow_code_mode=False),
        ),
        RoleDescriptor(
            role="visualizer",
            kind=RoleKind.VISUALIZER,
            display_name="Visualizer",
            permissions=RoleModelPermissions(role="visualizer", allow_tools=True, allow_code_mode=False),
        ),
    )


@dataclass(frozen=True, slots=True)
class RoleModelBinding:
    """Immutable 9-field role model binding with provenance."""

    provider_id: str
    account_id: str
    model_id: str
    effort: ReasoningEffort | None
    service_tier: ServiceTier | None
    execution_mode: ExecutionMode
    role: str
    session_id: str
    catalog_revision: str
    snapshot_id: str | None = None
    display_name: str | None = None
    funding_source: FundingSource = FundingSource.UNKNOWN
    bound_at: str | None = None

    def __post_init__(self) -> None:
        for field_name in ("provider_id", "account_id", "model_id", "role", "session_id", "catalog_revision"):
            val = getattr(self, field_name)
            if not isinstance(val, str) or not val.strip():
                raise RoleBindingError(
                    RoleBindingErrorCode.INVALID_BINDING,
                    str(getattr(self, "role", "<unknown>")),
                    f"{field_name} must be a non-empty string",
                )

    def binding_tuple(
        self,
    ) -> tuple[
        str,
        str,
        str,
        ReasoningEffort | None,
        ServiceTier | None,
        ExecutionMode,
        str,
        str,
        str,
    ]:
        """Return the exact 9-tuple required by SUB-614."""
        return (
            self.provider_id,
            self.account_id,
            self.model_id,
            self.effort,
            self.service_tier,
            self.execution_mode,
            self.role,
            self.session_id,
            self.catalog_revision,
        )

    def model_identity(self) -> ModelIdentity:
        return ModelIdentity(
            provider_id=self.provider_id,
            model_id=self.model_id,
            snapshot_id=self.snapshot_id,
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "account_id": self.account_id,
            "model_id": self.model_id,
            "effort": self.effort.value if self.effort is not None else None,
            "service_tier": self.service_tier.value if self.service_tier is not None else None,
            "execution_mode": self.execution_mode.value,
            "role": self.role,
            "session_id": self.session_id,
            "catalog_revision": self.catalog_revision,
            "snapshot_id": self.snapshot_id,
            "display_name": self.display_name,
            "funding_source": self.funding_source.value,
            "bound_at": self.bound_at,
        }

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> RoleModelBinding:
        return cls(
            provider_id=str(raw["provider_id"]),
            account_id=str(raw["account_id"]),
            model_id=str(raw["model_id"]),
            effort=ReasoningEffort(str(raw["effort"])) if raw.get("effort") is not None else None,
            service_tier=(
                ServiceTier(str(raw["service_tier"])) if raw.get("service_tier") is not None else None
            ),
            execution_mode=ExecutionMode(str(raw["execution_mode"])),
            role=str(raw["role"]),
            session_id=str(raw["session_id"]),
            catalog_revision=str(raw["catalog_revision"]),
            snapshot_id=None if raw.get("snapshot_id") is None else str(raw["snapshot_id"]),
            display_name=None if raw.get("display_name") is None else str(raw["display_name"]),
            funding_source=FundingSource(str(raw.get("funding_source", FundingSource.UNKNOWN.value))),
            bound_at=None if raw.get("bound_at") is None else str(raw["bound_at"]),
        )


@dataclass(frozen=True, slots=True)
class HistoricalBindingRecord:
    """Append-only record preserving prior selections even after retirement or hiding."""

    binding: RoleModelBinding
    recorded_at: str
    turn_id: str | None = None
    lifecycle_at_record: ModelLifecycle = ModelLifecycle.ACTIVE
    retired: bool = False
    hidden: bool = False
    retirement_metadata: RetirementMetadata | None = None
    superseded_by_revision: str | None = None
    migration_note: str | None = None


@dataclass(frozen=True, slots=True)
class RetiredBindingView:
    """Read-only projection showing a retired or hidden selection without migrating it."""

    binding: RoleModelBinding
    current_lifecycle: ModelLifecycle
    hidden: bool
    still_selectable: bool
    retirement_metadata: RetirementMetadata | None
    silently_migrated: bool = False


@dataclass(frozen=True, slots=True)
class SelectionTransition:
    """Typed outcome of binding or updating one role's model/effort/tier."""

    binding: RoleModelBinding
    previous_binding: RoleModelBinding | None
    apply_timing: SelectionApplyTiming
    effort_decision: EffortChangeDecision | None
    effort_display_state: str | None
    uses_configuration_update: bool
    staged_configuration_update: ConfigurationUpdateItem | None
    history_preserved: bool
    retired_previous_preserved: bool
    select_response: ModelSelectResponse


@dataclass(frozen=True, slots=True)
class RoleBindingSnapshot:
    """Point-in-time read view of a role's active binding, effort state, and preserved history."""

    role: str
    session_id: str
    active_binding: RoleModelBinding | None
    effective_effort: ReasoningEffort | None
    pending_effort: ReasoningEffort | None
    effort_display_state: str | None
    history: tuple[HistoricalBindingRecord, ...]


def _policy_transport(transport: TransportKind) -> str:
    if transport in (TransportKind.OPENAI_RESPONSES, TransportKind.CHATGPT_CODEX_RESPONSES):
        return "responses"
    return transport.value


def _build_route_reasoning_capabilities(
    resolved: ResolvedModelCapabilities,
    *,
    account_id: str,
    role: str,
    model_id: str,
    execution_mode: ExecutionMode,
    transport: TransportKind,
    single_agent_responses: bool,
) -> RouteReasoningCapabilities | None:
    if resolved.fixed_effort_omitted or not resolved.allowed_efforts:
        return None
    supported = frozenset(PolicyReasoningEffort(e.value) for e in resolved.allowed_efforts)
    default_eff = (
        PolicyReasoningEffort(resolved.default_effort.value)
        if resolved.default_effort is not None and resolved.default_effort in resolved.allowed_efforts
        else None
    )
    update_map = {
        SupportState.SUPPORTED: UpdateSupport.VERIFIED_CACHE_SAFE,
        SupportState.UNSUPPORTED: UpdateSupport.UNSUPPORTED,
        SupportState.UNKNOWN: UpdateSupport.UNKNOWN,
    }
    binding = ReasoningBinding(
        account_id=account_id,
        role=role,
        model_id=model_id,
        mode=execution_mode.value,
        transport=_policy_transport(transport),
    )
    return RouteReasoningCapabilities(
        binding=binding,
        supported_efforts=supported,
        default_effort=default_eff,
        update_support=update_map[resolved.affordances.cache_preserving_effort_change],
        single_agent_responses=single_agent_responses,
    )


class RoleBindingStore:
    """Manages independent per-role bindings, effort controllers, and immutable history."""

    def __init__(self, *, register_builtins: bool = True) -> None:
        self._roles: dict[str, RoleDescriptor] = {}
        self._active: dict[tuple[str, str], RoleModelBinding] = {}
        self._controllers: dict[tuple[str, str], ReasoningEffortController | None] = {}
        self._history: dict[tuple[str, str], list[HistoricalBindingRecord]] = {}
        if register_builtins:
            for descriptor in default_builtin_role_descriptors():
                self._roles[descriptor.role] = descriptor

    def register_role(self, descriptor: RoleDescriptor) -> None:
        """Register a built-in, user-defined (e.g. Statistician), or subagent role."""
        self._roles[descriptor.role] = descriptor

    def register_subagent(
        self,
        subagent_id: str,
        *,
        display_name: str | None = None,
        parent_role: str = "core",
        permissions: RoleModelPermissions | None = None,
    ) -> RoleDescriptor:
        """Register an independent subagent role with its own permissions and model binding."""
        role_id = subagent_id if subagent_id.startswith("subagent:") else f"subagent:{subagent_id}"
        perms = permissions or RoleModelPermissions(role=role_id, allow_tools=True, allow_code_mode=True)
        descriptor = RoleDescriptor(
            role=role_id,
            kind=RoleKind.SUBAGENT,
            display_name=display_name or role_id,
            permissions=perms,
            parent_role=parent_role,
        )
        self.register_role(descriptor)
        return descriptor

    def role_descriptor(self, role: str) -> RoleDescriptor:
        descriptor = self._roles.get(role)
        if descriptor is None:
            raise RoleBindingError(
                RoleBindingErrorCode.UNKNOWN_ROLE,
                role,
                f"role {role!r} is not registered in RoleBindingStore",
            )
        return descriptor

    def registered_roles(self) -> tuple[RoleDescriptor, ...]:
        return tuple(self._roles[k] for k in sorted(self._roles))

    def active_binding(self, session_id: str, role: str) -> RoleModelBinding | None:
        return self._active.get((session_id, role))

    def controller_for(self, session_id: str, role: str) -> ReasoningEffortController | None:
        return self._controllers.get((session_id, role))

    def history_for(self, session_id: str, role: str) -> tuple[HistoricalBindingRecord, ...]:
        return tuple(self._history.get((session_id, role), ()))

    def bind_role(
        self,
        *,
        session_id: str,
        role: str,
        adapter: ProviderDiscoveryAdapter,
        discovery: ProviderDiscoveryResult,
        account_id: str,
        model_id: str,
        effort: ReasoningEffort | None = None,
        service_tier: ServiceTier | None = None,
        execution_mode: ExecutionMode = ExecutionMode.STANDARD,
        expected_revision: str | None = None,
        has_history: bool = False,
        observed_wire_support: ObservedWireSupport | None = None,
        single_agent_responses: bool = True,
        now_iso: str | None = None,
    ) -> SelectionTransition:
        """Bind or update a single role independently without affecting any other role."""
        descriptor = self.role_descriptor(role)
        if discovery.partition.account_id != account_id:
            raise RoleBindingError(
                RoleBindingErrorCode.ACCOUNT_MISMATCH,
                role,
                f"discovery account {discovery.partition.account_id!r} != requested account {account_id!r}",
            )
        if expected_revision is not None and expected_revision != discovery.revision:
            raise RoleBindingError(
                RoleBindingErrorCode.REVISION_MISMATCH,
                role,
                f"expected catalog revision {expected_revision!r}, current is {discovery.revision!r}",
            )

        resolved = adapter.resolve_model(
            discovery,
            account_id=account_id,
            role=role,
            model_id=model_id,
            mode=execution_mode,
            role_permissions=descriptor.permissions,
            observed_wire_support=observed_wire_support,
        )
        if not resolved.dispatch_authorized:
            reason = resolved.exclusion_reason.value if resolved.exclusion_reason else "unauthorized"
            code = (
                RoleBindingErrorCode.ROLE_PERMISSION_DENIED
                if reason in ("role_excluded", "code_mode_role_denied")
                else RoleBindingErrorCode.MODEL_NOT_AUTHORIZED
            )
            raise RoleBindingError(
                code,
                role,
                f"model {(adapter.provider_id, model_id)!r} cannot be bound ({reason})",
            )

        effective_effort = effort if effort is not None else resolved.default_effort
        if effective_effort is not None:
            if effective_effort in resolved.rejected_efforts:
                raise RoleBindingError(
                    RoleBindingErrorCode.REJECTED_EFFORT,
                    role,
                    f"model {model_id!r} explicitly rejects effort {effective_effort.value!r}",
                )
            if resolved.allowed_efforts is None or effective_effort not in resolved.allowed_efforts:
                raise RoleBindingError(
                    RoleBindingErrorCode.UNSUPPORTED_EFFORT,
                    role,
                    f"effort {effective_effort.value!r} is not supported for {model_id!r}",
                )

        effective_tier = service_tier if service_tier is not None else resolved.default_tier
        if effective_tier is not None and (
            resolved.allowed_tiers is None or effective_tier not in resolved.allowed_tiers
        ):
            raise RoleBindingError(
                RoleBindingErrorCode.UNSUPPORTED_SERVICE_TIER,
                role,
                f"service_tier {effective_tier.value!r} is not supported for {model_id!r}",
            )

        key = (session_id, role)
        previous = self._active.get(key)
        existing_controller = self._controllers.get(key)
        timestamp = now_iso or datetime.now(UTC).isoformat()

        entry = discovery.entry_for(model_id)
        funding = entry.commercial.funding_source if entry is not None else FundingSource.UNKNOWN
        same_route_effort_only = (
            previous is not None
            and previous.provider_id == adapter.provider_id
            and previous.account_id == account_id
            and previous.model_id == model_id
            and previous.execution_mode is execution_mode
            and previous.service_tier is effective_tier
            and existing_controller is not None
            and effective_effort is not None
        )

        effort_decision: EffortChangeDecision | None = None
        effort_display: str | None = None
        uses_config_update = False
        staged_update: ConfigurationUpdateItem | None = None
        bound_effort = effective_effort

        route_caps = _build_route_reasoning_capabilities(
            resolved,
            account_id=account_id,
            role=role,
            model_id=model_id,
            execution_mode=execution_mode,
            transport=adapter.transport,
            single_agent_responses=single_agent_responses,
        )

        if same_route_effort_only and existing_controller is not None and effective_effort is not None:
            if route_caps is not None:
                existing_controller.rebind(route_caps)
            effort_decision = existing_controller.request_effort_change(
                PolicyReasoningEffort(effective_effort.value)
            )
            effort_display = effort_decision.display_state
            bound_effort = ReasoningEffort(effort_decision.effective_effort.value)
            if effort_decision.disposition is EffortChangeDisposition.STAGED_CONFIGURATION_UPDATE:
                apply_timing = SelectionApplyTiming.IMMEDIATE
                uses_config_update = True
                staged_update = effort_decision.staged_update
            elif effort_decision.disposition is EffortChangeDisposition.DEFERRED_UNTIL_COMPACTION:
                apply_timing = SelectionApplyTiming.AFTER_COMPACTION
            else:
                apply_timing = SelectionApplyTiming.IMMEDIATE
        else:
            if route_caps is not None and effective_effort is not None:
                if existing_controller is not None:
                    # Explicit rebind drops any pending effort intent; never transfers across bindings.
                    existing_controller.rebind(route_caps)
                controller = ReasoningEffortController(
                    route_caps,
                    initial_effort=PolicyReasoningEffort(effective_effort.value),
                    has_history=has_history,
                )
                self._controllers[key] = controller
                effort_display = controller.display_state()
            else:
                self._controllers[key] = None
                effort_display = (
                    format_effort_label(PolicyReasoningEffort(effective_effort.value))
                    if effective_effort is not None
                    else None
                )
            apply_timing = SelectionApplyTiming.NEXT_TURN if has_history else SelectionApplyTiming.IMMEDIATE

        scope = CatalogScope(
            provider=adapter.provider_id,
            account=account_id,
            workspace=discovery.partition.workspace_id,
            session=session_id,
            role=role,
        )
        select_req = ModelSelectRequest(
            scope=scope,
            provider_id=adapter.provider_id,
            model_id=model_id,
            effort=effective_effort,
            service_tier=effective_tier,
            expected_revision=expected_revision,
            preserve_history_identity=True,
        )
        try:
            select_resp = authorize_and_select(
                discovery.entries,
                select_req,
                revision=discovery.revision,
                origin=discovery.origin,
                current_selection=previous.model_identity() if previous is not None else None,
                apply_timing=apply_timing,
            )
        except ModelCatalogError as exc:
            raise RoleBindingError(RoleBindingErrorCode.MODEL_NOT_AUTHORIZED, role, str(exc)) from exc

        new_binding = RoleModelBinding(
            provider_id=adapter.provider_id,
            account_id=account_id,
            model_id=model_id,
            effort=bound_effort,
            service_tier=effective_tier,
            execution_mode=execution_mode,
            role=role,
            session_id=session_id,
            catalog_revision=discovery.revision,
            snapshot_id=resolved.identity.snapshot_id if resolved.identity else None,
            display_name=resolved.display_name,
            funding_source=funding,
            bound_at=timestamp,
        )

        retired_preserved = False
        if previous is not None and (
            previous.provider_id != new_binding.provider_id
            or previous.model_id != new_binding.model_id
            or previous.account_id != new_binding.account_id
            or previous.catalog_revision != new_binding.catalog_revision
        ):
            prev_entry = discovery.entry_for(previous.model_id) if previous.provider_id == discovery.provider_id else None
            prev_lifecycle = prev_entry.visibility.lifecycle if prev_entry is not None else ModelLifecycle.ACTIVE
            prev_hidden = prev_entry.visibility.hidden if prev_entry is not None else False
            prev_retired = prev_lifecycle in (ModelLifecycle.DEPRECATED, ModelLifecycle.SHUT_DOWN)
            retired_preserved = prev_retired or prev_hidden
            self._append_history(
                key,
                HistoricalBindingRecord(
                    binding=previous,
                    recorded_at=timestamp,
                    lifecycle_at_record=prev_lifecycle,
                    retired=prev_retired,
                    hidden=prev_hidden,
                    retirement_metadata=prev_entry.visibility.retirement if prev_entry else None,
                    superseded_by_revision=discovery.revision,
                ),
            )

        self._active[key] = new_binding
        return SelectionTransition(
            binding=new_binding,
            previous_binding=previous,
            apply_timing=apply_timing,
            effort_decision=effort_decision,
            effort_display_state=effort_display,
            uses_configuration_update=uses_config_update,
            staged_configuration_update=staged_update,
            history_preserved=True,
            retired_previous_preserved=retired_preserved,
            select_response=select_resp,
        )

    def record_turn_history(
        self,
        binding: RoleModelBinding,
        *,
        turn_id: str,
        lifecycle: ModelLifecycle = ModelLifecycle.ACTIVE,
        recorded_at: str | None = None,
    ) -> HistoricalBindingRecord:
        """Append an immutable historical record for a dispatched turn."""
        key = (binding.session_id, binding.role)
        record = HistoricalBindingRecord(
            binding=binding,
            recorded_at=recorded_at or datetime.now(UTC).isoformat(),
            turn_id=turn_id,
            lifecycle_at_record=lifecycle,
            retired=lifecycle in (ModelLifecycle.DEPRECATED, ModelLifecycle.SHUT_DOWN),
            hidden=lifecycle is ModelLifecycle.SHUT_DOWN,
        )
        self._append_history(key, record)
        return record

    def on_compaction_result(
        self,
        session_id: str,
        role: str,
        *,
        succeeded: bool,
        mode: CompactionMode,
        replacement_history: Sequence[Mapping[str, Any]] = (),
        failure_reason: str | None = None,
    ) -> CompactionOutcome:
        """Apply compaction result to the role's effort controller and commit pending effort once."""
        key = (session_id, role)
        controller = self._controllers.get(key)
        if controller is None:
            raise RoleBindingError(
                RoleBindingErrorCode.EFFORT_CONTROLLER_ABSENT,
                role,
                f"no ReasoningEffortController active for session={session_id!r}, role={role!r}",
            )
        outcome = controller.on_compaction_result(
            succeeded=succeeded,
            mode=mode,
            replacement_history=replacement_history,
            failure_reason=failure_reason,
        )
        active = self._active.get(key)
        if succeeded and active is not None and outcome.committed_effort is not None:
            self._active[key] = replace(
                active,
                effort=ReasoningEffort(outcome.effective_effort.value),
            )
        return outcome

    def reconcile_retired_or_hidden(
        self,
        session_id: str,
        role: str,
        discovery: ProviderDiscoveryResult,
    ) -> RetiredBindingView | None:
        """Inspect active/historical binding against a newer catalog without silently migrating it."""
        key = (session_id, role)
        active = self._active.get(key)
        if active is None or active.provider_id != discovery.provider_id:
            return None
        entry: ModelCatalogEntry | None = discovery.entry_for(active.model_id)
        if entry is None:
            return RetiredBindingView(
                binding=active,
                current_lifecycle=ModelLifecycle.SHUT_DOWN,
                hidden=True,
                still_selectable=False,
                retirement_metadata=RetirementMetadata(
                    migration_note="Model removed from catalog; explicit user selection required",
                    requires_explicit_migration=True,
                ),
                silently_migrated=False,
            )
        lifecycle = entry.visibility.lifecycle
        hidden = entry.visibility.hidden
        if lifecycle in (ModelLifecycle.DEPRECATED, ModelLifecycle.SHUT_DOWN) or hidden:
            return RetiredBindingView(
                binding=active,
                current_lifecycle=lifecycle,
                hidden=hidden,
                still_selectable=entry.authorization.authorized and not hidden,
                retirement_metadata=entry.visibility.retirement,
                silently_migrated=False,
            )
        return None

    def inspect_role_binding(self, session_id: str, role: str) -> RoleBindingSnapshot:
        """Return active binding, effort display state, and preserved history for one role."""
        key = (session_id, role)
        active = self._active.get(key)
        controller = self._controllers.get(key)
        effective_eff = (
            ReasoningEffort(controller.effective_effort.value)
            if controller is not None
            else (active.effort if active is not None else None)
        )
        pending_eff = (
            ReasoningEffort(controller.pending_intent.target_effort.value)
            if controller is not None and controller.pending_intent is not None
            else None
        )
        display_state = (
            controller.display_state()
            if controller is not None
            else (
                format_effort_label(PolicyReasoningEffort(effective_eff.value))
                if effective_eff is not None
                else None
            )
        )
        return RoleBindingSnapshot(
            role=role,
            session_id=session_id,
            active_binding=active,
            effective_effort=effective_eff,
            pending_effort=pending_eff,
            effort_display_state=display_state,
            history=self.history_for(session_id, role),
        )

    def _append_history(self, key: tuple[str, str], record: HistoricalBindingRecord) -> None:
        self._history.setdefault(key, []).append(record)
