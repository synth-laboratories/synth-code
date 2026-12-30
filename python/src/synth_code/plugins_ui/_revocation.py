"""Which committed plugin mutations withdraw a package's read access, and the runtime notice."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..plugin_revocation_notice import notify_access_revoked, pending_revocation, prepare_revocation
from ..plugin_sdk.contracts import Capability
from ..plugin_sdk.packaging import PackageManager
from .models import PluginMutationAction, PluginsUiError

__all__ = ["access_withdrawn", "notify_withdrawn_access", "prepare_withdrawal"]

_ALWAYS_WITHDRAWS = frozenset(
    {PluginMutationAction.DISABLE, PluginMutationAction.REMOVE, PluginMutationAction.REVOKE_PERMISSION}
)


def _withdraws(action: PluginMutationAction, args: Mapping[str, Any]) -> bool:
    if action is PluginMutationAction.CONFIGURE:
        settings = args.get("settings")
        return isinstance(settings, Mapping) and settings.get("enabled") is False
    return action in _ALWAYS_WITHDRAWS


def prepare_withdrawal(client, action: PluginMutationAction, plugin_id: str, args: Mapping[str, Any], workspace: str):
    if _withdraws(action, args):
        return prepare_revocation(client, plugin_id, workspace=workspace)
    if action is PluginMutationAction.CONFIGURE and set(args["settings"]) <= {
        "log_level",
        "timeout_seconds",
        "max_concurrency",
    }:
        return None
    if pending_revocation(client, plugin_id):
        raise PluginsUiError("revocation_pending", "commit", "Runtime revocation pending")
    if action in (PluginMutationAction.INSTALL_LOCAL, PluginMutationAction.UNDO):
        return prepare_revocation(client, plugin_id, workspace=workspace, conditional=True)
    return None


def access_withdrawn(
    action: PluginMutationAction,
    plugin_id: str,
    status: str,
    enabled: bool,
    args: Mapping[str, Any],
    package_manager: PackageManager | None,
) -> bool:
    """True when this committed mutation leaves the package unable to serve a pending read."""
    if _withdraws(action, args):
        return True
    if status in ("upgraded", "undone"):
        # A widening upgrade turns the package off; a downgrade may drop workspace read.
        installed = None if package_manager is None else package_manager.get_installed(plugin_id)
        return not enabled or installed is None or Capability.WORKSPACE_READ not in installed.approved_grants
    return False


def notify_withdrawn_access(
    client: object, plugin_id: str, receipt: dict[str, Any], *, workspace: str, prepared
) -> None:
    """Send the notice; a miss adds one `runtime_warning` line to the commit receipt."""
    notice = notify_access_revoked(client, plugin_id, workspace=workspace, prepared=prepared)
    if notice.pending:
        receipt["runtime_revocation_pending"] = True
    if notice.warning is not None:
        receipt["runtime_warning"] = notice.warning.line
        receipt["runtime_warning_code"] = notice.warning.code
    elif notice.sent:
        receipt["invalidated_effects"] = list(notice.invalidated)
