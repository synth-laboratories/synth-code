"""Saved research views: read, preview, save, restore, private state and approved actions.

Owner surface. Agents reach views only through ``notebook_views_agent``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from .notebook_access_place import Elsewhere, elsewhere
from .notebook_agent_names import agent_names
from .notebook_outline import block_metadata
from .notebook_project import NotebookProject, Page, ProjectError, ProjectSnapshot
from .notebook_view_actions import (
    find_action,
    pending_request,
    plan_action,
    request_values,
    start_plan,
)
from .notebook_views_codec import decode_view, encode_view, view_revision
from .notebook_views_document import find_view, holds_view, read_view, write_view
from .notebook_views_evaluate import Values, decode_values, evaluate
from .notebook_views_schema import (
    COLUMNS,
    RunCellAction,
    Source,
    SourceKind,
    View,
    ViewError,
    ViewErrorCode,
    ViewStage,
)
from .notebook_views_sources import Resolved, live_digest
from .notebook_views_starter import starter_view
from .notebook_views_state import (
    ViewState,
    context_selection,
    decode_state,
    encode_markers,
    encode_state,
    load_state,
    offered_runs,
    resolve_all,
    selection_payload,
)
from .notebook_views_store import OWNER_ACTOR, RequestState, ViewStore, dump

__all__ = ("ViewError", "handle", "pending_requests", "render")


@dataclass(frozen=True, slots=True)
class _Desk:
    project: NotebookProject
    owner: Path
    snapshot: ProjectSnapshot
    store: ViewStore


def _fields(params: Mapping[str, object], required: set[str], optional: frozenset[str] = frozenset()) -> None:
    if not required <= set(params) <= required | optional:
        raise ViewError(ViewErrorCode.INVALID, ViewStage.DECODE, "unexpected request fields")


def _word(params: Mapping[str, object], name: str) -> str:
    value = params[name]
    if not isinstance(value, str) or not value or len(value) > 1024 or "\0" in value:
        raise ViewError(ViewErrorCode.INVALID, ViewStage.DECODE, f"{name} must be text")
    return value


def _encode_source(resolved: Resolved) -> dict[str, object]:
    source = resolved.source
    return {
        "id": source.id, "kind": str(source.kind), "from": source.locator, "state": str(resolved.state),
        "digest": source.digest, "live_digest": resolved.live, "split": resolved.split,
        "count": None if resolved.rows is None else len(resolved.rows),
        "fields": {str(key): str(kind) for key, kind in COLUMNS[source.kind].items()},
    }


def render(view: View, sources: Mapping[str, Resolved], values: Values) -> dict[str, object]:
    return {
        "view": encode_view(view), "view_revision": view_revision(view), "values": dict(values),
        "sources": [_encode_source(resolved) for resolved in sources.values()],
        "blocks": evaluate(view, sources, values),
    }


def _open(desk: _Desk, view_id: str) -> dict[str, object]:
    page, _, view = find_view(desk.snapshot.pages, view_id)
    return _opened(desk, view_id, page, view, load_state(view, desk.store, view_id))


def _opened(desk: _Desk, view_id: str, page: Page, view: View, state: ViewState) -> dict[str, object]:
    sources = resolve_all(desk.project, desk.owner, desk.store, view, state.runs)
    actions = {action.id: action.source for action in view.actions}
    runs = [
        {"source": actions[run.action], "action": run.action, "run": run.run, "started": run.started}
        for run in desk.store.runs(view_id) if run.action in actions
    ]
    return {
        "view_id": view_id, "page_id": page.id, "project_revision": desk.snapshot.revision,
        **render(view, sources, state.values),
        "state": {"revision": state.revision, "reset": list(state.reset), **encode_state(state)},
        "markers": _named(desk, encode_markers(desk.store, view_id, sources)),
        "runs": runs,
        "requests": _named(desk, pending_requests(desk.store, elsewhere(desk.project, desk.owner), view_id)),
    }


def _named(desk: _Desk, rows: list[dict[str, object]]) -> list[dict[str, object]]:
    names = agent_names(desk.project, desk.owner) if rows else {}
    return [{**row, "agent_name": names.get(str(row["agent"]), row["agent"])} for row in rows]


def pending_requests(store: ViewStore, away: Elsewhere, view_id: str | None = None) -> list[dict[str, object]]:
    """What agents asked to start here. An agent with access to a copy only asked nothing of this notebook."""
    return [
        {"id": r.id, "view_id": r.view, "action_id": r.action, "agent": r.agent, "view_revision": r.view_revision}
        for r in store.requests(view_id, RequestState.PENDING) if r.agent not in away.agents
    ]


def _list(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    _fields(params, set())
    views = []
    for page in desk.snapshot.pages:
        for block in page.blocks:
            if not holds_view(block):
                continue
            entry = {"view_id": block.id, "page_id": page.id, "page": page.title, "title": block.text}
            try:
                views.append({**entry, "view_revision": view_revision(read_view(block)), "error": None})
            except ViewError as exc:
                views.append({**entry, "view_revision": None, "error": str(exc.code)})
    return {"views": views}


def _get(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    _fields(params, {"view_id"})
    return _open(desk, _word(params, "view_id"))


def _editing(desk: _Desk, params: Mapping[str, object], current: View, view: View) -> ViewState:
    """Preview and save the same filtered rows and active runs as the reader."""
    state = load_state(current, desk.store, _word(params, "view_id"))
    expected = params["expected_state_revision"]
    if type(expected) is not int or expected != state.revision:
        raise ViewError(ViewErrorCode.STATE_CHANGED, ViewStage.STATE, "the view selection changed")
    if (current.sources, current.controls, current.actions) != (view.sources, view.controls, view.actions):
        raise ViewError(ViewErrorCode.CHANGED, ViewStage.STORE, "the underlying view changed")
    return state


def _preview(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    if "view_id" in params:
        _fields(params, {"view", "view_id", "expected_revision", "expected_state_revision"})
        view = decode_view(params["view"])
        _, _, current = find_view(desk.snapshot.pages, _word(params, "view_id"))
        _expected(current, params)
        state = _editing(desk, params, current, view)
        return render(view, resolve_all(desk.project, desk.owner, desk.store, view, state.runs), state.values)
    _fields(params, {"view"}, frozenset({"values"}))
    view = decode_view(params["view"])
    return render(
        view, resolve_all(desk.project, desk.owner, desk.store, view, {}), decode_values(view, params.get("values", {}))
    )


def _starter(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    _fields(params, {"kind", "from", "title"})
    raw_kind, locator = _word(params, "kind"), _word(params, "from")
    if raw_kind not in {str(kind) for kind in SourceKind}:
        raise ViewError(ViewErrorCode.INVALID, ViewStage.DECODE, "unknown source kind")
    kind = SourceKind(raw_kind)
    # Decoding checks the locator before anything is read from it.
    draft = starter_view(kind, locator, f"sha256:{'0' * 64}", _word(params, "title"))
    digest = live_digest(desk.project, desk.owner, draft.sources[0])
    if digest is None:
        raise ViewError(ViewErrorCode.SOURCE_MISSING, ViewStage.RESOLVE, "source is unavailable")
    return _preview(desk, {"view": encode_view(starter_view(kind, locator, digest, draft.title))})


def _save(desk: _Desk, pages: tuple[Page, ...]) -> _Desk:
    try:
        saved = desk.project.save(desk.snapshot.revision, title=desk.snapshot.title, pages=pages)
    except ProjectError as exc:
        raise ViewError(
            ViewErrorCode.CHANGED, ViewStage.STORE, "the notebook could not be saved", cause=str(exc.code)
        ) from exc
    return replace(desk, snapshot=saved)


def _project_revision(desk: _Desk, params: Mapping[str, object]) -> None:
    if params["project_revision"] != desk.snapshot.revision:
        raise ViewError(ViewErrorCode.CHANGED, ViewStage.STORE, "the notebook changed since it was read")


def _create(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    _fields(params, {"page_id", "view", "project_revision"})
    _project_revision(desk, params)
    block = write_view(None, decode_view(params["view"]))
    if all(page.id != params["page_id"] for page in desk.snapshot.pages):
        raise ViewError(ViewErrorCode.MISSING, ViewStage.STORE, "no page has this ID")
    pages = tuple(
        replace(page, blocks=(*page.blocks, block)) if page.id == params["page_id"] else page
        for page in desk.snapshot.pages
    )
    return _open(_save(desk, pages), block.id)


def _expected(view: View, params: Mapping[str, object]) -> None:
    if params["expected_revision"] != view_revision(view):
        raise ViewError(ViewErrorCode.CHANGED, ViewStage.STORE, "the view changed since it was read")


def _replace(desk: _Desk, view_id: str, view: View) -> dict[str, object]:
    pages = tuple(
        replace(page, blocks=tuple(write_view(b, view) if b.id == view_id else b for b in page.blocks))
        for page in desk.snapshot.pages
    )
    return _open(_save(desk, pages), view_id)


def _update(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    _fields(params, {"view_id", "expected_revision", "view"}, frozenset({"expected_state_revision"}))
    view_id = _word(params, "view_id")
    _, _, current = find_view(desk.snapshot.pages, view_id)
    _expected(current, params)
    view = decode_view(params["view"])
    if "expected_state_revision" in params:
        _editing(desk, params, current, view)
    return _replace(desk, view_id, view)


def _refresh_candidate(desk: _Desk, params: Mapping[str, object]) -> tuple[View, View]:
    """Resolve live pins without replacing the view being read."""
    view_id = _word(params, "view_id")
    _, _, current = find_view(desk.snapshot.pages, view_id)
    _expected(current, params)
    sources = []
    for source in current.sources:
        digest = live_digest(desk.project, desk.owner, source)
        if digest is None:
            raise ViewError(ViewErrorCode.SOURCE_MISSING, ViewStage.RESOLVE, "source is unavailable")
        sources.append(Source(source.id, source.kind, source.locator, digest))
    refreshed = replace(current, sources=tuple(sources))
    return current, refreshed


def _refresh_preview(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    _fields(params, {"view_id", "expected_revision"})
    _, candidate = _refresh_candidate(desk, params)
    return _preview(desk, {"view": encode_view(candidate)})


def _refresh(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    """The desktop approves a particular candidate. A later file change needs another review."""
    _fields(params, {"view_id", "expected_revision"}, frozenset({"reviewed_revision"}))
    view_id = _word(params, "view_id")
    current, refreshed = _refresh_candidate(desk, params)
    if "reviewed_revision" in params and _word(params, "reviewed_revision") != view_revision(refreshed):
        raise ViewError(ViewErrorCode.CHANGED, ViewStage.STORE, "source changed after review")
    resolve_all(desk.project, desk.owner, desk.store, refreshed, {})
    return _open(desk, view_id) if refreshed == current else _replace(desk, view_id, refreshed)


def _version(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    _fields(params, {"view_id", "restore_from"})
    try:
        snapshot = desk.project.revision(_word(params, "restore_from"))
    except ProjectError as exc:
        raise ViewError(ViewErrorCode.MISSING, ViewStage.STORE, "no such revision", cause=str(exc.code)) from exc
    _, _, view = find_view(snapshot.pages, _word(params, "view_id"))
    return _preview(desk, {"view": encode_view(view)})


def _delete(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    _fields(params, {"view_id", "expected_revision"})
    view_id = _word(params, "view_id")
    page, _, current = find_view(desk.snapshot.pages, view_id)
    _expected(current, params)
    if any(block_metadata(block).get("parent_id") == view_id for block in page.blocks):
        raise ViewError(ViewErrorCode.HAS_CHILDREN, ViewStage.STORE, "other blocks sit under this view")
    before = desk.snapshot.revision
    pages = tuple(
        replace(p, blocks=tuple(b for b in p.blocks if b.id != view_id)) for p in desk.snapshot.pages
    )
    saved = _save(desk, pages)
    return {"view_id": view_id, "restore_from": before, "project_revision": saved.snapshot.revision}


def _restore(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    """Bring back the view as it was in an earlier project revision."""
    _fields(params, {"view_id", "restore_from", "project_revision"})
    _project_revision(desk, params)
    view_id = _word(params, "view_id")
    try:
        earlier = desk.project.revision(_word(params, "restore_from"))
    except ProjectError as exc:
        raise ViewError(ViewErrorCode.MISSING, ViewStage.STORE, "no such revision", cause=str(exc.code)) from exc
    old_page, old_block, view = find_view(earlier.pages, view_id)
    if any(block.id == view_id for page in desk.snapshot.pages for block in page.blocks):
        return _replace(desk, view_id, view)
    if all(page.id != old_page.id for page in desk.snapshot.pages):
        raise ViewError(ViewErrorCode.MISSING, ViewStage.STORE, "the view's page is gone")
    pages = tuple(
        replace(page, blocks=(*page.blocks, old_block)) if page.id == old_page.id else page
        for page in desk.snapshot.pages
    )
    return _open(_save(desk, pages), view_id)


def _state_get(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    _fields(params, {"view_id"})
    view_id = _word(params, "view_id")
    _, _, view = find_view(desk.snapshot.pages, view_id)
    state = load_state(view, desk.store, view_id)
    return {
        "view_id": view_id, "view_revision": view_revision(view), "actor": OWNER_ACTOR,
        "state_revision": state.revision, "reset": list(state.reset), **encode_state(state),
    }


def _state_set(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    _fields(params, {"view_id", "expected_state_revision", "values", "selected", "runs"})
    view_id = _word(params, "view_id")
    expected = params["expected_state_revision"]
    if type(expected) is not int:
        raise ViewError(ViewErrorCode.STATE_INVALID, ViewStage.STATE, "state revision must be a whole number")
    page, _, view = find_view(desk.snapshot.pages, view_id)
    state = decode_state(
        view, {name: params[name] for name in ("values", "selected", "runs")}, expected,
        offered_runs(view, desk.store, view_id),
    )
    revision = desk.store.write_state(view_id, OWNER_ACTOR, expected, view_revision(view), dump(encode_state(state)))
    return _opened(desk, view_id, page, view, replace(state, revision=revision))


def _send(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    """The exact text and context one message would carry. Sending stays with the thread."""
    _fields(params, {"view_id"})
    view_id = _word(params, "view_id")
    _, _, view = find_view(desk.snapshot.pages, view_id)
    state = load_state(view, desk.store, view_id)
    sources = resolve_all(desk.project, desk.owner, desk.store, view, state.runs)
    chosen = context_selection(desk.project, desk.owner, desk.snapshot, view_id)
    return {
        "payload": selection_payload(view_id, view, state, sources),
        "context": {"kind": "view", "target_id": view_id, "revision": desk.snapshot.revision, **chosen},
    }


def _marker_clear(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    _fields(params, {"view_id", "agent"})
    view_id = _word(params, "view_id")
    if not desk.store.clear_marker(view_id, _word(params, "agent")):
        raise ViewError(ViewErrorCode.ROW_MISSING, ViewStage.STATE, "no marker to clear")
    return _open(desk, view_id)


_PLAN = {"view_id", "action_id", "run"}


def _planned(desk: _Desk, params: Mapping[str, object]):
    view_id, action_id = _word(params, "view_id"), _word(params, "action_id")
    page, _, view = find_view(desk.snapshot.pages, view_id)
    state = load_state(view, desk.store, view_id)
    request = None
    values = state.values
    if params.get("request_id") is not None:
        request = pending_request(desk.store, view_id, action_id, _word(params, "request_id"))
        values = request_values(view, request)
    plan = plan_action(
        desk.project, desk.owner, view_id, view, find_action(view, action_id), values, state.runs, params["run"]
    )
    return page, view, state, request, plan


def _action_preview(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    _fields(params, _PLAN, frozenset({"request_id"}))
    _, _, _, request, plan = _planned(desk, params)
    asked = None if request is None else agent_names(desk.project, desk.owner).get(request.agent, request.agent)
    return {
        "action_id": plan.action.id, "label": plan.action.label, "run": plan.run, **plan.shown,
        "requested_by": asked, "approval_digest": plan.approval_digest,
    }


def _action_start(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    _fields(params, _PLAN | {"approval_digest"}, frozenset({"request_id"}))
    page, view, state, request, plan = _planned(desk, params)
    view_id = _word(params, "view_id")
    started = start_plan(desk.project, desk.owner, desk.store, view_id, plan, params["approval_digest"])
    if request is not None:
        desk.store.close_request(request.id, RequestState.STARTED)
    if isinstance(plan.action, RunCellAction) and started.status == "succeeded":
        shown = replace(
            state,
            values=state.values if request is None else request_values(view, request),
            runs={**state.runs, started.source: started.run},
        )
        revision = desk.store.write_state(
            view_id, OWNER_ACTOR, state.revision, view_revision(view), dump(encode_state(shown))
        )
        state = replace(shown, revision=revision)
    return {"run": started.run, "status": started.status, **_opened(desk, view_id, page, view, state)}


def _request_dismiss(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    _fields(params, {"request_id"})
    desk.store.close_request(_word(params, "request_id"), RequestState.DISMISSED)
    return {"requests": pending_requests(desk.store, elsewhere(desk.project, desk.owner))}


_OPERATIONS: Mapping[str, Callable[[_Desk, Mapping[str, object]], dict[str, object]]] = {
    "list": _list, "get": _get, "preview": _preview, "starter": _starter, "create": _create,
    "version": _version, "refresh_preview": _refresh_preview,
    "update": _update, "refresh": _refresh, "delete": _delete, "restore": _restore,
    "state_get": _state_get, "state_set": _state_set, "send": _send, "marker_clear": _marker_clear,
    "action_preview": _action_preview, "action_start": _action_start, "request_dismiss": _request_dismiss,
}


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    operation = _OPERATIONS.get(action)
    if operation is None:
        raise ViewError(ViewErrorCode.UNKNOWN_ACTION, ViewStage.DECODE, "unknown view operation")
    snapshot = project.read()
    return operation(_Desk(project, owner, snapshot, ViewStore(owner, snapshot.project_id)), params)
