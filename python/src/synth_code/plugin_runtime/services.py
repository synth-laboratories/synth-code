"""Runtime-owned typed service registry, topological activation, safe unload, and fault recovery (SUB-590)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field, replace

from ._service_contracts import (
    DisposableResource,
    DisposalRecord,
    EffectOutcome,
    EffectReceipt,
    FaultKind,
    FaultRecord,
    OptionalResolution,
    RecoveryErrorCode,
    ResolutionIssue,
    ResolutionIssueCode,
    ResolutionPlan,
    ResourceKind,
    RestoreReceipt,
    RuntimeConfigurationSnapshot,
    SemVer,
    SemVerRange,
    ServiceActivationContext,
    ServiceBinding,
    ServiceContractError,
    ServiceFaultError,
    ServiceHooks,
    ServiceLifecycleError,
    ServiceLifecycleState,
    ServicePluginSpec,
    ServiceProvision,
    ServiceRecoveryError,
    ServiceRequirement,
    ServiceResolutionError,
    ServiceScope,
    SubscriptionRecord,
    UnloadReceipt,
    resolve_service_graph,
)

__all__ = (
    "DisposableResource",
    "DisposalRecord",
    "EffectOutcome",
    "EffectReceipt",
    "FaultKind",
    "FaultRecord",
    "OptionalResolution",
    "RecoveryErrorCode",
    "ResolutionIssue",
    "ResolutionIssueCode",
    "ResolutionPlan",
    "ResourceKind",
    "RestoreReceipt",
    "RuntimeConfigurationSnapshot",
    "SemVer",
    "SemVerRange",
    "ServiceActivationContext",
    "ServiceBinding",
    "ServiceContractError",
    "ServiceFaultError",
    "ServiceHooks",
    "ServiceLifecycleError",
    "ServiceLifecycleState",
    "ServicePluginSpec",
    "ServiceProvision",
    "ServiceRecoveryError",
    "ServiceRegistry",
    "ServiceRequirement",
    "ServiceResolutionError",
    "ServiceScope",
    "SubscriptionRecord",
    "UnloadReceipt",
    "resolve_service_graph",
)


@dataclass(slots=True)
class _PluginEntry:
    spec: ServicePluginSpec
    hooks: ServiceHooks
    state: ServiceLifecycleState = ServiceLifecycleState.REGISTERED
    instance: object = None
    start_count: int = 0
    resources: list[DisposableResource] = field(default_factory=list)
    approval_incarnation: tuple[int, int, int] | None = None
    approval_revoked: bool = False


class ServiceRegistry:
    """Runtime-owned typed service resolver, lifecycle manager, and fault reconciler."""

    def __init__(self, *, max_workers: int = 4) -> None:
        self._entries: dict[str, _PluginEntry] = {}
        self._bindings: tuple[ServiceBinding, ...] = ()
        self._activation_order: tuple[str, ...] = ()
        self._subscriptions: dict[tuple[str, str, str], SubscriptionRecord] = {}
        self._subscription_generation: int = 0
        self._effects: dict[str, EffectReceipt] = {}
        self._faults: list[FaultRecord] = []
        self._last_valid_config: RuntimeConfigurationSnapshot | None = None
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="synth-svc")

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    @property
    def last_valid_config(self) -> RuntimeConfigurationSnapshot | None:
        return self._last_valid_config

    @property
    def faults(self) -> tuple[FaultRecord, ...]:
        return tuple(self._faults)

    def state(self, plugin_id: str) -> ServiceLifecycleState:
        return self._require_entry(plugin_id).state

    def find_state(self, plugin_id: str) -> ServiceLifecycleState | None:
        """The state of a registered plugin, or ``None`` when it is not in the graph."""
        entry = self._entries.get(plugin_id)
        return None if entry is None else entry.state

    @property
    def registered(self) -> Mapping[str, ServicePluginSpec]:
        return {plugin_id: entry.spec for plugin_id, entry in self._entries.items()}

    @property
    def bindings(self) -> tuple[ServiceBinding, ...]:
        return self._bindings

    @property
    def in_flight(self) -> tuple[EffectReceipt, ...]:
        return tuple(r for r in self._effects.values() if r.outcome is EffectOutcome.IN_FLIGHT)

    def forget(self, plugin_id: str) -> None:
        """Drop a stopped plugin from the graph. Its receipts and faults stay readable."""
        entry = self._require_entry(plugin_id)
        if entry.state in (ServiceLifecycleState.ACTIVE, ServiceLifecycleState.STARTING):
            raise ServiceLifecycleError(f"cannot forget running plugin {plugin_id!r}")
        del self._entries[plugin_id]
        self._bindings = tuple(
            b for b in self._bindings if plugin_id not in (b.consumer_id, b.provider_id)
        )

    def start_count(self, plugin_id: str) -> int:
        return self._require_entry(plugin_id).start_count

    def spec(self, plugin_id: str) -> ServicePluginSpec:
        return self._require_entry(plugin_id).spec

    def instance(self, plugin_id: str) -> object:
        entry = self._require_entry(plugin_id)
        if entry.state is not ServiceLifecycleState.ACTIVE:
            raise ServiceLifecycleError(
                f"plugin {plugin_id!r} is not active (state={entry.state.value})"
            )
        return entry.instance

    def active_subscriptions(
        self, *, consumer_id: str | None = None, provider_id: str | None = None
    ) -> tuple[SubscriptionRecord, ...]:
        result: list[SubscriptionRecord] = []
        for sub in self._subscriptions.values():
            if not sub.active:
                continue
            if consumer_id is not None and sub.consumer_id != consumer_id:
                continue
            if provider_id is not None and sub.provider_id != provider_id:
                continue
            result.append(sub)
        return tuple(result)

    def register(
        self,
        spec: ServicePluginSpec,
        hooks: ServiceHooks | None = None,
        *,
        approval_incarnation: tuple[int, int, int] | None = None,
    ) -> None:
        if spec.plugin_id in self._entries:
            raise ServiceResolutionError((ResolutionIssue(
                ResolutionIssueCode.DUPLICATE_PLUGIN, spec.plugin_id, "*", None,
                f"plugin {spec.plugin_id!r} is already registered",
            ),))
        self._entries[spec.plugin_id] = _PluginEntry(
            spec=spec, hooks=hooks or ServiceHooks(), approval_incarnation=approval_incarnation,
        )

    def verify_approval_incarnation(
        self, plugin_id: str, current_incarnation: tuple[int, int, int] | None,
    ) -> bool:
        """A changed or missing approval requires a fresh registration before restart."""
        entry = self._require_entry(plugin_id)
        matches = current_incarnation is not None and entry.approval_incarnation == current_incarnation
        if matches and not entry.approval_revoked:
            return True
        entry.approval_revoked = True
        if entry.state is ServiceLifecycleState.ACTIVE:
            self.unload_provider(plugin_id)
        return False

    def resolve(
        self,
        *,
        candidate_specs: Mapping[str, ServicePluginSpec] | None = None,
        exclude_plugins: Sequence[str] = (),
    ) -> ResolutionPlan:
        specs = dict(self.registered if candidate_specs is None else candidate_specs)
        for excluded in exclude_plugins:
            specs.pop(excluded, None)
        return resolve_service_graph(specs)

    def activate_all(self) -> ResolutionPlan:
        """Validate entire graph first, then activate providers in strict topological order."""
        plan = self.resolve()
        if not plan.ok:
            raise ServiceResolutionError(plan.issues)

        started_this_round: list[str] = []
        try:
            for plugin_id in plan.activation_order:
                entry = self._entries[plugin_id]
                if entry.state is ServiceLifecycleState.ACTIVE:
                    continue
                self._start_entry(entry, plan)
                started_this_round.append(plugin_id)
        except ServiceFaultError:
            for started_id in reversed(started_this_round):
                self._dispose_entry_resources(self._entries[started_id], provider_filter=None)
                self._entries[started_id].state = ServiceLifecycleState.REGISTERED
                self._entries[started_id].instance = None
            raise

        self._bindings = plan.bindings
        self._activation_order = plan.activation_order
        self._capture_valid_snapshot(plan)
        return plan

    def unload_provider(
        self,
        provider_id: str,
        *,
        exclude_receipt_ids: frozenset[str] = frozenset(),
    ) -> UnloadReceipt:
        """Remove a provider during active work, disposing dependents in reverse topological order."""
        target = self._require_entry(provider_id)
        if target.state is ServiceLifecycleState.UNLOADED:
            return UnloadReceipt(provider_id, (), (), (), ())

        required_dependents = self._transitive_required_dependents(provider_id)
        order_index = {pid: idx for idx, pid in enumerate(self._activation_order)}
        ordered_dependents = sorted(
            required_dependents,
            key=lambda pid: order_index.get(pid, 0),
            reverse=True,
        )

        disposed_plugins: list[str] = []
        disposed_records: list[DisposalRecord] = []
        suspended: list[str] = []

        for binding in self._bindings:
            if (
                binding.provider_id == provider_id
                and not binding.required
                and binding.consumer_id not in required_dependents
            ):
                opt_entry = self._entries[binding.consumer_id]
                if opt_entry.state is ServiceLifecycleState.ACTIVE:
                    if opt_entry.hooks.on_dependency_removed is not None:
                        opt_entry.hooks.on_dependency_removed(
                            binding.consumer_id, provider_id, binding.interface_name
                        )
                    disposed_records.extend(
                        self._dispose_entry_resources(opt_entry, provider_filter=provider_id)
                    )

        for dep_id in ordered_dependents:
            dep_entry = self._entries[dep_id]
            if dep_entry.state is not ServiceLifecycleState.ACTIVE:
                continue
            for binding in self._bindings:
                if binding.consumer_id == dep_id and binding.provider_id in (
                    required_dependents | {provider_id}
                ) and dep_entry.hooks.on_dependency_removed is not None:
                    dep_entry.hooks.on_dependency_removed(
                        dep_id, binding.provider_id, binding.interface_name
                    )
            disposed_records.extend(self._dispose_entry_resources(dep_entry, provider_filter=None))
            if dep_entry.hooks.on_stop is not None:
                dep_entry.hooks.on_stop(dep_id)
            dep_entry.instance = None
            dep_entry.state = ServiceLifecycleState.SUSPENDED
            disposed_plugins.append(dep_id)
            suspended.append(dep_id)

        disposed_records.extend(self._dispose_entry_resources(target, provider_filter=None))
        if target.hooks.on_stop is not None:
            target.hooks.on_stop(provider_id)
        target.instance = None
        target.state = ServiceLifecycleState.UNLOADED
        disposed_plugins.append(provider_id)

        in_doubt = self._mark_in_flight_in_doubt(
            set(disposed_plugins),
            detail="provider_unloaded",
            exclude_receipt_ids=exclude_receipt_ids,
        )
        return UnloadReceipt(
            target_plugin_id=provider_id,
            disposed_plugins_order=tuple(disposed_plugins),
            disposed_resources=tuple(disposed_records),
            suspended_plugins=tuple(suspended),
            in_doubt_effects=in_doubt,
        )

    def restore_provider(self, provider_id: str) -> RestoreReceipt:
        """Restore an unloaded provider and its suspended dependents with exactly one subscription each."""
        target = self._require_entry(provider_id)
        if target.state is ServiceLifecycleState.ACTIVE:
            return RestoreReceipt(provider_id, (), self.active_subscriptions(provider_id=provider_id))
        if target.state not in (
            ServiceLifecycleState.UNLOADED, ServiceLifecycleState.CRASHED,
            ServiceLifecycleState.FAILED, ServiceLifecycleState.TIMED_OUT, ServiceLifecycleState.IN_DOUBT,
        ):
            raise ServiceLifecycleError(f"cannot restore plugin {provider_id!r} from state {target.state.value!r}")

        plan = self.resolve()
        if not plan.ok:
            raise ServiceResolutionError(plan.issues)

        restored_order: list[str] = []
        self._start_entry(target, plan)
        restored_order.append(provider_id)

        for plugin_id in plan.activation_order:
            if plugin_id == provider_id:
                continue
            entry = self._entries[plugin_id]
            if entry.state is ServiceLifecycleState.SUSPENDED:
                required_providers = {
                    b.provider_id for b in plan.bindings if b.consumer_id == plugin_id and b.required
                }
                if all(self._entries[p].state is ServiceLifecycleState.ACTIVE for p in required_providers):
                    self._start_entry(entry, plan)
                    restored_order.append(plugin_id)

        for binding in plan.bindings:
            if binding.provider_id == provider_id and not binding.required:
                opt_entry = self._entries[binding.consumer_id]
                if (
                    opt_entry.state is ServiceLifecycleState.ACTIVE
                    and binding.consumer_id not in restored_order
                    and opt_entry.hooks.on_dependency_restored is not None
                ):
                    consumer_bindings = {
                        b.interface_name: b for b in plan.bindings if b.consumer_id == binding.consumer_id
                    }
                    resolved_services = {
                        b.interface_name: self._entries[b.provider_id].instance
                        for b in plan.bindings
                        if b.consumer_id == binding.consumer_id
                        and self._entries[b.provider_id].state is ServiceLifecycleState.ACTIVE
                    }
                    ctx = self._build_context(opt_entry, consumer_bindings, resolved_services)
                    opt_entry.hooks.on_dependency_restored(ctx, provider_id, binding.interface_name)

        self._bindings = plan.bindings
        self._activation_order = plan.activation_order
        self._capture_valid_snapshot(plan)
        return RestoreReceipt(
            target_plugin_id=provider_id,
            restored_plugins_order=tuple(restored_order),
            active_subscriptions=self.active_subscriptions(provider_id=provider_id),
        )

    def begin_effect(
        self,
        plugin_id: str,
        operation: str,
        *,
        revision: str | None = None,
        receipt_id: str | None = None,
        attempt: int = 1,
        reconciled_from_receipt_id: str | None = None,
    ) -> EffectReceipt:
        entry = self._require_entry(plugin_id)
        resolved_id = receipt_id or f"rcpt-{uuid.uuid4().hex[:12]}"
        if resolved_id in self._effects:
            raise ServiceLifecycleError(f"effect receipt {resolved_id!r} already exists")
        receipt = EffectReceipt(
            receipt_id=resolved_id,
            plugin_id=plugin_id,
            operation=operation,
            revision=revision or entry.spec.revision,
            attempt=attempt,
            outcome=EffectOutcome.IN_FLIGHT,
            reconciled_from_receipt_id=reconciled_from_receipt_id,
        )
        self._effects[resolved_id] = receipt
        return receipt

    def complete_effect(self, receipt_id: str, *, detail: str = "") -> EffectReceipt:
        return self._set_effect_outcome(receipt_id, EffectOutcome.CONFIRMED, detail=detail)

    def fail_effect(
        self, receipt_id: str, *, in_doubt: bool = False, detail: str = ""
    ) -> EffectReceipt:
        outcome = EffectOutcome.IN_DOUBT if in_doubt else EffectOutcome.FAILED
        return self._set_effect_outcome(receipt_id, outcome, detail=detail)

    def effect_receipt(self, receipt_id: str) -> EffectReceipt:
        receipt = self._effects.get(receipt_id)
        if receipt is None:
            raise ServiceRecoveryError(
                RecoveryErrorCode.UNKNOWN_RECEIPT,
                f"unknown effect receipt {receipt_id!r}",
                receipt_id=receipt_id,
            )
        return receipt

    def unresolved_outcomes(self) -> tuple[EffectReceipt, ...]:
        return tuple(
            receipt
            for receipt in self._effects.values()
            if receipt.outcome in (EffectOutcome.IN_DOUBT, EffectOutcome.UNRESOLVED)
        )

    def reconcile_effect(
        self,
        receipt_id: str,
        reconciler: Callable[[EffectReceipt], EffectOutcome],
    ) -> EffectReceipt:
        receipt = self.effect_receipt(receipt_id)
        if receipt.outcome in (EffectOutcome.CONFIRMED, EffectOutcome.FAILED, EffectOutcome.CANCELLED):
            return receipt
        try:
            resolved = reconciler(receipt)
        except Exception as exc:  # noqa: BLE001 - plugin code; the effect stays unresolved with the cause
            reason = f"reconciler_error: {type(exc).__name__}: {exc}"
            return self._set_effect_outcome(receipt_id, EffectOutcome.UNRESOLVED, detail=reason)
        pending = (EffectOutcome.IN_FLIGHT, EffectOutcome.IN_DOUBT, EffectOutcome.UNRESOLVED)
        if not isinstance(resolved, EffectOutcome) or resolved in pending:
            return self._set_effect_outcome(receipt_id, EffectOutcome.UNRESOLVED, detail="reconciler could not confirm terminal outcome")
        return self._set_effect_outcome(receipt_id, resolved, detail=f"reconciled:{resolved.value}")

    def retry_effect(
        self,
        receipt_id: str,
        action: Callable[[], object],
        *,
        reconciler: Callable[[EffectReceipt], EffectOutcome],
    ) -> tuple[EffectReceipt, object]:
        """Reconcile an in-flight or in-doubt receipt before retrying; refuse unresolved outcomes."""
        settled = self.reconcile_effect(receipt_id, reconciler)
        if settled.outcome is EffectOutcome.CONFIRMED:
            return settled, None
        if settled.outcome in (EffectOutcome.IN_DOUBT, EffectOutcome.UNRESOLVED, EffectOutcome.IN_FLIGHT):
            raise ServiceRecoveryError(
                RecoveryErrorCode.UNRESOLVED_IN_FLIGHT_EFFECT,
                f"cannot retry {receipt_id!r} while outcome is {settled.outcome.value}",
                receipt_id=receipt_id,
            )
        next_receipt = self.begin_effect(
            settled.plugin_id,
            settled.operation,
            revision=settled.revision,
            attempt=settled.attempt + 1,
            reconciled_from_receipt_id=settled.receipt_id,
        )
        try:
            result = action()
        except TimeoutError as exc:
            self._set_effect_outcome(next_receipt.receipt_id, EffectOutcome.IN_DOUBT, detail=str(exc))
            raise ServiceRecoveryError(
                RecoveryErrorCode.UNRESOLVED_IN_FLIGHT_EFFECT,
                f"retry timed out for {next_receipt.receipt_id!r}",
                receipt_id=next_receipt.receipt_id,
            ) from exc
        except Exception as exc:
            self._set_effect_outcome(
                next_receipt.receipt_id,
                EffectOutcome.FAILED,
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise
        confirmed = self._set_effect_outcome(
            next_receipt.receipt_id, EffectOutcome.CONFIRMED, detail="retried"
        )
        return confirmed, result

    def report_crash(self, plugin_id: str, detail: str) -> UnloadReceipt:
        """Handle unexpected crash: mark in-flight effects in_doubt, dispose dependents, retain config."""
        entry = self._require_entry(plugin_id)
        in_doubt = self._mark_in_flight_in_doubt({plugin_id}, detail=f"crash:{detail}")
        receipt = self.unload_provider(plugin_id)
        entry.state = ServiceLifecycleState.CRASHED
        all_in_doubt = tuple(dict.fromkeys((*in_doubt, *receipt.in_doubt_effects)))
        first = all_in_doubt[0] if all_in_doubt else None
        self._record_fault(entry, FaultKind.PROCESS_CRASH, detail, first, in_doubt=bool(all_in_doubt))
        return replace(receipt, in_doubt_effects=all_in_doubt)

    def upgrade_plugin(
        self,
        new_spec: ServicePluginSpec,
        new_hooks: ServiceHooks | None = None,
        *,
        pre_commit_effect: Callable[[EffectReceipt], None] | None = None,
    ) -> ResolutionPlan:
        """Stage and validate an upgrade before cutover; retain last valid config on failure."""
        plugin_id = new_spec.plugin_id
        entry = self._require_entry(plugin_id)
        if entry.approval_incarnation is not None and new_spec.revision != entry.spec.revision:
            raise ServiceLifecycleError(f"new revision requires fresh approval for {plugin_id!r}")
        unresolved = [r for r in self.unresolved_outcomes() if r.plugin_id == plugin_id]
        if unresolved:
            raise ServiceRecoveryError(
                RecoveryErrorCode.UNRESOLVED_IN_FLIGHT_EFFECT,
                f"plugin {plugin_id!r} has unresolved receipt {unresolved[0].receipt_id!r}",
                receipt_id=unresolved[0].receipt_id,
            )

        plan = resolve_service_graph({**self.registered, plugin_id: new_spec})
        if not plan.ok:
            raise ServiceResolutionError(plan.issues)

        previous_spec, previous_hooks = entry.spec, entry.hooks
        was_active = entry.state is ServiceLifecycleState.ACTIVE
        upgrade_receipt = self.begin_effect(plugin_id, "service.upgrade", revision=new_spec.revision)

        try:
            if pre_commit_effect is not None:
                pre_commit_effect(upgrade_receipt)
            if was_active:
                self.unload_provider(
                    plugin_id, exclude_receipt_ids=frozenset({upgrade_receipt.receipt_id})
                )
            entry.spec = new_spec
            entry.hooks = new_hooks or ServiceHooks()
            self._start_entry(entry, plan)
            for pid in plan.activation_order:
                if pid != plugin_id and self._entries[pid].state is ServiceLifecycleState.SUSPENDED:
                    self._start_entry(self._entries[pid], plan)
        except Exception as exc:
            current_rcpt = self._effects[upgrade_receipt.receipt_id]
            in_doubt = not (isinstance(exc, ServiceFaultError) and not exc.fault.in_doubt)
            if current_rcpt.outcome is EffectOutcome.IN_FLIGHT:
                self._set_effect_outcome(
                    upgrade_receipt.receipt_id,
                    EffectOutcome.IN_DOUBT if in_doubt else EffectOutcome.FAILED,
                    detail=f"interrupted_upgrade: {type(exc).__name__}: {exc}",
                )
            entry.spec, entry.hooks = previous_spec, previous_hooks
            if was_active:
                entry.state = ServiceLifecycleState.UNLOADED
                self.restore_provider(plugin_id)
            fault = FaultRecord(
                kind=FaultKind.INTERRUPTED_UPGRADE,
                plugin_id=plugin_id,
                revision=new_spec.revision,
                detail=f"{type(exc).__name__}: {exc}",
                in_doubt=in_doubt,
                receipt_id=upgrade_receipt.receipt_id,
                retained_revision=previous_spec.revision,
            )
            self._faults.append(fault)
            raise ServiceFaultError(fault) from exc

        self._set_effect_outcome(upgrade_receipt.receipt_id, EffectOutcome.CONFIRMED, detail="upgraded")
        self._bindings = plan.bindings
        self._activation_order = plan.activation_order
        self._capture_valid_snapshot(plan)
        return plan

    def recover_plugin(
        self,
        plugin_id: str,
        *,
        reconciler: Callable[[EffectReceipt], EffectOutcome],
    ) -> RestoreReceipt:
        """Reconcile all in-doubt/unresolved receipts for plugin_id before restoring."""
        self._require_entry(plugin_id)
        for receipt in tuple(self._effects.values()):
            if receipt.plugin_id == plugin_id and receipt.outcome in (
                EffectOutcome.IN_FLIGHT,
                EffectOutcome.IN_DOUBT,
                EffectOutcome.UNRESOLVED,
            ):
                settled = self.reconcile_effect(receipt.receipt_id, reconciler)
                if settled.outcome in (
                    EffectOutcome.IN_DOUBT,
                    EffectOutcome.UNRESOLVED,
                    EffectOutcome.IN_FLIGHT,
                ):
                    raise ServiceRecoveryError(
                        RecoveryErrorCode.UNRESOLVED_IN_FLIGHT_EFFECT,
                        f"cannot recover {plugin_id!r}: receipt {settled.receipt_id!r} remains {settled.outcome.value}",
                        receipt_id=settled.receipt_id,
                    )
        return self.restore_provider(plugin_id)

    def _start_entry(self, entry: _PluginEntry, plan: ResolutionPlan) -> None:
        plugin_id = entry.spec.plugin_id
        if entry.approval_revoked:
            raise ServiceLifecycleError(f"approval changed for {plugin_id!r}")
        consumer_bindings = {
            b.interface_name: b for b in plan.bindings if b.consumer_id == plugin_id
        }
        resolved_services: dict[str, object] = {}
        for interface_name, binding in consumer_bindings.items():
            provider_entry = self._entries[binding.provider_id]
            if provider_entry.state is not ServiceLifecycleState.ACTIVE:
                raise ServiceLifecycleError(
                    f"provider {binding.provider_id!r} must be active before starting {plugin_id!r}"
                )
            resolved_services[interface_name] = provider_entry.instance

        entry.state = ServiceLifecycleState.STARTING
        receipt = self.begin_effect(plugin_id, "service.start", revision=entry.spec.revision)
        ctx = self._build_context(entry, consumer_bindings, resolved_services)

        if entry.hooks.on_start is None:
            instance: object = {"plugin_id": plugin_id, "revision": entry.spec.revision}
        else:
            future = self._executor.submit(entry.hooks.on_start, ctx)
            try:
                instance = future.result(timeout=entry.spec.startup_timeout_s)
            except (FutureTimeoutError, TimeoutError) as exc:
                detail = f"startup exceeded {entry.spec.startup_timeout_s}s timeout"
                entry.state = ServiceLifecycleState.TIMED_OUT
                self._set_effect_outcome(receipt.receipt_id, EffectOutcome.IN_DOUBT, detail=detail)
                raise self._record_fault(
                    entry, FaultKind.STARTUP_TIMEOUT, detail, receipt.receipt_id, in_doubt=True
                ) from exc
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                entry.state = ServiceLifecycleState.FAILED
                self._dispose_entry_resources(entry, provider_filter=None)
                self._set_effect_outcome(receipt.receipt_id, EffectOutcome.FAILED, detail=detail)
                raise self._record_fault(
                    entry, FaultKind.STARTUP_FAILED, detail, receipt.receipt_id, in_doubt=False
                ) from exc

        self._set_effect_outcome(receipt.receipt_id, EffectOutcome.CONFIRMED, detail="started")
        entry.instance = instance
        entry.state = ServiceLifecycleState.ACTIVE
        entry.start_count += 1

    def _record_fault(
        self, entry: _PluginEntry, kind: FaultKind, detail: str, receipt_id: str | None, *, in_doubt: bool
    ) -> ServiceFaultError:
        fault = FaultRecord(
            kind=kind,
            plugin_id=entry.spec.plugin_id,
            revision=entry.spec.revision,
            detail=detail,
            in_doubt=in_doubt,
            receipt_id=receipt_id,
            retained_revision=self._retained_revision(entry.spec.plugin_id),
        )
        self._faults.append(fault)
        return ServiceFaultError(fault)

    def _build_context(
        self,
        entry: _PluginEntry,
        consumer_bindings: Mapping[str, ServiceBinding],
        resolved_services: Mapping[str, object],
    ) -> ServiceActivationContext:
        plugin_id = entry.spec.plugin_id

        def register_resource(
            resource_id: str,
            kind: ResourceKind,
            dispose: Callable[[], None],
            provider_id: str | None,
            interface_name: str | None,
        ) -> None:
            entry.resources.append(
                DisposableResource(resource_id, plugin_id, kind, dispose, provider_id, interface_name)
            )

        def register_subscription(
            provider_id: str, interface_name: str, dispose: Callable[[], None]
        ) -> SubscriptionRecord:
            key = (plugin_id, provider_id, interface_name)
            existing = self._subscriptions.get(key)
            if existing is not None and existing.active:
                return existing
            self._subscription_generation += 1
            sub_id = f"sub-{plugin_id}-{provider_id}-{interface_name}-g{self._subscription_generation}"
            record = SubscriptionRecord(
                sub_id, plugin_id, provider_id, interface_name, self._subscription_generation, True
            )
            self._subscriptions[key] = record

            def dispose_sub() -> None:
                current = self._subscriptions.get(key)
                if current is not None and current.subscription_id == sub_id:
                    self._subscriptions[key] = replace(current, active=False)
                dispose()

            register_resource(sub_id, ResourceKind.SUBSCRIPTION, dispose_sub, provider_id, interface_name)
            return record

        return ServiceActivationContext(
            plugin_id=plugin_id,
            revision=entry.spec.revision,
            bindings=dict(consumer_bindings),
            resolved_services=dict(resolved_services),
            _register_resource=register_resource,
            _register_subscription=register_subscription,
        )

    def _transitive_required_dependents(self, provider_id: str) -> set[str]:
        found: set[str] = set()
        queue = [provider_id]
        while queue:
            current = queue.pop(0)
            for binding in self._bindings:
                if binding.provider_id == current and binding.required and binding.consumer_id not in found:
                    found.add(binding.consumer_id)
                    queue.append(binding.consumer_id)
        return found

    def _dispose_entry_resources(
        self, entry: _PluginEntry, *, provider_filter: str | None
    ) -> list[DisposalRecord]:
        records: list[DisposalRecord] = []
        remaining: list[DisposableResource] = []
        for resource in reversed(entry.resources):
            if provider_filter is not None and resource.provider_id != provider_filter:
                remaining.append(resource)
                continue
            error_text: str | None = None
            try:
                resource.dispose()
            except Exception as exc:  # noqa: BLE001 - plugin code; the record keeps the cause
                error_text = f"{type(exc).__name__}: {exc}"
            records.append(
                DisposalRecord(
                    resource.resource_id, resource.plugin_id, resource.kind, resource.provider_id, error_text
                )
            )
        remaining.reverse()
        entry.resources = remaining
        return records

    def _mark_in_flight_in_doubt(
        self,
        plugin_ids: set[str],
        *,
        detail: str,
        exclude_receipt_ids: frozenset[str] = frozenset(),
    ) -> tuple[str, ...]:
        marked: list[str] = []
        for receipt_id, receipt in list(self._effects.items()):
            if (
                receipt_id not in exclude_receipt_ids
                and receipt.plugin_id in plugin_ids
                and receipt.outcome is EffectOutcome.IN_FLIGHT
            ):
                self._effects[receipt_id] = replace(receipt, outcome=EffectOutcome.IN_DOUBT, detail=detail)
                marked.append(receipt_id)
        return tuple(marked)

    def _set_effect_outcome(
        self, receipt_id: str, outcome: EffectOutcome, *, detail: str
    ) -> EffectReceipt:
        receipt = self.effect_receipt(receipt_id)
        updated = replace(receipt, outcome=outcome, detail=detail)
        self._effects[receipt_id] = updated
        return updated

    def _capture_valid_snapshot(self, plan: ResolutionPlan) -> None:
        self._last_valid_config = RuntimeConfigurationSnapshot(
            snapshot_id=f"cfg-{uuid.uuid4().hex[:10]}",
            specs={pid: entry.spec for pid, entry in self._entries.items()},
            plan=plan,
            active_plugins=tuple(
                pid for pid in plan.activation_order if self._entries[pid].state is ServiceLifecycleState.ACTIVE
            ),
        )

    def _retained_revision(self, plugin_id: str) -> str | None:
        if self._last_valid_config is None:
            return None
        spec = self._last_valid_config.specs.get(plugin_id)
        return None if spec is None else spec.revision

    def _require_entry(self, plugin_id: str) -> _PluginEntry:
        entry = self._entries.get(plugin_id)
        if entry is None:
            raise ServiceRecoveryError(RecoveryErrorCode.UNKNOWN_PLUGIN, f"unknown plugin {plugin_id!r}")
        return entry
