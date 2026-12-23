"""What already rules a change out, so that its preview offers nothing to confirm."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from ..plugin_packages import NOT_INSTALLED
from ..plugin_registry_types import EligibilityState, PackagingKind, PluginRecord, ReadinessState
from .refusals import NOT_SWITCHED_HERE

if TYPE_CHECKING:
    from .controller import PluginsUIController

__all__ = ("disable_blocker", "enable_blocker")

# `plugin_registry` switches the shipped packs and the store switches packages; nothing else is switched here.
_SWITCHED_ELSEWHERE: Final = frozenset({
    PackagingKind.MCP_SERVER,
    PackagingKind.REMOVABLE_REGISTRATION,
    PackagingKind.DOWNLOADED_PACK,
})


def enable_blocker(ctrl: PluginsUIController, record: PluginRecord) -> str | None:
    """The `code` or `code: detail` that would refuse turning ``record`` on, or None."""
    match record.eligibility:
        case EligibilityState.EDITION_UNAVAILABLE:
            return "edition_unavailable"
        case EligibilityState.UNAVAILABLE:
            return record.refusal_reason or "plugin_unavailable"
    access = ctrl.access.shown(record.id)[1]
    if not access.allowed:
        return "alpha_policy_not_read" if access.cause is None else access.cause.value
    if not record.effective_config.valid:
        return "plugin_config_invalid"
    if record.refusal_reason == NOT_INSTALLED:
        return NOT_INSTALLED
    if record.identity.packaging in _SWITCHED_ELSEWHERE:
        return NOT_SWITCHED_HERE
    if ctrl.services is not None and (need := ctrl.services.refusal_if_enabled(record.id)) is not None:
        return f"{need.code.value}: {need.detail}"
    if record.readiness is ReadinessState.REFUSED:
        return record.refusal_reason or "plugin_unavailable"
    return None


def disable_blocker(ctrl: PluginsUIController, record: PluginRecord) -> str | None:
    """The code that would refuse turning ``record`` off, or None."""
    if not record.can_disable:
        return "plugin_cannot_disable"
    if record.identity.packaging in _SWITCHED_ELSEWHERE:
        return NOT_SWITCHED_HERE
    return None
