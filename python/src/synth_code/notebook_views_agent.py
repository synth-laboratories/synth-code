"""Typed view functions for a granted agent, with the descriptors to register them.

``reader`` and ``owner`` come from the authenticated session. No function here starts a
run, applies parameters or changes a person's filters.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from . import notebook_access as access
from .limits import LIMITS
from .notebook_project import NotebookProject, ProjectSnapshot
from .notebook_review import ReviewError, ReviewStore
from .notebook_view_actions import find_action
from .notebook_views import render
from .notebook_views_codec import decode_view, encode_view, view_revision
from .notebook_views_document import ViewEdit, find_view
from .notebook_views_evaluate import decode_values
from .notebook_views_schema import (
    COLUMNS,
    VIEW_SCHEMA,
    AskAction,
    FilterOp,
    Source,
    SourceKind,
    View,
    ViewError,
    ViewErrorCode,
    ViewStage,
)
from .notebook_views_sources import (
    ReaderGrant,
    SourceState,
    authorize_sources,
    source_paths,
)
from .notebook_views_state import (
    ViewState,
    encode_markers,
    encode_state,
    load_state,
    place_marker,
    resolve_all,
    with_runs,
)
from .notebook_views_store import ActionRequest, RequestState, ViewStore, dump

__all__ = (
    "VIEW_EXAMPLE",
    "VIEW_FORMAT",
    "VIEW_TOOLS",
    "ViewTool",
    "ViewToolName",
    "notebook_view_point",
    "notebook_view_preview",
    "notebook_view_propose",
    "notebook_view_read",
    "notebook_view_request_action",
    "notebook_view_state",
    "view_targets",
)


class ViewToolName(StrEnum):
    READ = "notebook_view_read"
    PREVIEW = "notebook_view_preview"
    PROPOSE = "notebook_view_propose"
    STATE = "notebook_view_state"
    POINT = "notebook_view_point"
    REQUEST_ACTION = "notebook_view_request_action"


@dataclass(frozen=True, slots=True)
class ViewTool:
    name: ViewToolName
    permission: str
    description: str
    input_schema: Mapping[str, object]


def _allow(project: NotebookProject, owner: Path, reader: ReaderGrant, target: str, permission: str) -> None:
    """Both checks: the grant is active and unpaused, and it covers this block."""
    try:
        access.check_dispatch(project, owner, reader.agent_id, reader.grant_id, target)
        access.check_grant(project, owner, reader.agent_id, reader.grant_id, permission, target)
    except access.AccessError as exc:
        raise ViewError(
            ViewErrorCode.AGENT_REFUSED, ViewStage.AUTHORIZE, "the grant does not cover this view", cause=str(exc.code)
        ) from exc


@dataclass(frozen=True, slots=True)
class _Granted:
    snapshot: ProjectSnapshot
    view: View
    store: ViewStore
    state: ViewState


def view_targets(project: NotebookProject, owner: Path, view_id: str) -> tuple[str, ...]:
    """Exactly what a grant must name for its agent to read this view: the block and every source file."""
    snapshot = project.read()
    _, _, view = find_view(snapshot.pages, view_id)
    state = load_state(view, ViewStore(owner, snapshot.project_id), view_id)
    paths = (path for source in _shown(project, owner, view, state) for path in source_paths(project, owner, source))
    return tuple(dict.fromkeys((view_id, *paths)))


def _shown(project: NotebookProject, owner: Path, view: View, state: ViewState) -> tuple[Source, ...]:
    """The saved sources and the runs its person chose. Reading the view can disclose either."""
    return tuple(dict.fromkeys((*view.sources, *with_runs(project, owner, view, state.runs))))


def _granted(
    project: NotebookProject, owner: Path, reader: ReaderGrant, view_id: str, permission: str
) -> _Granted:
    """Reads the view with the runs its person has chosen, each covered by the grant."""
    _allow(project, owner, reader, view_id, permission)
    snapshot = project.read()
    _, _, view = find_view(snapshot.pages, view_id)
    store = ViewStore(owner, snapshot.project_id)
    state = load_state(view, store, view_id)
    authorize_sources(project, owner, _shown(project, owner, view, state), reader)
    return _Granted(snapshot, view, store, state)


def _compact(shown: Mapping[str, object]) -> dict[str, object]:
    """The same rows for a model to read: a list for each, with its column names said once."""
    return {**shown, "blocks": [_compact_block(block) for block in shown["blocks"]]}  # type: ignore[attr-defined]


def _compact_block(block: Mapping[str, object]) -> dict[str, object]:
    if "rows" not in block:
        return dict(block)
    columns = block["columns"] if "columns" in block else [block["x"], block["y"]]
    rows = block["rows"]
    opens = {row["key"]: row["opens"] for row in rows if row["opens"] is not None}  # type: ignore[attr-defined]
    listed = [
        [row["key"], *(cell.get("value", cell) for cell in (row["cells"][name] for name in columns))]  # type: ignore[attr-defined]
        for row in rows  # type: ignore[attr-defined]
    ]
    return {**block, "columns": columns, "rows": listed, **({"opens": opens} if opens else {})}


def notebook_view_read(
    project: NotebookProject, reader: ReaderGrant, view_id: str, *, owner: Path
) -> dict[str, object]:
    granted = _granted(project, owner, reader, view_id, "read")
    sources = resolve_all(project, owner, granted.store, granted.view, {})
    return {
        "view_id": view_id, "project_revision": granted.snapshot.revision,
        **_compact(render(granted.view, sources, decode_values(granted.view, {}))),
    }


def notebook_view_preview(
    project: NotebookProject, reader: ReaderGrant, view: object, values: object, *, owner: Path
) -> dict[str, object]:
    decoded = decode_view(view)
    authorize_sources(project, owner, decoded.sources, reader)
    store = ViewStore(owner, project.read().project_id)
    return _compact(render(decoded, resolve_all(project, owner, store, decoded, {}), decode_values(decoded, values)))


def notebook_view_propose(
    project: NotebookProject, reader: ReaderGrant, operation: str, target: str, view: object,
    expected_revision: str | None, *, owner: Path,
) -> dict[str, object]:
    """Submit one reviewable view edit. Nothing in the notebook changes until a person accepts."""
    if operation not in {str(item) for item in ViewEdit} or (operation == ViewEdit.CREATE) != (expected_revision is None):
        raise ViewError(ViewErrorCode.INVALID, ViewStage.REVIEW, "update needs expected_revision and create takes none")
    _allow(project, owner, reader, target, "propose")
    decoded = decode_view(view)
    authorize_sources(project, owner, decoded.sources, reader)
    store = ViewStore(owner, project.read().project_id)
    resolved = resolve_all(project, owner, store, decoded, {})
    if any(item.state in {SourceState.STALE, SourceState.MISSING} for item in resolved.values()):
        raise ViewError(ViewErrorCode.SOURCE_CHANGED, ViewStage.REVIEW, "a source digest is not the current one")
    edit: dict[str, object] = {"operation": operation, "view": encode_view(decoded)}
    if expected_revision is not None:
        edit["expected_revision"] = expected_revision
    try:
        proposal = ReviewStore(project, owner).propose(
            author=reader.agent_id, agent_id=reader.agent_id, grant_id=reader.grant_id,
            groups=[{
                "id": "view", "edits": [{"kind": "view", "target": target, "after": dump(edit)}],
                "citations": [source.digest for source in decoded.sources], "affected_claims": [],
            }],
        )
    except ReviewError as exc:
        raise ViewError(
            ViewErrorCode.AGENT_REFUSED, ViewStage.REVIEW, "the review refused the edit", cause=str(exc.code)
        ) from exc
    return {
        "proposal_id": proposal["id"], "operation": operation, "target": target,
        "view_id": proposal["groups"][0]["edits"][0]["after"]["block"]["id"],
        "view_revision": view_revision(decoded), "review_required": True,
    }


def notebook_view_state(
    project: NotebookProject, reader: ReaderGrant, view_id: str, *, owner: Path
) -> dict[str, object]:
    """What the person filtered and selected. Read-only."""
    granted = _granted(project, owner, reader, view_id, "read")
    view, state = granted.view, granted.state
    sources = resolve_all(project, owner, granted.store, view, state.runs)
    return {
        "view_id": view_id, "view_revision": view_revision(view), "state_revision": state.revision,
        **encode_state(state), "markers": encode_markers(granted.store, view_id, sources),
    }


def notebook_view_point(
    project: NotebookProject, reader: ReaderGrant, view_id: str, source: str, row_key: str, *, owner: Path
) -> dict[str, object]:
    """Mark one row. The person's filters, order and selection stay as they are."""
    granted = _granted(project, owner, reader, view_id, "read")
    sources = resolve_all(project, owner, granted.store, granted.view, granted.state.runs)
    if source not in sources:
        raise ViewError(ViewErrorCode.ROW_MISSING, ViewStage.STATE, "no source has this ID")
    place_marker(granted.store, view_id, reader.agent_id, sources[source], row_key)
    return {"view_id": view_id, "source": source, "key": row_key, "digest": sources[source].source.digest}


def notebook_view_request_action(
    project: NotebookProject, reader: ReaderGrant, view_id: str, action_id: str, values: object,
    request_id: str, *, owner: Path,
) -> dict[str, object]:
    """Leave a request in Needs you. Only the person can start it."""
    granted = _granted(project, owner, reader, view_id, "propose")
    action = find_action(granted.view, action_id)
    if isinstance(action, AskAction):
        raise ViewError(ViewErrorCode.ACTION_REFUSED, ViewStage.ACTION, "only the person can open a message")
    if not 1 <= len(request_id) <= LIMITS.notebook_action_id_chars_max or not request_id.replace("-", "").replace("_", "").isalnum():
        raise ViewError(ViewErrorCode.INVALID, ViewStage.ACTION, "request ID is not an identifier")
    request = granted.store.add_request(ActionRequest(
        request_id, view_id, action.id, reader.agent_id, view_revision(granted.view),
        dump(decode_values(granted.view, values)), RequestState.PENDING,
    ))
    return {"request_id": request.id, "view_id": view_id, "action_id": action.id, "state": str(request.state)}


def _schema(required: tuple[str, ...], **properties: object) -> dict[str, object]:
    return {
        "type": "object", "properties": properties, "required": list(required), "additionalProperties": False,
    }


_ID = {"type": "string", "maxLength": 128}
_VIEW_ID = {"type": "string", "maxLength": 128, "description": "Block ID of the view"}
_VALUES = {"type": "object", "description": "Control ID to value. A missing control takes its default."}
_BY_OUTCOME = [{"column": "outcome", "op": "eq", "control": "outcome"}]
_BY_DELTA = {"column": "delta", "direction": "asc"}
VIEW_EXAMPLE: dict[str, object] = {
    "schema": VIEW_SCHEMA, "title": "Ties by world",
    "sources": [{"id": "r1", "kind": "comparison", "path": "results.json", "digest": "sha256:" + "0" * 64}],
    "controls": [{"id": "outcome", "kind": "select", "label": "Outcome", "default": "tie",
                  "options": ["improvement", "tie", "regression"]}],
    "blocks": [{"kind": "table", "source": "r1", "columns": ["world", "baseline", "candidate", "delta"],
                "where": _BY_OUTCOME, "sort": _BY_DELTA, "limit": 50}],
}
_COLUMNS_TEXT = "; ".join(f"{kind}: {', '.join(COLUMNS[kind])}" for kind in SourceKind)
VIEW_FORMAT = (
    f"A view is a {VIEW_SCHEMA} object with title, sources, controls, blocks and optional actions. It holds no rows "
    "and no code. Each source has id, kind, digest (sha256:<64 hex> of the current data) and path, or action_id for "
    f"cell_output. Columns by source kind: {_COLUMNS_TEXT}. Control kinds: select, range, toggle. Block kinds: "
    "text, metric, table, plot (mark bar or point), comparison, lean. Tables and plots take where, sort and limit. "
    f"A where item is {{column, op, value}} for a fixed filter or {{column, op, control}} for one the person changes; op: "
    f"{', '.join(FilterOp)}. All items must hold. A select control with default null shows every row. "
    "A person can tick rows in tables and plots. Outcomes of a comparison: improvement, tie, regression, incomplete. "
    f"Example: {dump(VIEW_EXAMPLE)}"
)
_VIEW_BODY = {"type": "object", "description": VIEW_FORMAT}

VIEW_TOOLS: tuple[ViewTool, ...] = (
    ViewTool(
        ViewToolName.READ, "read",
        "Read a saved view: its definition, source digests and the rows each block shows. A row is its key, then its cells "
        "in the order of columns. A cell with no value says why.",
        _schema(("view_id",), view_id=_VIEW_ID),
    ),
    ViewTool(
        ViewToolName.PREVIEW, "read",
        "Optional: see the rows a view would show. It saves nothing and the person does not see it. notebook_view_propose "
        "makes the same checks.",
        _schema(("view", "values"), view={"type": "object", "description": "A view, as notebook_view_propose takes it"},
                values=_VALUES),
    ),
    ViewTool(
        ViewToolName.PROPOSE, "propose",
        "Put a live view on a page: propose a new one, or a new version, for the person to review. For create, target is a granted block "
        "on the page that should hold the view. update replaces a view the person already has, so use it only when they ask "
        "to change that view: target is the view and expected_revision is its view_revision.",
        _schema(
            ("operation", "target", "view"),
            operation={"type": "string", "enum": [str(item) for item in ViewEdit]},
            target=_ID, view=_VIEW_BODY, expected_revision={"type": "string"},
        ),
    ),
    ViewTool(
        ViewToolName.STATE, "read",
        "Read which filters and rows the person has chosen in a view.",
        _schema(("view_id",), view_id=_VIEW_ID),
    ),
    ViewTool(
        ViewToolName.POINT, "read",
        "Mark one row of a view by its source ID and row key. The person's filters and selection do not change.",
        _schema(("view_id", "source", "row_key"), view_id=_VIEW_ID, source=_ID, row_key={"type": "string"}),
    ),
    ViewTool(
        ViewToolName.REQUEST_ACTION, "propose",
        "Ask the person to start one of a view's actions with these control values. The request appears in Needs you. "
        "It never starts a run.",
        _schema(
            ("view_id", "action_id", "values", "request_id"),
            view_id=_VIEW_ID, action_id=_ID, values=_VALUES, request_id=_ID,
        ),
    ),
)
