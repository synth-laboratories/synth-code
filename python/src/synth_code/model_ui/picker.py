"""Shared live model, effort, persistent mode, and speed picker controller (SUB-615).

Populates Desktop controls, Pill target picker, Agent panel, and TUI ``/model``
from the exact same ``model_catalog`` + ``model_capabilities`` +
``ReasoningEffortController`` pipeline without hardcoded allowlists.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from ..model_capabilities import ResolvedModelCapabilities
from ..model_catalog import (
    ModelCatalogError,
    ModelCatalogErrorCode,
    ModelIdentity,
    ModelLifecycle,
    ModelListResponse,
    ModelSelectRequest,
    ModelSelectResponse,
    SelectionApplyTiming,
    ServiceTier,
    authorize_and_select,
)
from ..model_catalog import ReasoningEffort as CatalogEffort
from ..model_runtime.reasoning_policy import (
    CompactionMode,
    CompactionOutcome,
    EffortChangeDecision,
    EffortChangeDisposition,
    ReasoningEffort,
    ReasoningEffortController,
    format_effort_label,
)
from .picker_types import (
    CapabilityBadges,
    DisabledReasonDetail,
    PendingEffortView,
    PermissionMode,
    PickerError,
    PickerErrorCode,
    PickerModelOption,
    PickerProjection,
    PickerRoleKind,
    RoleRouteConfig,
    RoleSelectionBinding,
    SelectionReceipt,
    build_picker_option,
    build_route_reasoning_caps,
    disabled_reason_label,
    format_cost_basis,
    format_provider_label,
    format_service_tier_label,
    resolve_entry_for_route,
    to_catalog_effort,
    to_runtime_effort,
)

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
    "UnifiedModelPicker",
    "format_cost_basis",
    "format_provider_label",
    "format_service_tier_label",
]


class UnifiedModelPicker:
    """Authoritative live model, effort, persistent mode, and speed controller."""

    def __init__(
        self,
        routes: Sequence[RoleRouteConfig],
        *,
        plus_role_target: str = "core",
        permission_mode: PermissionMode = PermissionMode.APPROVAL_REQUIRED,
    ) -> None:
        if not routes:
            raise PickerError(PickerErrorCode.UNKNOWN_ROLE, "at least one role route is required")
        self._routes: dict[str, RoleRouteConfig] = {r.role: r for r in routes}
        if plus_role_target not in self._routes:
            raise PickerError(
                PickerErrorCode.INVALID_ROLE_TARGET,
                f"unknown initial plus_role_target {plus_role_target!r}",
            )
        if not isinstance(permission_mode, PermissionMode):
            raise PickerError(
                PickerErrorCode.INVALID_PERMISSION_MODE,
                f"invalid permission mode {permission_mode!r}",
            )
        self._plus_role_target: str = plus_role_target
        self._permission_mode: PermissionMode = permission_mode
        self._catalogs: dict[str, ModelListResponse] = {}
        self._account_epochs: dict[str, int] = {r.role: 0 for r in routes}
        self._bindings: dict[str, RoleSelectionBinding] = {}
        self._effort_controllers: dict[str, ReasoningEffortController] = {}
        self._receipts: dict[str, SelectionReceipt] = {}
        self._receipt_seq: int = 0
        for route in routes:
            self._bindings[route.role] = RoleSelectionBinding(
                role=route.role,
                role_kind=route.role_kind,
                target_label=route.target_label,
                provider_id=None,
                provider_label=None,
                account_id=None,
                model_id=None,
                display_name=None,
                snapshot_id=None,
                effort=None,
                pending_effort=None,
                persistent_mode=False,
                service_tier=None,
                harness=route.harness,
                catalog_revision=None,
                apply_timing=SelectionApplyTiming.NO_THREAD,
                status="unconfigured",
                status_detail=None,
            )

    @property
    def roles(self) -> tuple[str, ...]:
        return tuple(self._routes)

    @property
    def plus_role_target(self) -> str:
        return self._plus_role_target

    @property
    def permission_mode(self) -> PermissionMode:
        return self._permission_mode

    def set_plus_role_target(self, role: str) -> str:
        """Change the composer `+` role target without altering any model selection."""
        if role not in self._routes:
            raise PickerError(PickerErrorCode.INVALID_ROLE_TARGET, f"unknown role {role!r}")
        self._plus_role_target = role
        return self._plus_role_target

    def set_permission_mode(self, mode: PermissionMode | str) -> PermissionMode:
        """Change workspace permission mode without altering any model selection."""
        try:
            parsed = mode if isinstance(mode, PermissionMode) else PermissionMode(mode)
        except ValueError as exc:
            raise PickerError(
                PickerErrorCode.INVALID_PERMISSION_MODE,
                f"unrecognized permission mode {mode!r}",
            ) from exc
        self._permission_mode = parsed
        return self._permission_mode

    def account_epoch(self, role: str) -> int:
        self._require_role(role)
        return self._account_epochs[role]

    def switch_account(self, role: str, *, new_account_id: str | None) -> int:
        """Advance role account epoch; drops incompatible pending effort without mutating drafts."""
        self._require_role(role)
        self._account_epochs[role] += 1
        current = self._bindings[role]
        controller = self._effort_controllers.pop(role, None)
        if controller is not None and current.pending_effort is not None:
            current = replace(current, pending_effort=None)
        status = "sign_in_required" if not new_account_id else current.status
        detail = "Sign-in required" if not new_account_id else current.status_detail
        self._bindings[role] = replace(
            current,
            account_id=new_account_id,
            status=status,
            status_detail=detail,
        )
        return self._account_epochs[role]

    def apply_catalog(
        self,
        role: str,
        response: ModelListResponse,
        *,
        expected_epoch: int | None = None,
    ) -> bool:
        """Ingest a scoped `ModelListResponse` for one role; ignores stale account epochs."""
        self._require_role(role)
        if expected_epoch is not None and expected_epoch != self._account_epochs[role]:
            return False
        self._catalogs[role] = response
        self._reconcile_binding_after_catalog_update(role, response)
        return True

    def observe_unavailable_target(
        self,
        role: str,
        *,
        model_id: str,
        effort: str | None,
        service_tier: str | None,
    ) -> None:
        """Keep an unavailable runtime selection visible without issuing a selection receipt."""
        response = self._catalogs[role]
        entry = next(
            item for item in response.models
            if item.identity.canonical_key == (response.scope.provider, model_id)
        )
        if entry.authorization.authorized:
            raise PickerError(PickerErrorCode.MODEL_UNAVAILABLE, "Expected a runtime denial")
        effective_effort = effort if effort is not None else entry.efforts.default
        binding = self._bindings[role]
        self._bindings[role] = replace(
            binding,
            provider_id=response.scope.provider,
            provider_label=format_provider_label(response.scope.provider),
            account_id=response.scope.account,
            model_id=model_id,
            display_name=entry.display_name,
            snapshot_id=entry.identity.snapshot_id,
            effort=to_runtime_effort(effective_effort) if effective_effort is not None else None,
            service_tier=ServiceTier(service_tier) if service_tier else entry.service_tiers.default,
            apply_timing=SelectionApplyTiming.IMMEDIATE,
        )
        self._reconcile_binding_after_catalog_update(role, response)

    def reconcile_runtime_snapshot(self, snapshot: UnifiedModelPicker) -> None:
        """Refresh observed selections while retaining intents for the same runtime binding."""
        for role, response in snapshot._catalogs.items():
            observed = snapshot._bindings[role]
            current = self._bindings.get(role)
            prior = self._catalogs.get(role)
            route = snapshot._routes[role]
            same_scope = prior is not None and prior.scope == response.scope
            if (
                same_scope
                and current is not None
                and current.account_id != observed.account_id
                and self._account_epochs[role] != 0
            ):
                # Account selection advanced before the old account's snapshot completed.
                continue
            same_selection = (
                same_scope
                and current is not None
                and current.account_id == observed.account_id
                and current.model_id == observed.model_id
                and current.snapshot_id == observed.snapshot_id
                and current.effort == observed.effort
                and current.persistent_mode == observed.persistent_mode
                and self._routes[role].transport == route.transport
            )
            self._routes[role] = route
            self._account_epochs.setdefault(role, 0)
            if prior is not None and not same_scope:
                self._account_epochs[role] += 1
            if same_selection and current is not None and current.pending_effort is not None:
                observed = replace(
                    observed,
                    pending_effort=current.pending_effort,
                    apply_timing=current.apply_timing,
                )
                if observed.status == "active":
                    observed = replace(
                        observed,
                        status="pending_compaction",
                        status_detail=current.pending_effort.display_state,
                    )
            elif not same_selection or role not in self._effort_controllers:
                self._effort_controllers.pop(role, None)
                if controller := snapshot._effort_controllers.get(role):
                    self._effort_controllers[role] = controller
            if not same_selection:
                self._receipts.pop(role, None)
            self._bindings[role] = observed
            self.apply_catalog(role, response)

    def options_for_role(
        self,
        role: str,
        *,
        include_hidden_current: bool = True,
    ) -> tuple[PickerModelOption, ...]:
        """Resolve picker rows strictly from shared catalog + capabilities for `role`."""
        route = self._require_role(role)
        response = self._catalogs.get(role)
        binding = self._bindings[role]
        if response is None:
            return ()

        current_key = (
            (binding.provider_id, binding.model_id)
            if binding.provider_id and binding.model_id
            else None
        )
        entries = sorted(response.models, key=lambda e: e.sort_key)
        options: list[PickerModelOption] = []
        for entry in entries:
            is_current = current_key == entry.identity.canonical_key
            if entry.visibility.hidden and not (include_hidden_current and is_current):
                continue
            resolved = resolve_entry_for_route(route, response, entry)
            options.append(build_picker_option(route, entry, resolved, is_current=is_current))
        return tuple(options)

    def projection(self, role: str) -> PickerProjection:
        """Build the single shared projection for Desktop, Pill, Agent Panel, and TUI."""
        route = self._require_role(role)
        response = self._catalogs.get(role)
        options = self.options_for_role(role)
        binding = self._bindings[role]
        empty_reason: str | None = None
        if not options:
            if response is None:
                empty_reason = "Catalog not loaded"
            elif not response.scope.account:
                empty_reason = "Sign-in required"
            else:
                empty_reason = "No models available"
        return PickerProjection(
            role=role,
            role_kind=route.role_kind,
            target_label=route.target_label,
            catalog_revision=response.revision if response else None,
            catalog_origin=response.origin if response else None,
            catalog_freshness=response.freshness if response else None,
            account_id=response.scope.account if response else binding.account_id,
            options=options,
            binding=binding,
            plus_role_target=self._plus_role_target,
            permission_mode=self._permission_mode,
            empty_state_reason=empty_reason,
        )

    def binding(self, role: str) -> RoleSelectionBinding:
        self._require_role(role)
        return self._bindings[role]

    def receipt(self, role: str) -> SelectionReceipt | None:
        self._require_role(role)
        return self._receipts.get(role)

    def select(
        self,
        role: str,
        *,
        provider_id: str,
        model_id: str,
        effort: ReasoningEffort | CatalogEffort | str | None = None,
        persistent_mode: bool = False,
        service_tier: ServiceTier | str | None = None,
        expected_revision: str | None = None,
    ) -> SelectionReceipt:
        """Validate and commit a model, effort, persistent, and speed selection for `role`."""
        route = self._require_role(role)
        response = self._catalogs.get(role)
        if response is None:
            raise PickerError(PickerErrorCode.MODEL_DISAPPEARED, "no live catalog loaded")
        if expected_revision is not None and expected_revision != response.revision:
            raise PickerError(
                PickerErrorCode.REVISION_MISMATCH,
                f"expected revision {expected_revision!r}, current is {response.revision!r}",
            )

        entry = {e.identity.canonical_key: e for e in response.models}.get((provider_id, model_id))
        if entry is None:
            raise PickerError(
                PickerErrorCode.MODEL_DISAPPEARED,
                f"model {provider_id}/{model_id} is no longer in catalog",
            )
        resolved = resolve_entry_for_route(route, response, entry)
        option = build_picker_option(route, entry, resolved, is_current=False)
        if not option.selectable:
            raise PickerError(
                PickerErrorCode.MODEL_UNAVAILABLE,
                option.disabled_reason or "Model unavailable",
            )

        parsed_tier = self._validate_tier(option, service_tier)
        requested_effort = self._validate_effort_or_persistent(option, effort, persistent_mode)

        req = ModelSelectRequest(
            scope=response.scope,
            provider_id=provider_id,
            model_id=model_id,
            effort=to_catalog_effort(requested_effort) if requested_effort is not None else None,
            service_tier=parsed_tier,
            expected_revision=response.revision,
        )
        prior_binding = self._bindings[role]
        prior_id = (
            ModelIdentity(provider_id=prior_binding.provider_id, model_id=prior_binding.model_id)
            if prior_binding.provider_id and prior_binding.model_id
            else None
        )
        try:
            select_resp: ModelSelectResponse = authorize_and_select(
                response.models,
                req,
                revision=response.revision,
                origin=response.origin,
                current_selection=prior_id,
                apply_timing=SelectionApplyTiming.IMMEDIATE,
            )
        except ModelCatalogError as exc:
            code_map = {
                ModelCatalogErrorCode.REJECTED_EFFORT: PickerErrorCode.REJECTED_EFFORT,
                ModelCatalogErrorCode.UNSUPPORTED_EFFORT: PickerErrorCode.UNSUPPORTED_EFFORT,
                ModelCatalogErrorCode.UNSUPPORTED_SERVICE_TIER: PickerErrorCode.UNSUPPORTED_SERVICE_TIER,
                ModelCatalogErrorCode.REVISION_MISMATCH: PickerErrorCode.REVISION_MISMATCH,
                ModelCatalogErrorCode.MODEL_NOT_FOUND: PickerErrorCode.MODEL_DISAPPEARED,
            }
            raise PickerError(code_map.get(exc.code, PickerErrorCode.MODEL_UNAVAILABLE), exc.detail) from exc

        effective_effort, pending_view, timing = self._apply_effort_policy(
            route=route,
            response=response,
            option=option,
            resolved=resolved,
            requested_effort=requested_effort,
            persistent_mode=persistent_mode,
            same_model=(
                prior_binding.provider_id == provider_id
                and prior_binding.model_id == model_id
                and prior_binding.account_id == response.scope.account
                and prior_binding.persistent_mode == persistent_mode
            ),
        )
        status = "pending_compaction" if pending_view is not None else "active"
        status_detail = pending_view.display_state if pending_view is not None else None
        new_binding = RoleSelectionBinding(
            role=role,
            role_kind=route.role_kind,
            target_label=route.target_label,
            provider_id=select_resp.provider_id,
            provider_label=option.provider_label,
            account_id=response.scope.account,
            model_id=select_resp.model_id,
            display_name=option.display_name,
            snapshot_id=option.snapshot_id,
            effort=effective_effort,
            pending_effort=pending_view,
            persistent_mode=persistent_mode,
            service_tier=parsed_tier,
            harness=route.harness,
            catalog_revision=response.revision,
            apply_timing=timing,
            status=status,
            status_detail=status_detail,
        )
        self._bindings[role] = new_binding
        return self._record_receipt(new_binding)

    def cancel_pending_effort(self, role: str) -> RoleSelectionBinding:
        """Cancel a deferred effort change on `role`, returning to current effective effort."""
        self._require_role(role)
        controller = self._effort_controllers.get(role)
        binding = self._bindings[role]
        if controller is None or controller.pending_intent is None:
            raise PickerError(PickerErrorCode.NO_PENDING_EFFORT, f"no pending effort for {role!r}")
        decision = controller.request_effort_change(controller.effective_effort)
        updated = replace(
            binding,
            effort=decision.effective_effort,
            pending_effort=None,
            apply_timing=SelectionApplyTiming.IMMEDIATE,
            status="active",
            status_detail=None,
        )
        self._bindings[role] = updated
        self._record_receipt(updated)
        return updated

    def revise_pending_effort(
        self, role: str, new_effort: ReasoningEffort | CatalogEffort | str
    ) -> RoleSelectionBinding:
        """Revise a pending deferred effort change; reverting to effective clears pending."""
        self._require_role(role)
        controller = self._effort_controllers.get(role)
        binding = self._bindings[role]
        if controller is None or controller.pending_intent is None:
            raise PickerError(PickerErrorCode.NO_PENDING_EFFORT, f"no pending effort for {role!r}")
        parsed = to_runtime_effort(new_effort)
        if parsed not in controller.capabilities.supported_efforts:
            raise PickerError(
                PickerErrorCode.UNSUPPORTED_EFFORT,
                f"{format_effort_label(parsed)} unsupported for {binding.model_id}",
            )
        decision = controller.request_effort_change(parsed)
        pending_view = (
            PendingEffortView(
                effective_effort=decision.effective_effort,
                pending_effort=decision.pending_effort,
                display_state=decision.display_state,
            )
            if decision.pending_effort is not None
            else None
        )
        updated = replace(
            binding,
            effort=decision.effective_effort,
            pending_effort=pending_view,
            apply_timing=(
                SelectionApplyTiming.AFTER_COMPACTION
                if pending_view is not None
                else SelectionApplyTiming.IMMEDIATE
            ),
            status="pending_compaction" if pending_view is not None else "active",
            status_detail=pending_view.display_state if pending_view is not None else None,
        )
        self._bindings[role] = updated
        self._record_receipt(updated)
        return updated

    def apply_compaction_result(
        self,
        role: str,
        *,
        succeeded: bool,
        mode: CompactionMode = CompactionMode.STANDALONE,
        replacement_history: Sequence[Mapping[str, Any]] = (),
        failure_reason: str | None = None,
    ) -> CompactionOutcome:
        """Commit or preserve deferred effort according to compaction result."""
        self._require_role(role)
        controller = self._effort_controllers.get(role)
        if controller is None:
            raise PickerError(PickerErrorCode.NO_PENDING_EFFORT, f"no effort controller for {role!r}")
        outcome = controller.on_compaction_result(
            succeeded=succeeded,
            mode=mode,
            replacement_history=replacement_history,
            failure_reason=failure_reason,
        )
        binding = self._bindings[role]
        pending_view = (
            PendingEffortView(
                effective_effort=outcome.effective_effort,
                pending_effort=outcome.pending_effort,
                display_state=controller.display_state(),
            )
            if outcome.pending_effort is not None
            else None
        )
        updated = replace(
            binding,
            effort=outcome.effective_effort,
            pending_effort=pending_view,
            apply_timing=(
                SelectionApplyTiming.AFTER_COMPACTION
                if pending_view is not None
                else SelectionApplyTiming.IMMEDIATE
            ),
            status="pending_compaction" if pending_view is not None else "active",
            status_detail=pending_view.display_state if pending_view is not None else None,
        )
        self._bindings[role] = updated
        self._record_receipt(updated)
        return outcome

    def snapshot_role_effort(self, role: str) -> dict[str, Any] | None:
        self._require_role(role)
        controller = self._effort_controllers.get(role)
        return controller.snapshot() if controller is not None else None

    def restore_role_effort(
        self, role: str, payload: Mapping[str, Any], *, response: ModelListResponse
    ) -> RoleSelectionBinding:
        """Restore persisted effort controller across reconnect, revalidating scope."""
        route = self._require_role(role)
        self.apply_catalog(role, response)
        binding = self._bindings[role]
        if binding.provider_id is None or binding.model_id is None:
            return binding
        entry = {e.identity.canonical_key: e for e in response.models}.get(
            (binding.provider_id, binding.model_id)
        )
        if entry is None:
            return binding
        resolved = resolve_entry_for_route(route, response, entry)
        option = build_picker_option(route, entry, resolved, is_current=True)
        if not option.supported_efforts:
            return binding
        route_caps = build_route_reasoning_caps(route, response, option, resolved, persistent_mode=False)
        restored = ReasoningEffortController.restore(payload, route_caps)
        self._effort_controllers[role] = restored
        pending_view = (
            PendingEffortView(
                effective_effort=restored.effective_effort,
                pending_effort=restored.pending_intent.target_effort,
                display_state=restored.display_state(),
            )
            if restored.pending_intent is not None
            else None
        )
        updated = replace(
            binding,
            effort=restored.effective_effort,
            pending_effort=pending_view,
            apply_timing=(
                SelectionApplyTiming.AFTER_COMPACTION
                if pending_view is not None
                else SelectionApplyTiming.IMMEDIATE
            ),
            status="pending_compaction" if pending_view is not None else "active",
            status_detail=pending_view.display_state if pending_view is not None else None,
        )
        self._bindings[role] = updated
        return updated

    def _require_role(self, role: str) -> RoleRouteConfig:
        route = self._routes.get(role)
        if route is None:
            raise PickerError(PickerErrorCode.UNKNOWN_ROLE, f"unknown role {role!r}")
        return route

    def _validate_tier(
        self, option: PickerModelOption, service_tier: ServiceTier | str | None
    ) -> ServiceTier | None:
        if service_tier is None:
            return option.default_tier
        try:
            parsed = (
                service_tier if isinstance(service_tier, ServiceTier) else ServiceTier(service_tier)
            )
        except ValueError as exc:
            raise PickerError(
                PickerErrorCode.UNSUPPORTED_SERVICE_TIER,
                f"unknown service tier {service_tier!r}",
            ) from exc
        if parsed not in option.supported_tiers:
            raise PickerError(
                PickerErrorCode.UNSUPPORTED_SERVICE_TIER,
                f"{format_service_tier_label(parsed)} unavailable for {option.display_name}",
            )
        return parsed

    def _validate_effort_or_persistent(
        self,
        option: PickerModelOption,
        effort: ReasoningEffort | CatalogEffort | str | None,
        persistent_mode: bool,
    ) -> ReasoningEffort | None:
        if persistent_mode:
            if not option.persistent_mode_available:
                raise PickerError(
                    PickerErrorCode.PERSISTENT_MODE_UNAVAILABLE,
                    option.persistent_mode_disabled_reason
                    or f"Persistent mode unavailable for {option.display_name}",
                )
            if effort is not None:
                raise PickerError(
                    PickerErrorCode.UNSUPPORTED_EFFORT,
                    "Fixed effort must be omitted when Persistent mode is active",
                )
            return None
        requested = to_runtime_effort(effort) if effort is not None else option.default_effort
        if requested is not None:
            if requested in option.rejected_efforts:
                raise PickerError(
                    PickerErrorCode.REJECTED_EFFORT,
                    f"{format_effort_label(requested)} rejected by {option.display_name}",
                )
            if option.supported_efforts and requested not in option.supported_efforts:
                raise PickerError(
                    PickerErrorCode.UNSUPPORTED_EFFORT,
                    f"{format_effort_label(requested)} unsupported by {option.display_name}",
                )
        return requested

    def _apply_effort_policy(
        self,
        *,
        route: RoleRouteConfig,
        response: ModelListResponse,
        option: PickerModelOption,
        resolved: ResolvedModelCapabilities,
        requested_effort: ReasoningEffort | None,
        persistent_mode: bool,
        same_model: bool,
    ) -> tuple[ReasoningEffort | None, PendingEffortView | None, SelectionApplyTiming]:
        if persistent_mode or requested_effort is None or not option.supported_efforts:
            self._effort_controllers.pop(route.role, None)
            return None, None, SelectionApplyTiming.IMMEDIATE

        route_caps = build_route_reasoning_caps(route, response, option, resolved, persistent_mode=False)
        existing = self._effort_controllers.get(route.role)
        if same_model and existing is not None:
            existing.rebind(route_caps)
            decision: EffortChangeDecision = existing.request_effort_change(requested_effort)
            if decision.disposition is EffortChangeDisposition.DEFERRED_UNTIL_COMPACTION:
                pending_view = PendingEffortView(
                    effective_effort=decision.effective_effort,
                    pending_effort=decision.pending_effort or requested_effort,
                    display_state=decision.display_state,
                )
                return decision.effective_effort, pending_view, SelectionApplyTiming.AFTER_COMPACTION
            if decision.disposition is EffortChangeDisposition.STAGED_CONFIGURATION_UPDATE:
                return requested_effort, None, SelectionApplyTiming.NEXT_TURN
            return decision.effective_effort, None, SelectionApplyTiming.IMMEDIATE

        controller = ReasoningEffortController(
            route_caps,
            initial_effort=requested_effort,
            has_history=route.has_history,
        )
        self._effort_controllers[route.role] = controller
        return controller.effective_effort, None, SelectionApplyTiming.IMMEDIATE

    def _reconcile_binding_after_catalog_update(
        self, role: str, response: ModelListResponse
    ) -> None:
        binding = self._bindings[role]
        if binding.provider_id is None or binding.model_id is None:
            return
        route = self._routes[role]
        entry = {e.identity.canonical_key: e for e in response.models}.get(
            (binding.provider_id, binding.model_id)
        )
        if entry is None:
            controller = self._effort_controllers.pop(role, None)
            if controller is not None:
                binding = replace(binding, pending_effort=None)
            self._bindings[role] = replace(
                binding,
                catalog_revision=response.revision,
                status="unavailable",
                status_detail=(
                    "Sign-in required"
                    if not response.scope.account
                    else "Model unavailable in current catalog"
                ),
            )
            return

        resolved = resolve_entry_for_route(route, response, entry)
        if not resolved.dispatch_authorized:
            status = (
                "retired_preserved"
                if entry.visibility.lifecycle in (ModelLifecycle.DEPRECATED, ModelLifecycle.SHUT_DOWN)
                else ("sign_in_required" if not response.scope.account else "unavailable")
            )
            detail = disabled_reason_label(entry, resolved.exclusion_reason)
            self._bindings[role] = replace(
                binding,
                catalog_revision=response.revision,
                status=status,
                status_detail=detail,
            )
            return

        controller = self._effort_controllers.get(role)
        if controller is not None and binding.pending_effort is not None:
            option = build_picker_option(route, entry, resolved, is_current=True)
            route_caps = build_route_reasoning_caps(
                route, response, option, resolved, persistent_mode=binding.persistent_mode
            )
            if not controller.revalidate_pending_intent(route_caps):
                binding = replace(
                    binding,
                    pending_effort=None,
                    apply_timing=SelectionApplyTiming.IMMEDIATE,
                    status="active",
                    status_detail=None,
                )
        self._bindings[role] = replace(binding, catalog_revision=response.revision)

    def _record_receipt(self, binding: RoleSelectionBinding) -> SelectionReceipt:
        assert binding.provider_id is not None and binding.model_id is not None
        assert binding.display_name is not None and binding.catalog_revision is not None
        self._receipt_seq += 1
        receipt = SelectionReceipt(
            receipt_id=f"sel-{self._receipt_seq:04d}",
            role=binding.role,
            role_kind=binding.role_kind,
            target_label=binding.target_label,
            provider_id=binding.provider_id,
            account_id=binding.account_id,
            model_id=binding.model_id,
            display_name=binding.display_name,
            effort=binding.effort,
            pending_effort=(
                binding.pending_effort.pending_effort if binding.pending_effort is not None else None
            ),
            effort_display=binding.effort_display,
            persistent_mode=binding.persistent_mode,
            service_tier=binding.service_tier,
            harness=binding.harness,
            catalog_revision=binding.catalog_revision,
            apply_timing=binding.apply_timing,
        )
        self._receipts[binding.role] = receipt
        return receipt
