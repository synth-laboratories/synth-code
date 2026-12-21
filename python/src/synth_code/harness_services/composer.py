"""Registry-backed harness composer supporting hot profile swaps without runtime rebuild (SUB-593).

Composes all six shipped harness services through `ServiceRegistry` (SUB-590),
keeps trusted runtime enforcement (`PermissionEnforcer`, journal, budget, sessions)
strictly inside `TrustedRuntimeBoundary`, records explicit `ServiceProvenance` on
every receipt, and supports replacing individual services or tools in test profiles
and restoring defaults while preserving active sessions.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any

from synth_code.plugin_runtime.services import (
    ResolutionPlan,
    ServiceActivationContext,
    ServiceHooks,
    ServiceLifecycleState,
    ServicePluginSpec,
    ServiceProvision,
    ServiceRegistry,
    ServiceRequirement,
    ServiceResolutionError,
    ServiceScope,
)

from .contracts import (
    ALL_HARNESS_INTERFACES,
    HARNESS_SERVICE_VERSION,
    INTERFACE_AGENT_TURN_EXECUTOR,
    INTERFACE_CONTEXT_SELECTOR,
    INTERFACE_DERIVED_SESSION_STATE,
    INTERFACE_MODEL_PROVIDER,
    INTERFACE_PROMPT_BUILDER,
    INTERFACE_TOOL_REGISTRY,
    AgentTurnExecutorService,
    DerivedSessionSnapshot,
    DerivedSessionStateService,
    HarnessProfileError,
    ModelProviderService,
    ServiceProvenance,
    SessionEventKind,
    ToolDefinition,
    TurnReceipt,
    TurnRequest,
    compute_provenance_digest,
    require_non_empty,
)
from .defaults import (
    DefaultAgentTurnExecutorService,
    DefaultContextSelectorService,
    DefaultDerivedSessionStateService,
    DefaultPromptBuilderService,
    DefaultToolRegistryService,
    TrustedRuntimeBoundary,
    default_shipped_tools,
)
from .providers import MultiProviderModelService, default_multi_provider_service

__all__ = (
    "DEFAULT_PROFILE_NAME",
    "DEFAULT_SERVICE_IDS",
    "HARNESS_ROOT_PLUGIN_ID",
    "HarnessProfile",
    "HarnessRuntime",
    "ProfileSwapReceipt",
    "ServiceOverride",
)

DEFAULT_PROFILE_NAME = "default"
HARNESS_ROOT_PLUGIN_ID = "synth.harness.root"

DEFAULT_SERVICE_IDS: Mapping[str, str] = MappingProxyType(
    {
        INTERFACE_PROMPT_BUILDER: "synth.harness.prompt_builder",
        INTERFACE_CONTEXT_SELECTOR: "synth.harness.context_selector",
        INTERFACE_TOOL_REGISTRY: "synth.harness.tool_registry",
        INTERFACE_MODEL_PROVIDER: "synth.harness.model_provider",
        INTERFACE_DERIVED_SESSION_STATE: "synth.harness.derived_session_state",
        INTERFACE_AGENT_TURN_EXECUTOR: "synth.harness.agent_turn_executor",
    }
)

_LEAF_INTERFACES: tuple[str, ...] = (
    INTERFACE_PROMPT_BUILDER,
    INTERFACE_CONTEXT_SELECTOR,
    INTERFACE_TOOL_REGISTRY,
    INTERFACE_MODEL_PROVIDER,
    INTERFACE_DERIVED_SESSION_STATE,
)


@dataclass(frozen=True, slots=True)
class ServiceOverride:
    """Declarative replacement for one harness service slot inside a test profile."""

    interface_name: str
    service_id: str
    package_id: str
    version: str
    factory: Callable[[ServiceActivationContext], Any]
    digest: str | None = None
    scope: ServiceScope = ServiceScope.SESSION

    def __post_init__(self) -> None:
        if self.interface_name not in ALL_HARNESS_INTERFACES:
            raise HarnessProfileError(
                "unknown_harness_interface",
                f"unknown harness interface {self.interface_name!r}",
            )
        object.__setattr__(self, "service_id", require_non_empty(self.service_id, "service_id"))
        object.__setattr__(self, "package_id", require_non_empty(self.package_id, "package_id"))
        object.__setattr__(self, "version", require_non_empty(self.version, "version"))

    def provenance_for(self, profile_name: str) -> ServiceProvenance:
        digest = self.digest or compute_provenance_digest(
            service_id=self.service_id,
            interface_name=self.interface_name,
            package_id=self.package_id,
            version=self.version,
            contract_metadata={"profile_name": profile_name},
        )
        return ServiceProvenance(
            service_id=self.service_id,
            interface_name=self.interface_name,
            package_id=self.package_id,
            version=self.version,
            digest=digest,
            profile_name=profile_name,
        )


@dataclass(frozen=True, slots=True)
class HarnessProfile:
    """Named profile selecting replacement services or tools without runtime rebuild."""

    name: str
    overrides: tuple[ServiceOverride, ...] = ()
    tool_overrides: tuple[ToolDefinition, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", require_non_empty(self.name, "name"))
        seen: set[str] = set()
        for override in self.overrides:
            if override.interface_name in seen:
                raise HarnessProfileError(
                    "duplicate_interface_override",
                    f"profile {self.name!r} overrides {override.interface_name!r} multiple times",
                )
            seen.add(override.interface_name)
        if self.tool_overrides and INTERFACE_TOOL_REGISTRY in seen:
            raise HarnessProfileError(
                "conflicting_tool_override",
                f"profile {self.name!r} cannot specify both tool_overrides and a {INTERFACE_TOOL_REGISTRY!r} override",
            )


@dataclass(frozen=True, slots=True)
class ProfileSwapReceipt:
    """Auditable receipt emitted whenever a harness profile is applied or restored."""

    profile_name: str
    previous_profile_name: str
    activation_order: tuple[str, ...]
    active_provenance: Mapping[str, ServiceProvenance]
    preserved_session_ids: tuple[str, ...]


class HarnessRuntime:
    """Composed harness runtime backed by ServiceRegistry and TrustedRuntimeBoundary."""

    def __init__(
        self,
        *,
        boundary: TrustedRuntimeBoundary | None = None,
        model_provider: MultiProviderModelService | None = None,
        tools: Sequence[ToolDefinition] | None = None,
        registry: ServiceRegistry | None = None,
    ) -> None:
        self._boundary = boundary or TrustedRuntimeBoundary()
        self._registry = registry or ServiceRegistry()
        self._profile_name: str = DEFAULT_PROFILE_NAME
        self._revision_counter: int = 1
        self._registered_plugin_ids: set[str] = set()

        self._default_tools = default_shipped_tools() if tools is None else tuple(tools)
        self._default_prompt_builder = DefaultPromptBuilderService(profile_name=DEFAULT_PROFILE_NAME)
        self._default_context_selector = DefaultContextSelectorService(profile_name=DEFAULT_PROFILE_NAME)
        self._default_tool_registry = DefaultToolRegistryService(
            tools=self._default_tools, profile_name=DEFAULT_PROFILE_NAME
        )
        self._default_model_provider: ModelProviderService = (
            model_provider or default_multi_provider_service(profile_name=DEFAULT_PROFILE_NAME)
        )
        self._default_derived_state = DefaultDerivedSessionStateService(profile_name=DEFAULT_PROFILE_NAME)

        self._active_service_ids: dict[str, str] = dict(DEFAULT_SERVICE_IDS)
        self._provenance_by_plugin: dict[str, ServiceProvenance] = {
            DEFAULT_SERVICE_IDS[INTERFACE_PROMPT_BUILDER]: self._default_prompt_builder.provenance,
            DEFAULT_SERVICE_IDS[INTERFACE_CONTEXT_SELECTOR]: self._default_context_selector.provenance,
            DEFAULT_SERVICE_IDS[INTERFACE_TOOL_REGISTRY]: self._default_tool_registry.provenance,
            DEFAULT_SERVICE_IDS[INTERFACE_MODEL_PROVIDER]: self._default_model_provider.provenance,
            DEFAULT_SERVICE_IDS[INTERFACE_DERIVED_SESSION_STATE]: self._default_derived_state.provenance,
        }

        self._initial_plan = self._bootstrap_default_services()

    @property
    def registry(self) -> ServiceRegistry:
        return self._registry

    @property
    def boundary(self) -> TrustedRuntimeBoundary:
        return self._boundary

    @property
    def profile_name(self) -> str:
        return self._profile_name

    @property
    def initial_plan(self) -> ResolutionPlan:
        return self._initial_plan

    def close(self) -> None:
        self._registry.close()

    def active_service_id(self, interface_name: str) -> str:
        if interface_name not in self._active_service_ids:
            raise HarnessProfileError("unknown_harness_interface", f"unknown interface {interface_name!r}")
        return self._active_service_ids[interface_name]

    def active_service(self, interface_name: str) -> Any:
        return self._registry.instance(self.active_service_id(interface_name))

    def active_provenance(self) -> Mapping[str, ServiceProvenance]:
        result: dict[str, ServiceProvenance] = {}
        for interface_name in ALL_HARNESS_INTERFACES:
            plugin_id = self._active_service_ids[interface_name]
            base_prov = self._provenance_by_plugin[plugin_id]
            result[interface_name] = replace(
                base_prov,
                interface_name=interface_name,
                profile_name=self._profile_name,
            )
        return MappingProxyType(result)

    def apply_profile(self, profile: HarnessProfile) -> ProfileSwapReceipt:
        """Replace one or more services via ServiceRegistry without rebuilding runtime or sessions."""
        overrides_by_iface = {ov.interface_name: ov for ov in profile.overrides}
        if profile.tool_overrides:
            synthesized = self._build_tool_override(profile.name, profile.tool_overrides)
            overrides_by_iface[INTERFACE_TOOL_REGISTRY] = synthesized

        target_ids = dict(DEFAULT_SERVICE_IDS)
        for iface, ov in overrides_by_iface.items():
            target_ids[iface] = ov.service_id

        self._revision_counter += 1
        next_rev = f"r{self._revision_counter}"

        # Build candidate specs and validate entire graph BEFORE mutating registry state.
        candidate_specs: dict[str, ServicePluginSpec] = {
            pid: self._registry.spec(pid) for pid in self._registered_plugin_ids
        }
        override_specs: dict[str, tuple[ServicePluginSpec, ServiceHooks, ServiceProvenance]] = {}

        for iface, ov in overrides_by_iface.items():
            reqs = self._executor_requirements(target_ids) if iface == INTERFACE_AGENT_TURN_EXECUTOR else ()
            spec = ServicePluginSpec(
                plugin_id=ov.service_id,
                revision=f"{ov.version}-{next_rev}",
                provides=(ServiceProvision.create(iface, ov.version, ov.scope),),
                requires=reqs,
            )
            hooks = ServiceHooks(on_start=ov.factory)
            candidate_specs[ov.service_id] = spec
            override_specs[ov.service_id] = (spec, hooks, ov.provenance_for(profile.name))

        default_exec_id = DEFAULT_SERVICE_IDS[INTERFACE_AGENT_TURN_EXECUTOR]
        if target_ids[INTERFACE_AGENT_TURN_EXECUTOR] == default_exec_id:
            exec_spec = self._make_default_executor_spec(target_ids, revision=next_rev)
            candidate_specs[default_exec_id] = exec_spec
        else:
            exec_spec = None

        root_spec = self._make_root_spec(target_ids[INTERFACE_AGENT_TURN_EXECUTOR], revision=next_rev)
        candidate_specs[HARNESS_ROOT_PLUGIN_ID] = root_spec

        plan = self._registry.resolve(candidate_specs=candidate_specs)
        if not plan.ok:
            raise ServiceResolutionError(plan.issues)

        # Register or upgrade leaf overrides first so they are ACTIVE before executor cutover.
        for iface in _LEAF_INTERFACES:
            if iface not in overrides_by_iface:
                continue
            ov = overrides_by_iface[iface]
            spec, hooks, prov = override_specs[ov.service_id]
            self._register_or_upgrade_plugin(spec, hooks, prov)

        # Activate any newly registered leaf plugins and sync instance provenance if provided.
        self._registry.activate_all()
        for iface in _LEAF_INTERFACES:
            if iface not in overrides_by_iface:
                continue
            ov = overrides_by_iface[iface]
            live = self._registry.instance(ov.service_id)
            live_prov = getattr(live, "provenance", None)
            if ov.digest is None and isinstance(live_prov, ServiceProvenance):
                self._provenance_by_plugin[ov.service_id] = replace(
                    live_prov,
                    service_id=ov.service_id,
                    interface_name=iface,
                    package_id=ov.package_id,
                    version=ov.version,
                    profile_name=profile.name,
                )

        # Cutover executor (either upgrading default executor with new preferred_providers or activating custom executor).
        if exec_spec is not None:
            exec_hooks = ServiceHooks(
                on_start=lambda ctx, pname=profile.name: self._start_default_executor(ctx, pname)
            )
            self._registry.upgrade_plugin(exec_spec, exec_hooks)
        else:
            exec_ov = overrides_by_iface[INTERFACE_AGENT_TURN_EXECUTOR]
            spec, hooks, prov = override_specs[exec_ov.service_id]
            self._register_or_upgrade_plugin(spec, hooks, prov)
            self._registry.activate_all()
            live = self._registry.instance(exec_ov.service_id)
            live_prov = getattr(live, "provenance", None)
            if exec_ov.digest is None and isinstance(live_prov, ServiceProvenance):
                self._provenance_by_plugin[exec_ov.service_id] = replace(
                    live_prov,
                    service_id=exec_ov.service_id,
                    interface_name=INTERFACE_AGENT_TURN_EXECUTOR,
                    package_id=exec_ov.package_id,
                    version=exec_ov.version,
                    profile_name=profile.name,
                )

        # Cutover harness root to point at target executor.
        root_plan = self._registry.upgrade_plugin(root_spec, ServiceHooks(on_start=self._start_root))

        previous_profile = self._profile_name
        self._active_service_ids = target_ids
        self._profile_name = profile.name
        active_prov = self.active_provenance()

        preserved_sessions = self._boundary.session_ids()
        for session_id in preserved_sessions:
            self._boundary.append_journal(
                session_id=session_id,
                turn_id=None,
                kind=SessionEventKind.PROFILE_APPLIED,
                profile_name=profile.name,
                payload={
                    "previous_profile": previous_profile,
                    "new_profile": profile.name,
                    "service_ids": dict(target_ids),
                },
                service_provenance=tuple(active_prov.values()),
            )

        return ProfileSwapReceipt(
            profile_name=profile.name,
            previous_profile_name=previous_profile,
            activation_order=root_plan.activation_order,
            active_provenance=active_prov,
            preserved_session_ids=preserved_sessions,
        )

    def restore_defaults(self) -> ProfileSwapReceipt:
        """Restore the shipped default profile while preserving all active sessions and journals."""
        for plugin_id in DEFAULT_SERVICE_IDS.values():
            if self._registry.state(plugin_id) is not ServiceLifecycleState.ACTIVE:
                self._registry.restore_provider(plugin_id)
        return self.apply_profile(HarnessProfile(name=DEFAULT_PROFILE_NAME))

    def derive_session_state(self, session_id: str) -> DerivedSessionSnapshot:
        service: DerivedSessionStateService = self.active_service(INTERFACE_DERIVED_SESSION_STATE)
        return service.derive(
            session_id=session_id,
            journal_entries=self._boundary.journal_entries(session_id=session_id),
            history=self._boundary.session_history(session_id),
        )

    def run_turn(self, request: TurnRequest) -> TurnReceipt:
        executor: AgentTurnExecutorService = self.active_service(INTERFACE_AGENT_TURN_EXECUTOR)
        return executor.execute_turn(
            request,
            boundary=self._boundary,
            profile_name=self._profile_name,
            active_provenance=self.active_provenance(),
        )

    def _bootstrap_default_services(self) -> ResolutionPlan:
        leaf_instances: dict[str, Any] = {
            INTERFACE_PROMPT_BUILDER: self._default_prompt_builder,
            INTERFACE_CONTEXT_SELECTOR: self._default_context_selector,
            INTERFACE_TOOL_REGISTRY: self._default_tool_registry,
            INTERFACE_MODEL_PROVIDER: self._default_model_provider,
            INTERFACE_DERIVED_SESSION_STATE: self._default_derived_state,
        }
        for iface in _LEAF_INTERFACES:
            plugin_id = DEFAULT_SERVICE_IDS[iface]
            instance = leaf_instances[iface]
            spec = ServicePluginSpec(
                plugin_id=plugin_id,
                revision=f"{HARNESS_SERVICE_VERSION}-r1",
                provides=(ServiceProvision.create(iface, HARNESS_SERVICE_VERSION, ServiceScope.SESSION),),
            )
            self._registry.register(spec, ServiceHooks(on_start=lambda _ctx, obj=instance: obj))
            self._registered_plugin_ids.add(plugin_id)

        exec_id = DEFAULT_SERVICE_IDS[INTERFACE_AGENT_TURN_EXECUTOR]
        exec_spec = self._make_default_executor_spec(DEFAULT_SERVICE_IDS, revision="r1")
        self._registry.register(
            exec_spec,
            ServiceHooks(on_start=lambda ctx: self._start_default_executor(ctx, DEFAULT_PROFILE_NAME)),
        )
        self._registered_plugin_ids.add(exec_id)

        root_spec = self._make_root_spec(exec_id, revision="r1")
        self._registry.register(root_spec, ServiceHooks(on_start=self._start_root))
        self._registered_plugin_ids.add(HARNESS_ROOT_PLUGIN_ID)

        return self._registry.activate_all()

    def _register_or_upgrade_plugin(
        self,
        spec: ServicePluginSpec,
        hooks: ServiceHooks,
        provenance: ServiceProvenance,
    ) -> None:
        if spec.plugin_id in self._registered_plugin_ids:
            self._registry.upgrade_plugin(spec, hooks)
        else:
            self._registry.register(spec, hooks)
            self._registered_plugin_ids.add(spec.plugin_id)
        # Update stored provenance from live instance if available after start, or spec provenance.
        self._provenance_by_plugin[spec.plugin_id] = provenance

    def _executor_requirements(
        self, target_ids: Mapping[str, str]
    ) -> tuple[ServiceRequirement, ...]:
        return tuple(
            ServiceRequirement.create(
                iface,
                "^1.0.0",
                ServiceScope.SESSION,
                required=True,
                preferred_provider=target_ids[iface],
                allow_broader_scope=True,
            )
            for iface in _LEAF_INTERFACES
        )

    def _make_default_executor_spec(
        self, target_ids: Mapping[str, str], *, revision: str
    ) -> ServicePluginSpec:
        return ServicePluginSpec(
            plugin_id=DEFAULT_SERVICE_IDS[INTERFACE_AGENT_TURN_EXECUTOR],
            revision=f"{HARNESS_SERVICE_VERSION}-{revision}",
            provides=(
                ServiceProvision.create(
                    INTERFACE_AGENT_TURN_EXECUTOR, HARNESS_SERVICE_VERSION, ServiceScope.SESSION
                ),
            ),
            requires=self._executor_requirements(target_ids),
        )

    def _make_root_spec(self, executor_plugin_id: str, *, revision: str) -> ServicePluginSpec:
        return ServicePluginSpec(
            plugin_id=HARNESS_ROOT_PLUGIN_ID,
            revision=f"{HARNESS_SERVICE_VERSION}-{revision}",
            requires=(
                ServiceRequirement.create(
                    INTERFACE_AGENT_TURN_EXECUTOR,
                    "^1.0.0",
                    ServiceScope.SESSION,
                    required=True,
                    preferred_provider=executor_plugin_id,
                    allow_broader_scope=True,
                ),
            ),
        )

    def _start_default_executor(
        self, ctx: ServiceActivationContext, profile_name: str
    ) -> DefaultAgentTurnExecutorService:
        executor = DefaultAgentTurnExecutorService(
            prompt_builder=ctx.resolved_services[INTERFACE_PROMPT_BUILDER],  # type: ignore[arg-type]
            context_selector=ctx.resolved_services[INTERFACE_CONTEXT_SELECTOR],  # type: ignore[arg-type]
            tool_registry=ctx.resolved_services[INTERFACE_TOOL_REGISTRY],  # type: ignore[arg-type]
            model_provider=ctx.resolved_services[INTERFACE_MODEL_PROVIDER],  # type: ignore[arg-type]
            derived_session_state=ctx.resolved_services[INTERFACE_DERIVED_SESSION_STATE],  # type: ignore[arg-type]
            profile_name=profile_name,
        )
        self._provenance_by_plugin[DEFAULT_SERVICE_IDS[INTERFACE_AGENT_TURN_EXECUTOR]] = (
            executor.provenance
        )
        return executor

    def _start_root(self, ctx: ServiceActivationContext) -> Any:
        return ctx.resolved_services[INTERFACE_AGENT_TURN_EXECUTOR]

    def _build_tool_override(
        self, profile_name: str, tool_overrides: Sequence[ToolDefinition]
    ) -> ServiceOverride:
        slug = "".join(
            ch if ch.isalnum() or ch in "._-" else "-" for ch in profile_name.lower()
        ).strip("-") or "custom"
        service_id = f"profile.{slug}.tool_registry"
        package_id = tool_overrides[0].package_id
        version = tool_overrides[0].version
        registry_service = self._default_tool_registry
        for tool in tool_overrides:
            registry_service = registry_service.with_replaced_tool(
                tool,
                service_id=service_id,
                package_id=package_id,
                version=version,
                profile_name=profile_name,
            )
        return ServiceOverride(
            interface_name=INTERFACE_TOOL_REGISTRY,
            service_id=service_id,
            package_id=package_id,
            version=version,
            factory=lambda _ctx, svc=registry_service: svc,
            digest=registry_service.provenance.digest,
        )
