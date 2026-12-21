"""Unified declarative role definition schema for Core, side agents, and subagents (SUB-596)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ._schema_types import (
    COMPUTE_SUBMIT_TOOLS,
    DEFAULT_HARNESS,
    DEFAULT_SERVICE_TIER,
    POLICY_EDIT_TOOLS,
    ROLE_DEFINITION_SCHEMA_VERSION,
    ROLE_ID_RE,
    VALID_EFFORTS,
    VALID_TIERS,
    DrawerGroup,
    DrawerPlacement,
    LifecycleKind,
    RoleConflictError,
    RoleDefinitionError,
    RoleErrorCode,
    RoleNotFoundError,
    RoleOrigin,
    WakeKind,
    drawer_placement_for_group,
    drawer_shortcut_for_group,
    reject_unknown_keys,
    require_bool,
    require_non_empty_str,
    require_non_negative_int,
    validate_identifier_tuple,
)

__all__ = (
    "COMPUTE_SUBMIT_TOOLS",
    "DEFAULT_HARNESS",
    "DEFAULT_SERVICE_TIER",
    "POLICY_EDIT_TOOLS",
    "ROLE_DEFINITION_SCHEMA_VERSION",
    "DelegationLimits",
    "DrawerGroup",
    "DrawerPlacement",
    "LifecycleKind",
    "RoleConflictError",
    "RoleDefinition",
    "RoleDefinitionError",
    "RoleErrorCode",
    "RoleLifecyclePolicy",
    "RoleModelSettings",
    "RoleNotFoundError",
    "RoleOrigin",
    "WakeCondition",
    "WakeKind",
    "drawer_placement_for_group",
    "drawer_shortcut_for_group",
)

_ROLE_FIELDS: frozenset[str] = frozenset(
    {
        "schema_version",
        "role_id",
        "display_name",
        "drawer_group",
        "purpose",
        "context_sources",
        "context_budget_tokens",
        "skills",
        "wake_conditions",
        "allowed_tools",
        "denied_tools",
        "message_targets",
        "model_settings",
        "delegation_limits",
        "lifecycle",
        "allow_direct_message",
        "allow_cancel",
        "allow_resume",
        "origin",
    }
)
_WAKE_FIELDS: frozenset[str] = frozenset(
    {"kind", "trigger", "cadence_seconds", "filter_fields", "skip_when_unchanged", "cooldown_seconds"}
)
_MODEL_SETTINGS_FIELDS: frozenset[str] = frozenset(
    {"provider", "model", "effort", "service_tier", "harness", "allow_model_override"}
)
_DELEGATION_FIELDS: frozenset[str] = frozenset(
    {"can_delegate", "max_children", "max_depth", "max_concurrent_children", "allowed_child_roles"}
)
_LIFECYCLE_FIELDS: frozenset[str] = frozenset(
    {
        "kind",
        "auto_start",
        "workspace_write",
        "allow_compute_submit",
        "allow_policy_edit",
        "max_turns",
        "idle_timeout_seconds",
        "reattach_on_reconnect",
    }
)


@dataclass(frozen=True, slots=True)
class WakeCondition:
    """Declarative wake rule specifying when the runtime may wake a role."""

    kind: WakeKind
    trigger: str
    cadence_seconds: int | None = None
    filter_fields: tuple[str, ...] = ()
    skip_when_unchanged: bool = False
    cooldown_seconds: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.kind, WakeKind):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"wake_condition.kind must be WakeKind, got {self.kind!r}",
                field_name="wake_conditions",
            )
        object.__setattr__(
            self, "trigger", require_non_empty_str(self.trigger, "wake_condition.trigger")
        )
        require_bool(self.skip_when_unchanged, "wake_condition.skip_when_unchanged")
        require_non_negative_int(self.cooldown_seconds, "wake_condition.cooldown_seconds")
        object.__setattr__(
            self,
            "filter_fields",
            validate_identifier_tuple(self.filter_fields, "wake_condition.filter_fields"),
        )
        if self.kind is WakeKind.CADENCE:
            if type(self.cadence_seconds) is not int or self.cadence_seconds <= 0:
                raise RoleDefinitionError(
                    RoleErrorCode.INVALID_FIELD,
                    "cadence wake condition requires positive integer cadence_seconds",
                    field_name="wake_conditions",
                )
        elif self.cadence_seconds is not None:
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                "cadence_seconds is only valid when wake kind is cadence",
                field_name="wake_conditions",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "trigger": self.trigger,
            "cadence_seconds": self.cadence_seconds,
            "filter_fields": list(self.filter_fields),
            "skip_when_unchanged": self.skip_when_unchanged,
            "cooldown_seconds": self.cooldown_seconds,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any], *, role_id: str | None = None) -> WakeCondition:
        if not isinstance(payload, Mapping):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                "wake_condition must be a mapping",
                role_id=role_id,
                field_name="wake_conditions",
            )
        reject_unknown_keys(payload, _WAKE_FIELDS, role_id=role_id, context="wake_condition")
        raw_kind = payload.get("kind")
        try:
            kind = WakeKind(raw_kind)
        except ValueError as exc:
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Unknown wake_condition.kind {raw_kind!r}",
                role_id=role_id,
                field_name="wake_conditions",
            ) from exc
        return cls(
            kind=kind,
            trigger=payload.get("trigger", ""),
            cadence_seconds=payload.get("cadence_seconds"),
            filter_fields=tuple(payload.get("filter_fields", ())),
            skip_when_unchanged=payload.get("skip_when_unchanged", False),
            cooldown_seconds=payload.get("cooldown_seconds", 0),
        )


@dataclass(frozen=True, slots=True)
class RoleModelSettings:
    """Declarative model, effort, tier, and harness defaults for a role."""

    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    service_tier: str = DEFAULT_SERVICE_TIER
    harness: str = DEFAULT_HARNESS
    allow_model_override: bool = True

    def __post_init__(self) -> None:
        if self.provider is not None:
            object.__setattr__(
                self, "provider", require_non_empty_str(self.provider, "model_settings.provider")
            )
        if self.model is not None:
            object.__setattr__(
                self, "model", require_non_empty_str(self.model, "model_settings.model")
            )
        if self.effort is not None:
            effort = require_non_empty_str(self.effort, "model_settings.effort").lower()
            if effort not in VALID_EFFORTS:
                raise RoleDefinitionError(
                    RoleErrorCode.INVALID_FIELD,
                    f"Unsupported model_settings.effort {self.effort!r}",
                    field_name="model_settings.effort",
                )
            object.__setattr__(self, "effort", effort)
        tier = require_non_empty_str(self.service_tier, "model_settings.service_tier").lower()
        if tier not in VALID_TIERS:
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Unsupported model_settings.service_tier {self.service_tier!r}",
                field_name="model_settings.service_tier",
            )
        object.__setattr__(self, "service_tier", tier)
        object.__setattr__(
            self, "harness", require_non_empty_str(self.harness, "model_settings.harness")
        )
        require_bool(self.allow_model_override, "model_settings.allow_model_override")

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "effort": self.effort,
            "service_tier": self.service_tier,
            "harness": self.harness,
            "allow_model_override": self.allow_model_override,
        }

    @classmethod
    def from_dict(
        cls, payload: Mapping[str, Any], *, role_id: str | None = None
    ) -> RoleModelSettings:
        if not isinstance(payload, Mapping):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                "model_settings must be a mapping",
                role_id=role_id,
                field_name="model_settings",
            )
        reject_unknown_keys(
            payload, _MODEL_SETTINGS_FIELDS, role_id=role_id, context="model_settings"
        )
        return cls(
            provider=payload.get("provider"),
            model=payload.get("model"),
            effort=payload.get("effort"),
            service_tier=payload.get("service_tier", DEFAULT_SERVICE_TIER),
            harness=payload.get("harness", DEFAULT_HARNESS),
            allow_model_override=payload.get("allow_model_override", True),
        )


@dataclass(frozen=True, slots=True)
class DelegationLimits:
    """Bounds on whether and how deeply a role can spawn delegated subagents."""

    can_delegate: bool = False
    max_children: int = 0
    max_depth: int = 0
    max_concurrent_children: int = 0
    allowed_child_roles: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        require_bool(self.can_delegate, "delegation_limits.can_delegate")
        require_non_negative_int(self.max_children, "delegation_limits.max_children")
        require_non_negative_int(self.max_depth, "delegation_limits.max_depth")
        require_non_negative_int(
            self.max_concurrent_children, "delegation_limits.max_concurrent_children"
        )
        object.__setattr__(
            self,
            "allowed_child_roles",
            validate_identifier_tuple(
                self.allowed_child_roles, "delegation_limits.allowed_child_roles"
            ),
        )
        if not self.can_delegate:
            if self.max_children or self.max_depth or self.max_concurrent_children:
                raise RoleDefinitionError(
                    RoleErrorCode.INVALID_DELEGATION_LIMITS,
                    "can_delegate=False requires zero child/depth/concurrency limits",
                    field_name="delegation_limits",
                )
        elif (
            self.max_children <= 0
            or self.max_depth <= 0
            or self.max_concurrent_children <= 0
            or self.max_concurrent_children > self.max_children
        ):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_DELEGATION_LIMITS,
                "can_delegate=True requires positive depth/children and concurrent <= max_children",
                field_name="delegation_limits",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "can_delegate": self.can_delegate,
            "max_children": self.max_children,
            "max_depth": self.max_depth,
            "max_concurrent_children": self.max_concurrent_children,
            "allowed_child_roles": list(self.allowed_child_roles),
        }

    @classmethod
    def from_dict(
        cls, payload: Mapping[str, Any], *, role_id: str | None = None
    ) -> DelegationLimits:
        if not isinstance(payload, Mapping):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                "delegation_limits must be a mapping",
                role_id=role_id,
                field_name="delegation_limits",
            )
        reject_unknown_keys(
            payload, _DELEGATION_FIELDS, role_id=role_id, context="delegation_limits"
        )
        return cls(
            can_delegate=payload.get("can_delegate", False),
            max_children=payload.get("max_children", 0),
            max_depth=payload.get("max_depth", 0),
            max_concurrent_children=payload.get("max_concurrent_children", 0),
            allowed_child_roles=tuple(payload.get("allowed_child_roles", ())),
        )


@dataclass(frozen=True, slots=True)
class RoleLifecyclePolicy:
    """Declarative lifecycle and authority ceiling for a role."""

    kind: LifecycleKind
    auto_start: bool = False
    workspace_write: bool = False
    allow_compute_submit: bool = False
    allow_policy_edit: bool = False
    max_turns: int | None = None
    idle_timeout_seconds: int | None = None
    reattach_on_reconnect: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.kind, LifecycleKind):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"lifecycle.kind must be LifecycleKind, got {self.kind!r}",
                field_name="lifecycle.kind",
            )
        for name in (
            "auto_start",
            "workspace_write",
            "allow_compute_submit",
            "allow_policy_edit",
            "reattach_on_reconnect",
        ):
            require_bool(getattr(self, name), f"lifecycle.{name}")
        if self.max_turns is not None and (type(self.max_turns) is not int or self.max_turns <= 0):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                "lifecycle.max_turns must be a positive integer or None",
                field_name="lifecycle.max_turns",
            )
        if self.idle_timeout_seconds is not None and (
            type(self.idle_timeout_seconds) is not int or self.idle_timeout_seconds <= 0
        ):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                "lifecycle.idle_timeout_seconds must be a positive integer or None",
                field_name="lifecycle.idle_timeout_seconds",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "auto_start": self.auto_start,
            "workspace_write": self.workspace_write,
            "allow_compute_submit": self.allow_compute_submit,
            "allow_policy_edit": self.allow_policy_edit,
            "max_turns": self.max_turns,
            "idle_timeout_seconds": self.idle_timeout_seconds,
            "reattach_on_reconnect": self.reattach_on_reconnect,
        }

    @classmethod
    def from_dict(
        cls, payload: Mapping[str, Any], *, role_id: str | None = None
    ) -> RoleLifecyclePolicy:
        if not isinstance(payload, Mapping):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                "lifecycle must be a mapping",
                role_id=role_id,
                field_name="lifecycle",
            )
        reject_unknown_keys(payload, _LIFECYCLE_FIELDS, role_id=role_id, context="lifecycle")
        raw_kind = payload.get("kind")
        try:
            kind = LifecycleKind(raw_kind)
        except ValueError as exc:
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Unknown lifecycle.kind {raw_kind!r}",
                role_id=role_id,
                field_name="lifecycle.kind",
            ) from exc
        return cls(
            kind=kind,
            auto_start=payload.get("auto_start", False),
            workspace_write=payload.get("workspace_write", False),
            allow_compute_submit=payload.get("allow_compute_submit", False),
            allow_policy_edit=payload.get("allow_policy_edit", False),
            max_turns=payload.get("max_turns"),
            idle_timeout_seconds=payload.get("idle_timeout_seconds"),
            reattach_on_reconnect=payload.get("reattach_on_reconnect", True),
        )


@dataclass(frozen=True, slots=True)
class RoleDefinition:
    """Single unified declarative role contract for Core, side agents, and subagents."""

    role_id: str
    display_name: str
    drawer_group: DrawerGroup
    purpose: str
    context_sources: tuple[str, ...]
    context_budget_tokens: int
    skills: tuple[str, ...]
    wake_conditions: tuple[WakeCondition, ...]
    allowed_tools: tuple[str, ...]
    denied_tools: tuple[str, ...]
    message_targets: tuple[str, ...]
    model_settings: RoleModelSettings
    delegation_limits: DelegationLimits
    lifecycle: RoleLifecyclePolicy
    allow_direct_message: bool
    allow_cancel: bool
    allow_resume: bool
    origin: RoleOrigin = RoleOrigin.USER
    schema_version: str = field(default=ROLE_DEFINITION_SCHEMA_VERSION)

    def __post_init__(self) -> None:
        if self.schema_version != ROLE_DEFINITION_SCHEMA_VERSION:
            raise RoleDefinitionError(
                RoleErrorCode.SCHEMA_VERSION_UNSUPPORTED,
                f"Unsupported schema_version {self.schema_version!r}",
                field_name="schema_version",
            )
        rid = require_non_empty_str(self.role_id, "role_id").lower()
        if ROLE_ID_RE.fullmatch(rid) is None:
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Invalid role_id {self.role_id!r}",
                role_id=self.role_id,
                field_name="role_id",
            )
        object.__setattr__(self, "role_id", rid)
        object.__setattr__(
            self, "display_name", require_non_empty_str(self.display_name, "display_name", role_id=rid)
        )
        if not isinstance(self.drawer_group, DrawerGroup):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"drawer_group must be DrawerGroup, got {self.drawer_group!r}",
                role_id=rid,
                field_name="drawer_group",
            )
        object.__setattr__(
            self, "purpose", require_non_empty_str(self.purpose, "purpose", role_id=rid)
        )
        object.__setattr__(
            self,
            "context_sources",
            validate_identifier_tuple(self.context_sources, "context_sources", role_id=rid),
        )
        if type(self.context_budget_tokens) is not int or self.context_budget_tokens <= 0:
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                "context_budget_tokens must be a positive integer",
                role_id=rid,
                field_name="context_budget_tokens",
            )
        object.__setattr__(
            self, "skills", validate_identifier_tuple(self.skills, "skills", role_id=rid)
        )
        if isinstance(self.wake_conditions, (str, bytes)) or not isinstance(
            self.wake_conditions, Sequence
        ):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                "wake_conditions must be a sequence of WakeCondition",
                role_id=rid,
                field_name="wake_conditions",
            )
        wakes = tuple(self.wake_conditions)
        if any(not isinstance(w, WakeCondition) for w in wakes):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                "wake_conditions entries must be WakeCondition",
                role_id=rid,
                field_name="wake_conditions",
            )
        object.__setattr__(self, "wake_conditions", wakes)
        allowed = validate_identifier_tuple(self.allowed_tools, "allowed_tools", role_id=rid)
        denied = validate_identifier_tuple(self.denied_tools, "denied_tools", role_id=rid)
        overlap = sorted(set(allowed) & set(denied))
        if overlap:
            raise RoleDefinitionError(
                RoleErrorCode.CONFLICTING_TOOL_POLICY,
                f"Tool(s) in both allowed_tools and denied_tools: {', '.join(overlap)}",
                role_id=rid,
                field_name="allowed_tools",
            )
        object.__setattr__(self, "allowed_tools", allowed)
        object.__setattr__(self, "denied_tools", denied)
        object.__setattr__(
            self,
            "message_targets",
            validate_identifier_tuple(self.message_targets, "message_targets", role_id=rid),
        )
        if not isinstance(self.model_settings, RoleModelSettings):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                "model_settings must be RoleModelSettings",
                role_id=rid,
                field_name="model_settings",
            )
        if not isinstance(self.delegation_limits, DelegationLimits):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                "delegation_limits must be DelegationLimits",
                role_id=rid,
                field_name="delegation_limits",
            )
        if not isinstance(self.lifecycle, RoleLifecyclePolicy):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                "lifecycle must be RoleLifecyclePolicy",
                role_id=rid,
                field_name="lifecycle",
            )
        if not self.lifecycle.allow_policy_edit and (set(allowed) & POLICY_EDIT_TOOLS):
            bad = sorted(set(allowed) & POLICY_EDIT_TOOLS)
            raise RoleDefinitionError(
                RoleErrorCode.LIFECYCLE_TOOL_VIOLATION,
                f"Policy edit tools forbidden when allow_policy_edit=False: {', '.join(bad)}",
                role_id=rid,
                field_name="allowed_tools",
            )
        if not self.lifecycle.allow_compute_submit and (set(allowed) & COMPUTE_SUBMIT_TOOLS):
            bad = sorted(set(allowed) & COMPUTE_SUBMIT_TOOLS)
            raise RoleDefinitionError(
                RoleErrorCode.LIFECYCLE_TOOL_VIOLATION,
                f"Compute tools forbidden when allow_compute_submit=False: {', '.join(bad)}",
                role_id=rid,
                field_name="allowed_tools",
            )
        require_bool(self.allow_direct_message, "allow_direct_message", role_id=rid)
        require_bool(self.allow_cancel, "allow_cancel", role_id=rid)
        require_bool(self.allow_resume, "allow_resume", role_id=rid)
        if not isinstance(self.origin, RoleOrigin):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"origin must be RoleOrigin, got {self.origin!r}",
                role_id=rid,
                field_name="origin",
            )

    @property
    def drawer_placement(self) -> DrawerPlacement:
        return drawer_placement_for_group(self.drawer_group)

    @property
    def drawer_shortcut(self) -> str | None:
        return drawer_shortcut_for_group(self.drawer_group)

    def content_digest(self) -> str:
        """Stable SHA-256 digest of the canonical role definition interface payload."""
        encoded = json.dumps(
            self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")
        return f"sha256:{hashlib.sha256(encoded).hexdigest()}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "role_id": self.role_id,
            "display_name": self.display_name,
            "drawer_group": self.drawer_group.value,
            "purpose": self.purpose,
            "context_sources": list(self.context_sources),
            "context_budget_tokens": self.context_budget_tokens,
            "skills": list(self.skills),
            "wake_conditions": [wake.to_dict() for wake in self.wake_conditions],
            "allowed_tools": list(self.allowed_tools),
            "denied_tools": list(self.denied_tools),
            "message_targets": list(self.message_targets),
            "model_settings": self.model_settings.to_dict(),
            "delegation_limits": self.delegation_limits.to_dict(),
            "lifecycle": self.lifecycle.to_dict(),
            "allow_direct_message": self.allow_direct_message,
            "allow_cancel": self.allow_cancel,
            "allow_resume": self.allow_resume,
            "origin": self.origin.value,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> RoleDefinition:
        if not isinstance(payload, Mapping):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD, "RoleDefinition payload must be a mapping"
            )
        raw_role_id = payload.get("role_id")
        rid_hint = raw_role_id if isinstance(raw_role_id, str) else None
        reject_unknown_keys(payload, _ROLE_FIELDS, role_id=rid_hint, context="RoleDefinition")
        required = (
            "role_id",
            "display_name",
            "drawer_group",
            "purpose",
            "context_sources",
            "context_budget_tokens",
            "skills",
            "wake_conditions",
            "allowed_tools",
            "denied_tools",
            "message_targets",
            "model_settings",
            "delegation_limits",
            "lifecycle",
            "allow_direct_message",
            "allow_cancel",
            "allow_resume",
        )
        for key in required:
            if key not in payload:
                raise RoleDefinitionError(
                    RoleErrorCode.MISSING_FIELD,
                    f"Missing required field {key!r}",
                    role_id=rid_hint,
                    field_name=key,
                )
        try:
            drawer_group = DrawerGroup(payload["drawer_group"])
        except ValueError as exc:
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Unknown drawer_group {payload['drawer_group']!r}",
                role_id=rid_hint,
                field_name="drawer_group",
            ) from exc
        raw_origin = payload.get("origin", RoleOrigin.USER.value)
        try:
            origin = RoleOrigin(raw_origin)
        except ValueError as exc:
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Unknown origin {raw_origin!r}",
                role_id=rid_hint,
                field_name="origin",
            ) from exc
        raw_wakes = payload["wake_conditions"]
        if isinstance(raw_wakes, (str, bytes)) or not isinstance(raw_wakes, Sequence):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                "wake_conditions must be a sequence",
                role_id=rid_hint,
                field_name="wake_conditions",
            )
        return cls(
            schema_version=payload.get("schema_version", ROLE_DEFINITION_SCHEMA_VERSION),
            role_id=payload["role_id"],
            display_name=payload["display_name"],
            drawer_group=drawer_group,
            purpose=payload["purpose"],
            context_sources=tuple(payload["context_sources"]),
            context_budget_tokens=payload["context_budget_tokens"],
            skills=tuple(payload["skills"]),
            wake_conditions=tuple(
                WakeCondition.from_dict(item, role_id=rid_hint) for item in raw_wakes
            ),
            allowed_tools=tuple(payload["allowed_tools"]),
            denied_tools=tuple(payload["denied_tools"]),
            message_targets=tuple(payload["message_targets"]),
            model_settings=RoleModelSettings.from_dict(
                payload["model_settings"], role_id=rid_hint
            ),
            delegation_limits=DelegationLimits.from_dict(
                payload["delegation_limits"], role_id=rid_hint
            ),
            lifecycle=RoleLifecyclePolicy.from_dict(payload["lifecycle"], role_id=rid_hint),
            allow_direct_message=payload["allow_direct_message"],
            allow_cancel=payload["allow_cancel"],
            allow_resume=payload["allow_resume"],
            origin=origin,
        )
