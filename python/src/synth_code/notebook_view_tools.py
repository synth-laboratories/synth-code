"""Saved views as notebook tools. The grant's agent comes from the session, never from a call."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from . import notebook_views_agent as views
from .notebook_tool_host import NotebookTool, ToolHost
from .notebook_views_agent import VIEW_FORMAT, VIEW_TOOLS, ViewToolName
from .notebook_views_sources import ReaderGrant

__all__ = ("view_tools",)

# A marker and a request are the agent's own notes in the owner's store, so neither is read-only.
_READ_ONLY = frozenset({ViewToolName.READ, ViewToolName.PREVIEW, ViewToolName.STATE})
_TAKES_VIEW = frozenset({ViewToolName.PREVIEW, ViewToolName.PROPOSE})


def view_tools(host: ToolHost, permissions: frozenset[str]) -> tuple[NotebookTool, ...]:
    owner = host.binding.owner
    reader = ReaderGrant(host.binding.agent_id, host.binding.grant_id)

    def read(view_id: str) -> dict[str, Any]:
        return host.run(lambda p: views.notebook_view_read(p, reader, view_id, owner=owner))

    def preview(view: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
        return host.run(lambda p: views.notebook_view_preview(p, reader, view, values, owner=owner))

    def propose(
        operation: str, target: str, view: dict[str, Any], expected_revision: str | None = None
    ) -> dict[str, Any]:
        return host.run(lambda p: views.notebook_view_propose(
            p, reader, operation, target, view, expected_revision, owner=owner
        ))

    def state(view_id: str) -> dict[str, Any]:
        return host.run(lambda p: views.notebook_view_state(p, reader, view_id, owner=owner))

    def point(view_id: str, source: str, row_key: str) -> dict[str, Any]:
        return host.run(lambda p: views.notebook_view_point(p, reader, view_id, source, row_key, owner=owner))

    def request_action(view_id: str, action_id: str, values: dict[str, Any], request_id: str) -> dict[str, Any]:
        return host.run(lambda p: views.notebook_view_request_action(
            p, reader, view_id, action_id, values, request_id, owner=owner
        ))

    calls: Mapping[ViewToolName, Callable[..., dict[str, Any]]] = {
        ViewToolName.READ: read, ViewToolName.PREVIEW: preview, ViewToolName.PROPOSE: propose,
        ViewToolName.STATE: state, ViewToolName.POINT: point, ViewToolName.REQUEST_ACTION: request_action,
    }
    offered = []
    for tool in VIEW_TOOLS:
        if tool.permission not in permissions:
            continue
        call = calls[tool.name]
        call.__doc__ = f"{tool.description} {VIEW_FORMAT}" if tool.name in _TAKES_VIEW else tool.description
        offered.append(NotebookTool(str(tool.name), call, tool.name in _READ_ONLY))
    return tuple(offered)
