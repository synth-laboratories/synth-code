"""Declarative role definition loader, SDK adapter, and deterministic registry (SUB-596)."""

from __future__ import annotations

import json
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..plugin_sdk.contracts import AgentRoleContract
from .builtin_roles import builtin_role_definitions, statistician_role_template
from .schema import (
    DEFAULT_HARNESS,
    DEFAULT_SERVICE_TIER,
    DelegationLimits,
    DrawerGroup,
    LifecycleKind,
    RoleConflictError,
    RoleDefinition,
    RoleDefinitionError,
    RoleErrorCode,
    RoleLifecyclePolicy,
    RoleModelSettings,
    RoleNotFoundError,
    RoleOrigin,
    WakeCondition,
    WakeKind,
)

__all__ = (
    "RoleRegistry",
    "load_role_definition_file",
    "load_role_definitions_dir",
    "parse_role_definition",
    "role_definition_from_sdk_contract",
)

_SDK_DENIED_ACTION_TO_TOOLS: Mapping[str, tuple[str, ...]] = {
    "policy_edit": ("replace_file", "write_file"),
    "workspace_write": ("replace_file", "write_file"),
    "job_submit": ("workspace_evaluate", "job_submit"),
    "compute_submit": ("workspace_evaluate", "job_submit"),
}


def parse_role_definition(payload: Mapping[str, Any]) -> RoleDefinition:
    """Parse and strictly validate a declarative role definition mapping."""
    return RoleDefinition.from_dict(payload)


def load_role_definition_file(
    path: str | Path, *, origin: RoleOrigin | None = None
) -> RoleDefinition:
    """Load one role definition from a TOML or JSON file without executing code."""
    file_path = Path(path)
    if not file_path.is_file():
        raise RoleDefinitionError(
            RoleErrorCode.INVALID_FIELD,
            f"Role definition file does not exist: {file_path}",
            field_name="path",
        )
    suffix = file_path.suffix.lower()
    raw_bytes = file_path.read_bytes()
    if suffix == ".toml":
        try:
            data = tomllib.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Failed to parse TOML role definition {file_path}: {exc}",
                field_name="path",
            ) from exc
    elif suffix == ".json":
        try:
            data = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Failed to parse JSON role definition {file_path}: {exc}",
                field_name="path",
            ) from exc
    else:
        raise RoleDefinitionError(
            RoleErrorCode.INVALID_FIELD,
            f"Unsupported role definition extension {suffix!r}; expected .toml or .json",
            field_name="path",
        )
    if not isinstance(data, Mapping):
        raise RoleDefinitionError(
            RoleErrorCode.INVALID_FIELD,
            f"Role definition file {file_path} must decode to a top-level mapping",
            field_name="path",
        )
    definition = parse_role_definition(data)
    if origin is not None and definition.origin is not origin:
        definition = replace(definition, origin=origin)
    return definition


def load_role_definitions_dir(
    directory: str | Path, *, origin: RoleOrigin = RoleOrigin.PROJECT
) -> tuple[RoleDefinition, ...]:
    """Deterministically load all ``.toml`` and ``.json`` role files from one directory."""
    root = Path(directory)
    if not root.is_dir():
        raise RoleDefinitionError(
            RoleErrorCode.INVALID_FIELD,
            f"Role definitions directory does not exist: {root}",
            field_name="directory",
        )
    loaded: list[RoleDefinition] = []
    seen_ids: set[str] = set()
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.is_file() or entry.suffix.lower() not in {".toml", ".json"}:
            continue
        role = load_role_definition_file(entry, origin=origin)
        if role.role_id in seen_ids:
            raise RoleConflictError(role.role_id)
        seen_ids.add(role.role_id)
        loaded.append(role)
    return tuple(loaded)


def role_definition_from_sdk_contract(
    contract: AgentRoleContract,
    *,
    drawer_group: DrawerGroup = DrawerGroup.SIDE_AGENT,
    allow_direct_message: bool = True,
    allow_cancel: bool = True,
    allow_resume: bool = True,
    origin: RoleOrigin = RoleOrigin.PLUGIN,
) -> RoleDefinition:
    """Convert a public Plugin SDK ``AgentRoleContract`` into a ``RoleDefinition``."""
    if not isinstance(contract, AgentRoleContract):
        raise RoleDefinitionError(
            RoleErrorCode.INVALID_FIELD,
            f"Expected AgentRoleContract, got {type(contract).__name__}",
            field_name="contract",
        )
    denied_tools_list: list[str] = []
    for action in contract.denied_actions:
        mapped = _SDK_DENIED_ACTION_TO_TOOLS.get(action)
        if mapped is None:
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Unsupported SDK denied_action {action!r}; expected one of {sorted(_SDK_DENIED_ACTION_TO_TOOLS)}",
                role_id=contract.id,
                field_name="denied_actions",
            )
        for tool in mapped:
            if tool not in denied_tools_list:
                denied_tools_list.append(tool)

    wakes: list[WakeCondition] = []
    for raw_trigger in contract.wake_conditions:
        if raw_trigger.startswith("signal:"):
            wakes.append(WakeCondition(kind=WakeKind.SIGNAL, trigger=raw_trigger))
        else:
            wakes.append(WakeCondition(kind=WakeKind.EVENT, trigger=raw_trigger))

    delegation = (
        DelegationLimits(
            can_delegate=True,
            max_children=contract.delegation_limit,
            max_depth=1,
            max_concurrent_children=contract.delegation_limit,
        )
        if contract.delegation_limit > 0
        else DelegationLimits(can_delegate=False)
    )
    lifecycle_kind = (
        LifecycleKind.EPHEMERAL_TASK
        if drawer_group is DrawerGroup.SUBAGENT
        else LifecycleKind.PERSISTENT_SIDE
    )
    return RoleDefinition(
        role_id=contract.id,
        display_name=contract.display_name,
        drawer_group=drawer_group,
        purpose=contract.purpose,
        context_sources=contract.context_sources,
        context_budget_tokens=contract.context_budget_tokens,
        skills=contract.skills,
        wake_conditions=tuple(wakes),
        allowed_tools=contract.allowed_tools,
        denied_tools=tuple(denied_tools_list),
        message_targets=contract.message_targets,
        model_settings=RoleModelSettings(
            service_tier=DEFAULT_SERVICE_TIER,
            harness=DEFAULT_HARNESS,
            allow_model_override=True,
        ),
        delegation_limits=delegation,
        lifecycle=RoleLifecyclePolicy(
            kind=lifecycle_kind,
            auto_start=False,
            workspace_write=False,
            allow_compute_submit=False,
            allow_policy_edit=False,
            reattach_on_reconnect=True,
        ),
        allow_direct_message=allow_direct_message,
        allow_cancel=allow_cancel,
        allow_resume=allow_resume,
        origin=origin,
    )


class RoleRegistry:
    """Single authoritative in-memory registry for built-in and user/plugin role definitions."""

    def __init__(self, initial: Iterable[RoleDefinition] = ()) -> None:
        self._roles: dict[str, RoleDefinition] = {}
        for role in initial:
            self.install(role, replace=False)

    @classmethod
    def with_builtins(cls, *, include_statistician: bool = False) -> RoleRegistry:
        roles: list[RoleDefinition] = list(builtin_role_definitions())
        if include_statistician:
            roles.append(statistician_role_template())
        return cls(roles)

    def install(self, role: RoleDefinition, *, replace: bool = False) -> RoleDefinition:
        if not isinstance(role, RoleDefinition):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Expected RoleDefinition, got {type(role).__name__}",
                field_name="role",
            )
        if role.role_id == "core" and role.drawer_group is not DrawerGroup.PRIMARY:
            raise RoleDefinitionError(
                RoleErrorCode.IMMUTABLE_CORE_INVARIANT,
                "Role 'core' must remain in drawer_group='primary'",
                role_id=role.role_id,
                field_name="drawer_group",
            )
        if role.role_id in self._roles and not replace:
            raise RoleConflictError(role.role_id)
        self._roles[role.role_id] = role
        return role

    def install_from_file(
        self,
        path: str | Path,
        *,
        replace: bool = False,
        origin: RoleOrigin | None = None,
    ) -> RoleDefinition:
        role = load_role_definition_file(path, origin=origin)
        return self.install(role, replace=replace)

    def install_from_sdk_contract(
        self,
        contract: AgentRoleContract,
        *,
        drawer_group: DrawerGroup = DrawerGroup.SIDE_AGENT,
        allow_direct_message: bool = True,
        allow_cancel: bool = True,
        allow_resume: bool = True,
        replace: bool = False,
        origin: RoleOrigin = RoleOrigin.PLUGIN,
    ) -> RoleDefinition:
        role = role_definition_from_sdk_contract(
            contract,
            drawer_group=drawer_group,
            allow_direct_message=allow_direct_message,
            allow_cancel=allow_cancel,
            allow_resume=allow_resume,
            origin=origin,
        )
        return self.install(role, replace=replace)

    def remove(self, role_id: str) -> RoleDefinition:
        cleaned = role_id.strip().lower() if isinstance(role_id, str) else ""
        if cleaned == "core":
            raise RoleDefinitionError(
                RoleErrorCode.IMMUTABLE_CORE_INVARIANT,
                "Role 'core' cannot be removed from the registry",
                role_id="core",
                field_name="role_id",
            )
        role = self._roles.pop(cleaned, None)
        if role is None:
            raise RoleNotFoundError(role_id)
        return role

    def contains(self, role_id: str) -> bool:
        return isinstance(role_id, str) and role_id.strip().lower() in self._roles

    def get(self, role_id: str) -> RoleDefinition:
        """Resolve a role strictly by ID; unknown roles raise ``RoleNotFoundError``."""
        cleaned = role_id.strip().lower() if isinstance(role_id, str) else ""
        role = self._roles.get(cleaned)
        if role is None:
            raise RoleNotFoundError(str(role_id))
        return role

    def all_roles(self) -> tuple[RoleDefinition, ...]:
        return tuple(self._roles.values())

    def roles_for_drawer_group(self, group: DrawerGroup) -> tuple[RoleDefinition, ...]:
        if not isinstance(group, DrawerGroup):
            raise RoleDefinitionError(
                RoleErrorCode.INVALID_FIELD,
                f"Expected DrawerGroup, got {group!r}",
                field_name="drawer_group",
            )
        return tuple(role for role in self._roles.values() if role.drawer_group is group)

    def side_agent_roles(self) -> tuple[RoleDefinition, ...]:
        """Roles placed strictly in the F2 / right drawer."""
        return self.roles_for_drawer_group(DrawerGroup.SIDE_AGENT)

    def subagent_roles(self) -> tuple[RoleDefinition, ...]:
        """Roles placed strictly in the F3 / left drawer."""
        return self.roles_for_drawer_group(DrawerGroup.SUBAGENT)
