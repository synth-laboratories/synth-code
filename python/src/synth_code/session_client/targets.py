"""Unified target resolution for Core, named run roles, delegated nodes, and companion hosts (SUB-618)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..edition import Edition, SubagentsPack, side_agents_available
from ..side_panel import profile_side_agents
from .errors import TargetResolutionError

__all__ = [
    "AttachmentScope",
    "BudgetBasis",
    "CompanionHostInfo",
    "ProviderReadiness",
    "ResolvedTarget",
    "TargetAction",
    "TargetKind",
    "TargetReadiness",
    "TargetRequest",
    "TargetResolutionContext",
    "normalize_role_name",
    "resolve_target",
]

_NAMED_RUN_ROLES = frozenset({"manager", "advisor", "visualizer"})
_ROLE_ALIASES: Mapping[str, str] = {"side": "advisor"}
_DEFAULT_HARNESS = "Synth Code"


class AttachmentScope(StrEnum):
    """Authority scope carried by a client attachment handle."""

    OWNER = "owner"
    VIEWER = "viewer"
    SCOPED_SOURCE = "scoped_source"
    ACP_RESTRICTED = "acp_restricted"


class TargetKind(StrEnum):
    """Kind of addressable or inspectable target inside a Synth session."""

    CORE = "core"
    RUN_ROLE = "run_role"
    DELEGATED_NODE = "delegated_node"
    COMPANION_HOST = "companion_host"


class TargetReadiness(StrEnum):
    """Explicit readiness state for a resolved target."""

    READY = "ready"
    SIGN_IN_REQUIRED = "sign_in_required"
    UNVERIFIED_MODEL = "unverified_model"
    PROVIDER_PAUSED = "provider_paused"
    UNAVAILABLE = "unavailable"
    CLOSED = "closed"


class BudgetBasis(StrEnum):
    """Explicit billing/budget basis for a resolved target."""

    SUBSCRIPTION = "subscription"
    SYNTH_CREDITS = "synth_credits"
    METERED_API = "metered_api"
    LOCAL_FREE = "local_free"
    UNKNOWN = "unknown"


class TargetAction(StrEnum):
    """Explicit actions permitted on a resolved target under the current scope and readiness."""

    SEND = "send"
    STEER = "steer"
    STOP = "stop"
    INSPECT = "inspect"
    CHANGE_OPTIONS = "change_options"
    DECIDE_APPROVAL = "decide_approval"


def _sha256_hex(value: object) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def normalize_role_name(role: str) -> str:
    """Normalize a run role name once, mapping legacy ``side`` to ``advisor``.

    Unknown role names fail explicitly with ``TargetResolutionError``.
    """
    if not isinstance(role, str) or not role.strip():
        raise TargetResolutionError("invalid_target_role", "Target role must be a non-empty string")
    cleaned = role.strip().lower()
    if cleaned == "core":
        return "core"
    canonical = _ROLE_ALIASES.get(cleaned, cleaned)
    if canonical in _NAMED_RUN_ROLES:
        return canonical
    raise TargetResolutionError(
        "unknown_target_role",
        f"Unknown run role {role!r}; expected core or one of {sorted(_NAMED_RUN_ROLES)}",
        ids={"role": role},
    )


@dataclass(frozen=True, slots=True)
class ProviderReadiness:
    """Live provider readiness independent of other providers or roles."""

    provider: str
    readiness: TargetReadiness
    reason: str | None = None
    budget_basis: BudgetBasis = BudgetBasis.UNKNOWN


@dataclass(frozen=True, slots=True)
class CompanionHostInfo:
    """Explicitly bound external companion host metadata."""

    host_id: str
    display_label: str
    available: bool
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    tier: str | None = None
    harness: str = _DEFAULT_HARNESS
    budget_basis: BudgetBasis = BudgetBasis.SYNTH_CREDITS
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class TargetRequest:
    """Typed request specifying which target to resolve."""

    kind: TargetKind
    role: str | None = None
    node_id: str | None = None
    companion_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, TargetKind):
            raise TypeError("TargetRequest.kind must be a TargetKind")
        if self.kind is TargetKind.RUN_ROLE and not (isinstance(self.role, str) and self.role.strip()):
            raise TargetResolutionError("missing_target_role", "RUN_ROLE target requires a role name")
        if self.kind is TargetKind.DELEGATED_NODE and not (
            isinstance(self.node_id, str) and self.node_id.strip()
        ):
            raise TargetResolutionError("missing_node_id", "DELEGATED_NODE target requires a node_id")
        if self.kind is TargetKind.COMPANION_HOST and not (
            isinstance(self.companion_id, str) and self.companion_id.strip()
        ):
            raise TargetResolutionError(
                "missing_companion_id", "COMPANION_HOST target requires a companion_id"
            )

    @classmethod
    def core(cls) -> TargetRequest:
        return cls(kind=TargetKind.CORE, role="core")

    @classmethod
    def run_role(cls, role: str) -> TargetRequest:
        canonical = normalize_role_name(role)
        if canonical == "core":
            return cls.core()
        return cls(kind=TargetKind.RUN_ROLE, role=canonical)

    @classmethod
    def delegated_node(cls, node_id: str) -> TargetRequest:
        return cls(kind=TargetKind.DELEGATED_NODE, node_id=node_id)

    @classmethod
    def companion_host(cls, companion_id: str) -> TargetRequest:
        return cls(kind=TargetKind.COMPANION_HOST, companion_id=companion_id)


@dataclass(frozen=True, slots=True)
class TargetResolutionContext:
    """Authoritative runtime facts used to resolve one immutable ``ResolvedTarget``."""

    run_id: str
    profile: Mapping[str, Any]
    profile_revision: str | None
    model_targets: Sequence[Mapping[str, Any]]
    nodes: Sequence[Mapping[str, Any]] = ()
    provider_readiness: Mapping[str, ProviderReadiness] = ()  # type: ignore[assignment]
    provider_pauses: Mapping[str, str] = ()  # type: ignore[assignment]
    companion_hosts: Mapping[str, CompanionHostInfo] = ()  # type: ignore[assignment]
    scope: AttachmentScope = AttachmentScope.OWNER
    edition: Edition = Edition.BETA
    active_turns_by_role: Mapping[str, str] = ()  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if not isinstance(self.run_id, str) or not self.run_id or "\0" in self.run_id:
            raise ValueError("TargetResolutionContext.run_id must be a non-empty string")
        if not isinstance(self.profile, Mapping):
            raise TypeError("TargetResolutionContext.profile must be a Mapping")
        if not isinstance(self.scope, AttachmentScope):
            raise TypeError("TargetResolutionContext.scope must be an AttachmentScope")
        if not isinstance(self.edition, Edition):
            raise TypeError("TargetResolutionContext.edition must be an Edition")


@dataclass(frozen=True, slots=True)
class ResolvedTarget:
    """Immutable resolved target bound to draft, label, send action, and receipt."""

    run_id: str
    kind: TargetKind
    canonical_role: str
    wire_target: str
    target_revision: str
    provider: str | None
    model: str | None
    effort: str | None
    tier: str | None
    harness: str
    readiness: TargetReadiness
    readiness_reason: str | None
    budget_basis: BudgetBasis
    allowed_actions: frozenset[TargetAction]
    parent_id: str | None = None
    display_label: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "kind": self.kind.value,
            "canonical_role": self.canonical_role,
            "wire_target": self.wire_target,
            "target_revision": self.target_revision,
            "provider": self.provider,
            "model": self.model,
            "effort": self.effort,
            "tier": self.tier,
            "harness": self.harness,
            "readiness": self.readiness.value,
            "readiness_reason": self.readiness_reason,
            "budget_basis": self.budget_basis.value,
            "allowed_actions": sorted(action.value for action in self.allowed_actions),
            "parent_id": self.parent_id,
            "display_label": self.display_label,
        }


def _infer_budget_basis(provider: str | None, explicit: ProviderReadiness | None) -> BudgetBasis:
    if explicit is not None and explicit.budget_basis is not BudgetBasis.UNKNOWN:
        return explicit.budget_basis
    if not provider:
        return BudgetBasis.UNKNOWN
    if provider == "chatgpt-subscription" or provider.endswith("-subscription"):
        return BudgetBasis.SUBSCRIPTION
    if provider in {"inkling", "synth", "synth-credits"} or provider.startswith(("synth-", "inkling-")):
        return BudgetBasis.SYNTH_CREDITS
    if provider in {"openai", "anthropic", "google", "openrouter"}:
        return BudgetBasis.METERED_API
    if provider in {"local", "ollama"}:
        return BudgetBasis.LOCAL_FREE
    return BudgetBasis.UNKNOWN


def _index_model_targets(
    model_targets: Sequence[Mapping[str, Any]],
) -> dict[str, tuple[str, Mapping[str, Any]]]:
    indexed: dict[str, tuple[str, Mapping[str, Any]]] = {}
    for entry in model_targets:
        raw_role = entry.get("role")
        if not isinstance(raw_role, str) or not raw_role.strip():
            continue
        cleaned = raw_role.strip().lower()
        if cleaned == "core":
            canonical = "core"
        elif cleaned in _ROLE_ALIASES or cleaned in _NAMED_RUN_ROLES:
            canonical = _ROLE_ALIASES.get(cleaned, cleaned)
        else:
            continue
        if canonical not in indexed or cleaned == canonical:
            indexed[canonical] = (cleaned, entry)
    return indexed


def _compute_target_revision(
    *,
    run_id: str,
    kind: TargetKind,
    canonical_role: str,
    wire_target: str,
    profile_revision: str | None,
    provider: str | None,
    model: str | None,
    effort: str | None,
    tier: str | None,
    harness: str,
    readiness: TargetReadiness,
    budget_basis: BudgetBasis,
    allowed_actions: frozenset[TargetAction],
    parent_id: str | None,
) -> str:
    return _sha256_hex(
        {
            "run_id": run_id,
            "kind": kind.value,
            "canonical_role": canonical_role,
            "wire_target": wire_target,
            "profile_revision": profile_revision,
            "provider": provider,
            "model": model,
            "effort": effort,
            "tier": tier,
            "harness": harness,
            "readiness": readiness.value,
            "budget_basis": budget_basis.value,
            "allowed_actions": sorted(action.value for action in allowed_actions),
            "parent_id": parent_id,
        }
    )[:24]


def _evaluate_provider_readiness(
    provider: str | None,
    model: str | None,
    target_entry: Mapping[str, Any] | None,
    context: TargetResolutionContext,
) -> tuple[TargetReadiness, str | None, BudgetBasis]:
    pr_map = context.provider_readiness if isinstance(context.provider_readiness, Mapping) else {}
    pauses = context.provider_pauses if isinstance(context.provider_pauses, Mapping) else {}
    provider_info = pr_map.get(provider) if provider else None
    budget_basis = _infer_budget_basis(provider, provider_info)

    if not provider or not model:
        return TargetReadiness.UNVERIFIED_MODEL, "No verified provider/model binding for target", budget_basis
    if target_entry is not None:
        supported = target_entry.get("supported_model_ids")
        if isinstance(supported, Sequence) and not isinstance(supported, (str, bytes)):
            if model not in supported:
                return (
                    TargetReadiness.UNVERIFIED_MODEL,
                    f"Model {model!r} is not in supported_model_ids for provider {provider!r}",
                    budget_basis,
                )
    if provider in pauses:
        return TargetReadiness.PROVIDER_PAUSED, f"Provider {provider} paused: {pauses[provider]}", budget_basis
    if provider_info is not None and provider_info.readiness is not TargetReadiness.READY:
        return provider_info.readiness, provider_info.reason, budget_basis
    return TargetReadiness.READY, None, budget_basis


def _enabled_side_roles(context: TargetResolutionContext) -> set[str]:
    if not side_agents_available(context.edition, SubagentsPack.of(context.profile)):
        return set()
    enabled: set[str] = set()
    for name in profile_side_agents(context.profile):
        canonical = _ROLE_ALIASES.get(name, name)
        if canonical in _NAMED_RUN_ROLES:
            enabled.add(canonical)
    if context.profile.get("side"):
        enabled.add("advisor")
    return enabled


def _role_actions(
    *,
    scope: AttachmentScope,
    readiness: TargetReadiness,
    is_core: bool,
    has_active_turn: bool,
) -> frozenset[TargetAction]:
    actions: set[TargetAction] = {TargetAction.INSPECT}
    if scope is AttachmentScope.OWNER:
        actions.add(TargetAction.CHANGE_OPTIONS)
        if is_core:
            actions.add(TargetAction.DECIDE_APPROVAL)
        if readiness is TargetReadiness.READY:
            actions.add(TargetAction.SEND)
            if has_active_turn:
                actions.add(TargetAction.STEER)
        if has_active_turn:
            actions.add(TargetAction.STOP)
    elif scope is AttachmentScope.ACP_RESTRICTED:
        if is_core and readiness is TargetReadiness.READY:
            actions.add(TargetAction.SEND)
        if is_core and has_active_turn:
            actions.add(TargetAction.STOP)
    return frozenset(actions)


def _resolve_role_target(
    *,
    kind: TargetKind,
    canonical: str,
    wire_role: str,
    entry: Mapping[str, Any],
    fallback_provider: str | None,
    is_core: bool,
    context: TargetResolutionContext,
    active_by_role: Mapping[str, str],
) -> ResolvedTarget:
    provider = entry.get("provider") or fallback_provider
    model = entry.get("model")
    effort = entry.get("effort")
    tier = entry.get("service_tier")
    harness = entry.get("harness") or _DEFAULT_HARNESS
    readiness, reason, budget = _evaluate_provider_readiness(provider, model, entry or None, context)
    has_active = canonical in active_by_role or wire_role in active_by_role
    actions = _role_actions(
        scope=context.scope,
        readiness=readiness,
        is_core=is_core,
        has_active_turn=has_active,
    )
    revision = _compute_target_revision(
        run_id=context.run_id,
        kind=kind,
        canonical_role=canonical,
        wire_target=wire_role,
        profile_revision=context.profile_revision,
        provider=provider,
        model=model,
        effort=effort,
        tier=tier,
        harness=harness,
        readiness=readiness,
        budget_basis=budget,
        allowed_actions=actions,
        parent_id=None,
    )
    return ResolvedTarget(
        run_id=context.run_id,
        kind=kind,
        canonical_role=canonical,
        wire_target=wire_role,
        target_revision=revision,
        provider=provider,
        model=model,
        effort=effort,
        tier=tier,
        harness=harness,
        readiness=readiness,
        readiness_reason=reason,
        budget_basis=budget,
        allowed_actions=actions,
        parent_id=None,
        display_label="Core" if is_core else canonical.capitalize(),
    )


def _resolve_delegated_node(
    node_id: str,
    context: TargetResolutionContext,
    active_by_role: Mapping[str, str],
) -> ResolvedTarget:
    node = next(
        (row for row in context.nodes if isinstance(row, Mapping) and row.get("id") == node_id),
        None,
    )
    if node is None:
        raise TargetResolutionError(
            "delegated_node_not_found",
            f"Delegated node {node_id!r} was not found in run {context.run_id!r}",
            ids={"run_id": context.run_id, "node_id": node_id},
        )
    node_run = node.get("run_id") or node.get("run")
    if isinstance(node_run, str) and node_run != context.run_id:
        raise TargetResolutionError(
            "independent_run_not_child",
            f"Node {node_id!r} belongs to independent run {node_run!r}, not {context.run_id!r}",
            ids={"run_id": context.run_id, "node_id": node_id, "node_run_id": node_run},
        )
    node_state = str(node.get("state") or "").lower()
    provider = node.get("provider")
    model = node.get("model")
    effort = node.get("effort")
    tier = node.get("service_tier")
    harness = node.get("harness") or _DEFAULT_HARNESS
    parent_id = node.get("parent") if isinstance(node.get("parent"), str) else "core"
    pr_map = context.provider_readiness if isinstance(context.provider_readiness, Mapping) else {}
    budget = _infer_budget_basis(provider, pr_map.get(provider) if provider else None)
    if node_state in {"closed", "done", "completed", "cancelled", "failed"}:
        readiness, reason = TargetReadiness.CLOSED, f"Delegated node state is {node_state}"
    else:
        readiness, reason = TargetReadiness.READY, None
    actions: set[TargetAction] = {TargetAction.INSPECT}
    if context.scope is AttachmentScope.OWNER and readiness is TargetReadiness.READY:
        if node_id in active_by_role or node_state in {"running", "queued"}:
            actions.add(TargetAction.STOP)
    frozen_actions = frozenset(actions)
    revision = _compute_target_revision(
        run_id=context.run_id,
        kind=TargetKind.DELEGATED_NODE,
        canonical_role=node_id,
        wire_target=node_id,
        profile_revision=context.profile_revision,
        provider=provider,
        model=model,
        effort=effort,
        tier=tier,
        harness=harness,
        readiness=readiness,
        budget_basis=budget,
        allowed_actions=frozen_actions,
        parent_id=parent_id,
    )
    return ResolvedTarget(
        run_id=context.run_id,
        kind=TargetKind.DELEGATED_NODE,
        canonical_role=node_id,
        wire_target=node_id,
        target_revision=revision,
        provider=provider,
        model=model,
        effort=effort,
        tier=tier,
        harness=harness,
        readiness=readiness,
        readiness_reason=reason,
        budget_basis=budget,
        allowed_actions=frozen_actions,
        parent_id=parent_id,
        display_label=str(node.get("display_name") or node.get("name") or node_id),
    )


def _resolve_companion_host(companion_id: str, context: TargetResolutionContext) -> ResolvedTarget:
    companions = context.companion_hosts if isinstance(context.companion_hosts, Mapping) else {}
    host = companions.get(companion_id)
    if host is None:
        raise TargetResolutionError(
            "companion_host_unavailable",
            f"Companion host {companion_id!r} is not bound",
            ids={"run_id": context.run_id, "companion_id": companion_id},
        )
    if not host.available:
        readiness = TargetReadiness.UNAVAILABLE
        reason = host.reason or f"Companion host {host.host_id!r} is unavailable"
    else:
        readiness, reason = TargetReadiness.READY, None
    actions: set[TargetAction] = {TargetAction.INSPECT}
    if context.scope is AttachmentScope.OWNER and readiness is TargetReadiness.READY:
        actions.add(TargetAction.SEND)
    frozen_actions = frozenset(actions)
    revision = _compute_target_revision(
        run_id=context.run_id,
        kind=TargetKind.COMPANION_HOST,
        canonical_role=host.host_id,
        wire_target=host.host_id,
        profile_revision=context.profile_revision,
        provider=host.provider,
        model=host.model,
        effort=host.effort,
        tier=host.tier,
        harness=host.harness,
        readiness=readiness,
        budget_basis=host.budget_basis,
        allowed_actions=frozen_actions,
        parent_id=None,
    )
    return ResolvedTarget(
        run_id=context.run_id,
        kind=TargetKind.COMPANION_HOST,
        canonical_role=host.host_id,
        wire_target=host.host_id,
        target_revision=revision,
        provider=host.provider,
        model=host.model,
        effort=host.effort,
        tier=host.tier,
        harness=host.harness,
        readiness=readiness,
        readiness_reason=reason,
        budget_basis=host.budget_basis,
        allowed_actions=frozen_actions,
        parent_id=None,
        display_label=host.display_label,
    )


def resolve_target(request: TargetRequest, context: TargetResolutionContext) -> ResolvedTarget:
    """Resolve Core, a named run role, a delegated child node, or a companion host.

    Normalizes legacy ``side`` -> ``advisor`` once. Never silently falls back from a
    native run role to a standalone companion host or unverified provider.
    """
    if not isinstance(request, TargetRequest):
        raise TypeError("request must be a TargetRequest")
    if not isinstance(context, TargetResolutionContext):
        raise TypeError("context must be a TargetResolutionContext")

    indexed = _index_model_targets(context.model_targets)
    active_by_role = (
        context.active_turns_by_role if isinstance(context.active_turns_by_role, Mapping) else {}
    )
    if request.kind is TargetKind.CORE:
        wire_role, entry = indexed.get("core", ("core", {}))
        return _resolve_role_target(
            kind=TargetKind.CORE,
            canonical="core",
            wire_role=wire_role,
            entry=entry,
            fallback_provider=context.profile.get("core"),
            is_core=True,
            context=context,
            active_by_role=active_by_role,
        )
    if request.kind is TargetKind.RUN_ROLE:
        assert request.role is not None
        canonical = normalize_role_name(request.role)
        if canonical not in _enabled_side_roles(context):
            raise TargetResolutionError(
                "target_role_unavailable",
                f"Run role {canonical!r} is not enabled for run {context.run_id!r}",
                ids={"run_id": context.run_id, "role": canonical},
            )
        wire_role, entry = indexed.get(canonical, (canonical, {}))
        if canonical == "advisor" and "advisor" not in indexed and context.profile.get("side"):
            wire_role = "side"
        return _resolve_role_target(
            kind=TargetKind.RUN_ROLE,
            canonical=canonical,
            wire_role=wire_role,
            entry=entry,
            fallback_provider=context.profile.get("side"),
            is_core=False,
            context=context,
            active_by_role=active_by_role,
        )
    if request.kind is TargetKind.DELEGATED_NODE:
        assert request.node_id is not None
        return _resolve_delegated_node(request.node_id, context, active_by_role)
    assert request.companion_id is not None
    return _resolve_companion_host(request.companion_id, context)
