"""Shared Plugins UI controller, TUI `/plugins` renderer, and companion RPC (SUB-595)."""

from __future__ import annotations

from .controller import PluginsUIController
from .models import (
    ActiveJob,
    ActiveJobImpact,
    BlastRadiusPreview,
    ClientPreservedState,
    DependentImpact,
    MutationCommitResult,
    PluginDetailView,
    PluginListItem,
    PluginMutationAction,
    PluginsChangedEvent,
    PluginSourceFilter,
    PluginsSnapshot,
    PluginStatusBadge,
    PluginsUiError,
    RecoverableError,
    RoleAccessView,
    RoleImpact,
    ToolAvailability,
)
from .rpc import PLUGINS_RPC_ACTIONS, controller_for_local, dispatch_plugins_rpc
from .tui_view import (
    SOURCE_FILTER_ORDER,
    PluginsTuiPanel,
    SlashCommandResponse,
    TuiActionResult,
    TuiPanelMode,
    TuiRenderedFrame,
    handle_plugins_slash,
)

__all__ = (
    "PLUGINS_RPC_ACTIONS",
    "SOURCE_FILTER_ORDER",
    "ActiveJob",
    "ActiveJobImpact",
    "BlastRadiusPreview",
    "ClientPreservedState",
    "DependentImpact",
    "MutationCommitResult",
    "PluginDetailView",
    "PluginListItem",
    "PluginMutationAction",
    "PluginSourceFilter",
    "PluginStatusBadge",
    "PluginsChangedEvent",
    "PluginsSnapshot",
    "PluginsTuiPanel",
    "PluginsUIController",
    "PluginsUiError",
    "RecoverableError",
    "RoleAccessView",
    "RoleImpact",
    "SlashCommandResponse",
    "ToolAvailability",
    "TuiActionResult",
    "TuiPanelMode",
    "TuiRenderedFrame",
    "controller_for_local",
    "dispatch_plugins_rpc",
    "handle_plugins_slash",
)
