"""What a package learns from the session's journal: each event once, in order, off the turn path."""

from __future__ import annotations

from importlib import import_module
from types import ModuleType
from typing import TYPE_CHECKING

from .contracts import EventCode, EventRefused, JournalEvent, ProjectionState

if TYPE_CHECKING:
    from .mounted import MountedRoute
    from .projections import Projections

# Make the authoring modules available through the package without loading them on startup.
_MODULES: dict[str, str] = {
    "custody": "synth_code.plugin_events.custody",  # release:mcp
    "managed": "synth_code.plugin_events.managed",  # release:mcp
    "mcp_adapter": "synth_code.plugin_events.mcp_adapter",  # release:mcp
}
__all__ = (
    "EventCode",
    "EventRefused",
    "JournalEvent",
    "MountedRoute",
    "ProjectionState",
    "Projections",
    "custody",  # release:mcp
    "managed",  # release:mcp
    "mcp_adapter",  # release:mcp
)


def __getattr__(name: str) -> type[MountedRoute | Projections] | ModuleType:
    # Reading event contracts should not import the confined worker runtime.
    if name == "MountedRoute":
        from .mounted import MountedRoute

        return MountedRoute
    if name == "Projections":
        from .projections import Projections

        return Projections
    if name not in _MODULES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return import_module(_MODULES[name])
