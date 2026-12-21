"""Which committed plugin mutations withdraw a package's read access, and the runtime notice."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..plugin_revocation_notice import notify_access_revoked
from ..plugin_sdk.contracts import Capability
from ..plugin_sdk.packaging import PackageManager
from .models import PluginMutationAction

__all__ = ["access_withdrawn", "notify_withdrawn_access"]

_ALWAYS_WITHDRAWS = frozenset(
    {PluginMutationAction.DISABLE, PluginMutationAction.REMOVE, PluginMutationAction.REVOKE_PERMISSION}
)


def access_withdrawn(
    action: PluginMutationAction,
    plugin_id: str,
    status: str,
    enabled: bool,
    args: Mapping[str, Any],
    package_manager: PackageManager | None,
) -> bool:
    """True when this committed mutation leaves the package unable to serve a pending read."""
    if action in _ALWAYS_WITHDRAWS:
        return True
    if action is PluginMutationAction.CONFIGURE:
        settings = args.get("settings")
        return isinstance(settings, Mapping) and settings.get("enabled") is False
    if action is PluginMutationAction.INSTALL_LOCAL and status == "upgraded":
        # A widening upgrade turns the package off; a downgrade may drop workspace read.
        installed = None if package_manager is None else package_manager.get_installed(plugin_id)
        return not enabled or installed is None or Capability.WORKSPACE_READ not in installed.approved_grants
    return False


def notify_withdrawn_access(client: object, plugin_id: str, receipt: dict[str, Any]) -> None:
    """Send the notice; a miss adds one `runtime_warning` line to the commit receipt."""
    notice = notify_access_revoked(client, plugin_id)  # type: ignore[arg-type]
    if notice.warning is not None:
        receipt["runtime_warning"] = notice.warning.line
        receipt["runtime_warning_code"] = notice.warning.code
    elif notice.sent:
        receipt["invalidated_effects"] = list(notice.invalidated)
