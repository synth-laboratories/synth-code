"""What an agent may do with a widget: read a shared one with its errors, and propose a new version.

An agent cannot run, stop or use a widget. Its proposal shows a person every line of the script.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from . import notebook_access as access
from .blocks import METHODS, EventName
from .notebook_project import Block, NotebookProject
from .notebook_review import ReviewError, ReviewStore
from .notebook_tool_host import NotebookTool, ToolHost
from .notebook_views_document import ViewEdit
from .notebook_views_schema import COLUMNS, FilterOp, SourceKind
from .notebook_views_sources import ReaderGrant, SourceState, authorize_sources, source_paths
from .notebook_views_store import dump
from .notebook_widget_runtime import WidgetRuntime
from .notebook_widgets import opened, resolved_sources
from .notebook_widgets_schema import (
    WIDGET_SCHEMA,
    WidgetError,
    WidgetErrorCode,
    WidgetStage,
    code_revision,
    decode_widget,
    encode_widget,
    find_widget,
    read_widget,
    widget_revision,
)

__all__ = (
    "WIDGET_EXAMPLE", "WIDGET_FORMAT", "WIDGET_TOOLS", "WidgetTool", "WidgetToolName", "notebook_widget_propose",
    "notebook_widget_read", "widget_targets", "widget_tools",
)


class WidgetToolName(StrEnum):
    READ = "notebook_widget_read"
    PROPOSE = "notebook_widget_propose"


@dataclass(frozen=True, slots=True)
class WidgetTool:
    name: WidgetToolName
    permission: str
    description: str
    input_schema: Mapping[str, object]


WIDGET_EXAMPLE: dict[str, object] = {
    "schema": WIDGET_SCHEMA, "title": "Change by world",
    "sources": [{"id": "r1", "kind": "comparison", "path": "results.json", "digest": "sha256:" + "0" * 64}],
    "panels": [{"id": "change", "title": "Change by world", "style": "bars", "unit": "", "source": "r1", "label": "world",
                "value": "delta", "sort": {"column": "delta", "direction": "asc"}}],
    "script": 'local change = synth.block("change")\n\nsynth.keybind("alt+w", function()\n  local first = change.rows()[1]\n'
              '  change:call("draft", {text = "Look at " .. first.label .. ": " .. first.value})\n'
              'end, {description = "First row"})\n',
}
_COLUMNS_TEXT = "; ".join(f"{kind}: {', '.join(COLUMNS[kind])}" for kind in SourceKind)
WIDGET_FORMAT = (
    f"A widget is a {WIDGET_SCHEMA} object with title, sources, panels and script. A source has id, kind, digest "
    "(sha256:<64 hex> of the current data) and path, or action_id for cell_output. A panel has id, title, style (bars, "
    "metrics or table), unit, source, label and value; label and value name columns, and where (a list of "
    f"{{column, op, value}}; op: {', '.join(FilterOp)}), sort and limit are optional. Columns by source kind: "
    f"{_COLUMNS_TEXT}. script is Lua: "
    'local b = synth.block("panel_id"); b:on("selected", function(event) b:call("draft", {text = event.row.label}) end); '
    'synth.keybind("alt+r", function() b:call("reset") end, {description = "Reset"}); the description names the key. '
    f"Events: {', '.join(EventName)}. Methods: {', '.join(method.name for method in METHODS)}. b.rows() and "
    "b.selected() read the panel inside a handler. The script has no files, network or clock, and it runs only after "
    "the person presses Run. "
    f"Example: {dump(WIDGET_EXAMPLE)}"
)


def _allow(project: NotebookProject, owner: Path, reader: ReaderGrant, target: str, permission: str) -> None:
    try:
        access.check_dispatch(project, owner, reader.agent_id, reader.grant_id, target)
        access.check_grant(project, owner, reader.agent_id, reader.grant_id, permission, target)
    except access.AccessError as exc:
        raise WidgetError(
            WidgetErrorCode.AGENT_REFUSED, WidgetStage.AUTHORIZE, "the grant does not cover this widget",
            cause=str(exc.code),
        ) from exc


def widget_targets(project: NotebookProject, owner: Path, block: Block) -> tuple[str, ...]:
    """Exactly what a grant must name for its agent to read this widget: the block and every source file."""
    sources = read_widget(block).data.sources
    paths = (path for source in sources for path in source_paths(project, owner, source))
    return tuple(dict.fromkeys((block.id, *paths)))


def notebook_widget_read(
    project: NotebookProject, reader: ReaderGrant, widget_id: str, *, owner: Path
) -> dict[str, object]:
    _allow(project, owner, reader, widget_id, "read")
    snapshot = project.read()
    _, _, widget = find_widget(snapshot.pages, widget_id)
    authorize_sources(project, owner, widget.data.sources, reader)
    # Reading does not feed the script, so an agent's read can never make its own code run.
    return opened(project, owner, snapshot, widget_id, WidgetRuntime.peek)


def notebook_widget_propose(
    project: NotebookProject, reader: ReaderGrant, operation: str, target: str, widget: object,
    expected_revision: str | None, *, owner: Path,
) -> dict[str, object]:
    """Submit one widget for review. It changes nothing and runs nothing until a person accepts and runs it."""
    if operation not in {str(item) for item in ViewEdit} or (operation == ViewEdit.CREATE) != (expected_revision is None):
        raise WidgetError(
            WidgetErrorCode.INVALID, WidgetStage.REVIEW, "update needs expected_revision and create takes none"
        )
    _allow(project, owner, reader, target, "propose")
    decoded = decode_widget(widget)
    authorize_sources(project, owner, decoded.data.sources, reader)
    states = {item.state for item in resolved_sources(project, owner, project.read().project_id, decoded).values()}
    if states & {SourceState.STALE, SourceState.MISSING}:
        raise WidgetError(WidgetErrorCode.CHANGED, WidgetStage.REVIEW, "a source digest is not the current one")
    edit: dict[str, object] = {"operation": operation, "widget": encode_widget(decoded)}
    if expected_revision is not None:
        edit["expected_revision"] = expected_revision
    try:
        proposal = ReviewStore(project, owner).propose(
            author=reader.agent_id, agent_id=reader.agent_id, grant_id=reader.grant_id,
            groups=[{
                "id": "widget", "edits": [{"kind": "widget", "target": target, "after": dump(edit)}],
                "citations": [source.digest for source in decoded.data.sources], "affected_claims": [],
            }],
        )
    except ReviewError as exc:
        raise WidgetError(
            WidgetErrorCode.AGENT_REFUSED, WidgetStage.REVIEW, "the review refused the edit", cause=str(exc.code)
        ) from exc
    return {
        "proposal_id": proposal["id"], "operation": operation, "target": target,
        "widget_id": proposal["groups"][0]["edits"][0]["after"]["block"]["id"],
        "widget_revision": widget_revision(decoded), "code_revision": code_revision(decoded), "review_required": True,
    }


def _schema(required: tuple[str, ...], **properties: object) -> dict[str, object]:
    return {
        "type": "object", "properties": properties, "required": list(required), "additionalProperties": False,
    }


_ID = {"type": "string", "maxLength": 128}
WIDGET_TOOLS: tuple[WidgetTool, ...] = (
    WidgetTool(
        WidgetToolName.READ, "read",
        "Read a widget: its definition, whether the person is running it, what they filtered and selected, and the "
        "script's errors with their lines.",
        _schema(("widget_id",), widget_id=_ID),
    ),
    WidgetTool(
        WidgetToolName.PROPOSE, "propose",
        "Propose a new widget, or a new version of one, for a person to review. For create, target is a granted block "
        "on the page that should hold it. For update, target is the widget and expected_revision is its "
        "widget_revision. A changed script stops until the person runs it again.",
        _schema(
            ("operation", "target", "widget"),
            operation={"type": "string", "enum": [str(item) for item in ViewEdit]},
            target=_ID, widget={"type": "object", "description": WIDGET_FORMAT}, expected_revision={"type": "string"},
        ),
    ),
)


def widget_tools(host: ToolHost, permissions: frozenset[str]) -> tuple[NotebookTool, ...]:
    owner = host.binding.owner
    reader = ReaderGrant(host.binding.agent_id, host.binding.grant_id)

    def read(widget_id: str) -> dict[str, Any]:
        return host.run(lambda p: notebook_widget_read(p, reader, widget_id, owner=owner))

    def propose(
        operation: str, target: str, widget: dict[str, Any], expected_revision: str | None = None
    ) -> dict[str, Any]:
        return host.run(lambda p: notebook_widget_propose(
            p, reader, operation, target, widget, expected_revision, owner=owner
        ))

    calls: Mapping[WidgetToolName, Callable[..., dict[str, Any]]] = {
        WidgetToolName.READ: read, WidgetToolName.PROPOSE: propose,
    }
    offered = []
    for tool in WIDGET_TOOLS:
        if tool.permission not in permissions:
            continue
        call = calls[tool.name]
        call.__doc__ = f"{tool.description} {WIDGET_FORMAT}" if tool.name is WidgetToolName.PROPOSE else tool.description
        offered.append(NotebookTool(str(tool.name), call, tool.name is WidgetToolName.READ))
    return tuple(offered)
