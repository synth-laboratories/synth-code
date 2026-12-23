"""Plain words for plugin pages: the one mapping from internal codes to on-screen text (10B qsb43).

Plugin previews and detail pages showed `revoke_permission`, `-capability:workspace_read` and
`allowed_roots=()`. Every plugin page renders actions, role impacts, access changes, settings and
capabilities through this module; an unknown code prints as its name in plain words, never a repr.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..plugin_registry_types import DependencyKind
from .models import PluginMutationAction

_ACTIONS: Mapping[PluginMutationAction, str] = {
    PluginMutationAction.INSTALL_LOCAL: "install",
    PluginMutationAction.ENABLE: "enable",
    PluginMutationAction.CONFIGURE: "change settings of",
    PluginMutationAction.GRANT_PERMISSION: "grant access to",
    PluginMutationAction.REVOKE_PERMISSION: "revoke access of",
    PluginMutationAction.DISABLE: "disable",
    PluginMutationAction.REMOVE: "remove",
    PluginMutationAction.UNDO: "undo the update of",
}

_DONE: Mapping[PluginMutationAction, str] = {
    PluginMutationAction.INSTALL_LOCAL: "Installed",
    PluginMutationAction.ENABLE: "Enabled",
    PluginMutationAction.CONFIGURE: "Settings changed",
    PluginMutationAction.GRANT_PERMISSION: "Access granted",
    PluginMutationAction.REVOKE_PERMISSION: "Access revoked",
    PluginMutationAction.DISABLE: "Disabled",
    PluginMutationAction.REMOVE: "Removed",
    PluginMutationAction.UNDO: "Update undone",
}

_CAPABILITIES: Mapping[str, str] = {
    "workspace_read": "Read · workspace files",
    "workspace_write": "Write · workspace files",
    "network": "Network",
    "harness_service": "Agent · prompt, tools, loop or model",
    "compute": "Compute",
}

_IMPACTS: Mapping[str, str] = {
    "revoke_permission": "loses access",
    "revoke_access": "loses access",
    "lose_access": "loses access",
    "gain_access": "gains access",
    "grant_permission": "gains access",
    "install": "installs",
    "config_updated": "settings change",
}

# What the person is asked to decide. It happens to no role, so none is named.
_REVIEWS: Mapping[str, str] = {
    "grant_review": "access needs your approval",
    "widening_review": "wider access needs your approval",
    "upgrade_review": "the update needs your approval",
}

_WORKSPACE_ACCESS: Mapping[str, str] = {
    "none": "none",
    "read_only": "read only",
    "read_write": "read and write",
}

# Access-change codes (`_mutations.preview`) → the label that leads their row.
_CHANGE_LABELS: Mapping[str, str] = {
    "+capability": "Adds",
    "-capability": "Removes",
    "activate": "Turns on",
    "suspend": "Pauses",
    "-grant": "Removes",
    "grant": "Allows",
}

# The actions a role may be allowed (`_mutations.preview`, `grant:<action>`).
_GRANTS: Mapping[str, str] = {
    "invoke": "Tools",
    "read": "Read files",
    "write": "Write files",
    "network": "Network",
    "subscribe": "Updates",
}

_SETTINGS: Mapping[str, str] = {
    "allowed_roots": "Folders",
    "auto_start": "Starts with session",
    "enabled": "Enabled",
    "endpoint": "Endpoint",
    "user_data": "Your data",
    "version": "Version",
}

_SETTING_VALUES: Mapping[str, str] = {"preserve": "kept", "delete": "deleted"}

# Settings conflict kinds (`plugin_config`): qua43 showed `(On: layer override)`.
_CONFLICTS: Mapping[str, str] = {"layer_override": "overridden"}


def conflict(key: str, kind: str) -> str:
    """`Enabled overridden`."""
    return f"{setting(key)} {_CONFLICTS.get(kind, words(kind))}"


def words(code: str) -> str:
    """An unknown code in plain words: `layer_override` → `layer override`."""
    return code.replace("_", " ").replace(":", " ").strip()


def action(value: PluginMutationAction, *, installed: bool = False) -> str:
    """An install over an installed plugin is its update (qua43: updates read `install`)."""
    if value is PluginMutationAction.INSTALL_LOCAL and installed:
        return "update"
    return _ACTIONS.get(value, words(value.value))


def done(value: PluginMutationAction) -> str:
    """The change as a state, for one that has happened."""
    return _DONE[value]


def grant(name: str) -> str:
    if name.startswith("tool:"):
        return f"Tool · {words(name.removeprefix('tool:'))}"
    return _GRANTS.get(name, capability(name))


def capability(name: str) -> str:
    return _CAPABILITIES.get(name, words(name).capitalize())


def need(target: str, kind: DependencyKind) -> str:
    """What a plugin needs. Another plugin keeps the name that the list gives it; a service has no other name than its code."""
    return target if kind is DependencyKind.PACKAGE else words(target.replace("-", " ").replace(".", " ")).capitalize()


# Impacts on the plugin's own access: the plugin, not the role it serves, gains or loses it.
_ACCESS_IMPACTS = frozenset({"revoke_permission", "revoke_access", "lose_access", "gain_access", "grant_permission"})


def review(impact: str) -> str | None:
    """What the person still has to approve, or None when IMPACT happens to a role."""
    return _REVIEWS.get(impact)


def role_impact(role: str, impact: str, plugin: str) -> str:
    """`invoice-reconcile loses access` (qve43: `owner loses access` named the wrong party)."""
    if asked := review(impact):
        return asked
    subject = plugin if impact in _ACCESS_IMPACTS else role
    return f"{subject} {_IMPACTS.get(impact, words(impact))}"


def access_change(change: str) -> tuple[str, str]:
    """(label, text) for one access-change code."""
    if change == "widening_review_required":
        return "Review", _REVIEWS["widening_review"]
    if change == "local_plugin:project_scope":
        return "Scope", "this project"
    kind, _, rest = change.partition(":")
    if kind == "workspace":
        before, arrow, after = rest.partition("->")
        text = _WORKSPACE_ACCESS.get(before, words(before))
        return "Workspace", f"{text} → {_WORKSPACE_ACCESS.get(after, words(after))}" if arrow else text
    if kind == "reads":
        return "Reads", f"{rest} only"
    if kind == "network":
        return "Network", "on" if rest == "enabled" else words(rest)
    if kind == "compute":
        before, arrow, after = rest.partition("->")
        return "Compute", f"{words(before)} → {words(after)}" if arrow else words(rest)
    if kind == "-grant":
        _grant_id, _, granted = rest.partition(":")
        return "Removes", grant(granted) if granted else "Access"
    if kind == "grant":
        return "Allows", grant(rest)
    if kind in _CHANGE_LABELS:
        return _CHANGE_LABELS[kind], capability(rest)
    return "Changes", words(change)


def setting_change(change: str) -> str:
    """`user_data:preserve` → `Your data: kept`; `version:1.0.1->2.0.0` → `Version: 1.0.1 → 2.0.0`."""
    key, _, rest = change.partition(":")
    before, arrow, after = rest.partition("->")
    if arrow:
        return f"{setting(key)}: {before.strip()} → {after.strip()}"
    return f"{setting(key)}: {_SETTING_VALUES.get(rest.strip(), rest.strip())}"


def setting(key: str) -> str:
    return _SETTINGS.get(key, words(key).capitalize())


def setting_value(value: Any) -> str:
    """A settings value as text: `()` → `none`, `False` → `no`; never a Python repr."""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if value is None or value == "" or (isinstance(value, (tuple, list, set, frozenset, dict)) and not value):
        return "none"
    if isinstance(value, (tuple, list, set, frozenset)):
        return ", ".join(setting_value(item) for item in value)
    if isinstance(value, Mapping):
        return ", ".join(f"{setting(str(k))} {setting_value(v)}" for k, v in value.items())
    return str(value)


def settings(values: Mapping[str, Any]) -> list[str]:
    return [f"{setting(key)}: {setting_value(value)}" for key, value in values.items()]
