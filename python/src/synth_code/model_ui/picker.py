"""Shared live model, effort, persistent mode, and speed picker controller (SUB-615).

Populates Desktop controls, Pill target picker, Agent panel, and TUI ``/model`` from the same
``model_catalog`` and ``model_capabilities`` pipeline without hardcoded allowlists. The runtime
decides when an effort applies; the picker shows what it reports (``observe_effort``, SUB-631).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from ..effort_state import EffortState, EffortTiming
from ..model_catalog import (
    AvailabilityReason,
    ListFault,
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
from ..model_list_view import Remedy, Unavailable, choosable, heading, unknown_model
from ..model_runtime.reasoning_types import ReasoningEffort, format_effort_label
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
    format_provider_label,
    format_service_tier_label,
    refusal,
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
    "format_provider_label",
    "format_service_tier_label",
]


_APPLY_TIMING = {
    EffortTiming.NEXT_TURN: SelectionApplyTiming.NEXT_TURN,
    EffortTiming.AFTER_COMPACTION: SelectionApplyTiming.AFTER_COMPACTION,
}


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
        # What the runtime last reported per role; a refused selection returns to it.
        self._confirmed: dict[str, RoleSelectionBinding] = {}
        # The runtime's own words for why a role's current model cannot run.
        self._refused: dict[str, str | None] = {}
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

    def observe_target(
        self,
        role: str,
        *,
        model_id: str,
        effort: str | None,
        service_tier: str | None,
        refused: str | None = None,
    ) -> None:
        """Show the selection the runtime reports, whether or not it can be used now."""
        response = self._catalogs[role]
        key = (response.scope.provider, model_id)
        entry = next((item for item in response.models if item.identity.canonical_key == key), None)
        binding = self._bindings[role]
        self._refused[role] = refused
        self._bindings[role] = replace(
            binding,
            provider_id=response.scope.provider,
            provider_label=format_provider_label(response.scope.provider),
            account_id=response.scope.account,
            model_id=model_id,
            display_name=model_id if entry is None else entry.display_name,
            snapshot_id=None if entry is None else entry.identity.snapshot_id,
            effort=None if effort is None else to_runtime_effort(effort),
            service_tier=ServiceTier(service_tier or ServiceTier.STANDARD),
            catalog_revision=response.revision,
            apply_timing=SelectionApplyTiming.IMMEDIATE,
            status="active",
            status_detail=None,
        )
        self._reconcile_binding_after_catalog_update(role, response)
        self._confirmed[role] = self._bindings[role]

    def reconcile_runtime_snapshot(self, snapshot: UnifiedModelPicker) -> None:
        """Replace each role's selection with the one the runtime reports."""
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
            if not same_selection:
                self._receipts.pop(role, None)
            self._bindings[role] = observed
            self._refused[role] = snapshot._refused.get(role)
            self.apply_catalog(role, response)
            self._confirmed[role] = self._bindings[role]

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
            option = build_picker_option(route, entry, resolved, is_current=is_current)
            if is_current and (refused := self._refused.get(role)) is not None:
                option = replace(option, selectable=False, disabled_reason=refused)
            options.append(option)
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
            elif response.fault is ListFault.SIGNED_OUT:
                empty_reason = "Sign in needed"
            else:
                empty_reason = "No models available"
        return PickerProjection(
            role=role,
            role_kind=route.role_kind,
            target_label=route.target_label,
            catalog_revision=response.revision if response else None,
            source=None if response is None else heading(response),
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
                unknown_model(model_id, (known.identity.model_id for known in response.models if choosable(known))),
            )
        resolved = resolve_entry_for_route(route, response, entry)
        option = build_picker_option(route, entry, resolved, is_current=False)
        prior_binding = self._bindings[role]
        same = (prior_binding.provider_id, prior_binding.model_id) == (provider_id, model_id)
        if same and (refused := self._refused.get(role)) is not None:
            raise PickerError(PickerErrorCode.MODEL_UNAVAILABLE, refused)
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
            service_tier=parsed_tier if entry.service_tiers.supported else None,
            expected_revision=response.revision,
        )
        self._refused[role] = None  # It named the model this selection replaces.
        prior_id = (
            ModelIdentity(provider_id=prior_binding.provider_id, model_id=prior_binding.model_id)
            if prior_binding.provider_id and prior_binding.model_id
            else None
        )
        # Nobody has checked this model yet, so there is no grant to verify here: the runtime decides
        # when the selection reaches it.
        unchecked = entry.authorization.availability is AvailabilityReason.NOT_CHECKED
        try:
            select_resp = ModelSelectResponse(
                scope=req.scope, revision=response.revision, provider_id=provider_id, model_id=model_id,
                applied=SelectionApplyTiming.IMMEDIATE, effort=req.effort, service_tier=req.service_tier,
            ) if unchecked else authorize_and_select(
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
            effort=requested_effort if option.supported_efforts else None,
            pending_effort=None,
            persistent_mode=persistent_mode,
            service_tier=parsed_tier,
            harness=route.harness,
            catalog_revision=response.revision,
            apply_timing=SelectionApplyTiming.IMMEDIATE,
            status="active",
            status_detail=None,
        )
        self._bindings[role] = new_binding
        return self._record_receipt(new_binding)

    def observe_effort(self, role: str, state: EffortState | None) -> RoleSelectionBinding:
        """Show the effort the runtime reports for `role`. None: the route offers no effort."""
        self._require_role(role)
        pending = None if state is None else state.pending
        view = None
        timing = SelectionApplyTiming.IMMEDIATE
        if state is not None and pending is not None:
            view = PendingEffortView(
                effective_effort=to_runtime_effort(state.in_use),
                pending_effort=to_runtime_effort(pending.effort),
                display_state=state.label,
            )
            timing = _APPLY_TIMING[pending.applies]
        updated = replace(
            self._bindings[role],
            effort=None if state is None else to_runtime_effort(state.in_use),
            pending_effort=view,
            apply_timing=timing,
        )
        if updated.status in ("active", "pending_compaction"):
            updated = replace(
                updated,
                status="pending_compaction" if timing is SelectionApplyTiming.AFTER_COMPACTION else "active",
                status_detail=None if view is None else view.display_state,
            )
            self._record_receipt(updated)
        self._bindings[role] = self._confirmed[role] = updated
        return updated

    def selection_refused(self, role: str) -> None:
        """The runtime refused the last selection: show the one it still uses."""
        self._require_role(role)
        if (confirmed := self._confirmed.get(role)) is not None:
            self._bindings[role] = confirmed
            self._receipts.pop(role, None)

    def cancel_pending_effort(self, role: str) -> SelectionReceipt:
        """Withdraw a waiting change: request the effort already in use."""
        return self.revise_pending_effort(role, self._pending_binding(role).effort)

    def revise_pending_effort(
        self, role: str, new_effort: ReasoningEffort | CatalogEffort | str
    ) -> SelectionReceipt:
        """Request another effort in place of the waiting one."""
        binding = self._pending_binding(role)
        return self.select(
            role,
            provider_id=binding.provider_id,
            model_id=binding.model_id,
            effort=new_effort,
            service_tier=binding.service_tier,
        )

    def _pending_binding(self, role: str) -> RoleSelectionBinding:
        self._require_role(role)
        binding = self._bindings[role]
        if binding.pending_effort is None:
            raise PickerError(PickerErrorCode.NO_PENDING_EFFORT, f"no pending effort for {role!r}")
        return binding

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
        if effort is not None and not option.supported_efforts:
            raise PickerError(
                PickerErrorCode.UNSUPPORTED_EFFORT,
                f"{option.display_name} has no reasoning effort setting",
            )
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
            self._bindings[role] = replace(
                binding,
                pending_effort=None,
                catalog_revision=response.revision,
                status="unavailable",
                status_detail=(
                    "Sign in needed"
                    if response.fault is ListFault.SIGNED_OUT
                    else "Not in this account's list"
                ),
            )
            return

        resolved = resolve_entry_for_route(route, response, entry)
        said = self._refused.get(role)
        refused = Unavailable(said) if said is not None else refusal(entry, resolved)
        if refused is not None:
            status = (
                "retired_preserved"
                if entry.visibility.lifecycle in (ModelLifecycle.DEPRECATED, ModelLifecycle.SHUT_DOWN)
                else ("sign_in_required" if refused.remedy is Remedy.SIGN_IN else "unavailable")
            )
            self._bindings[role] = replace(
                binding,
                catalog_revision=response.revision,
                status=status,
                status_detail=refused.label,
            )
            return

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
