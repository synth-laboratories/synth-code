"""A person's private view state, agent markers and the exact text a selection sends."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .limits import LIMITS
from .notebook_project import NotebookProject, ProjectSnapshot
from .notebook_views_codec import view_revision
from .notebook_views_document import find_view, strict_json
from .notebook_views_evaluate import Values, decode_values, encode_row
from .notebook_views_schema import (
    COLUMNS,
    Scalar,
    Source,
    SourceKind,
    View,
    ViewError,
    ViewErrorCode,
    ViewStage,
)
from .notebook_views_sources import Resolved, SourceState, live_digest, resolve
from .notebook_views_store import OWNER_ACTOR, Marker, ViewStore, dump

__all__ = (
    "ViewState",
    "context_selection",
    "decode_state",
    "encode_markers",
    "encode_state",
    "load_state",
    "offered_runs",
    "place_marker",
    "resolve_all",
    "selection_payload",
    "with_runs",
)

_SELECTED_MAX = LIMITS.notebook_views_state_selected_max
_TEXT_MAX = LIMITS.notebook_views_state_text_max


@dataclass(frozen=True, slots=True)
class ViewState:
    """``reset`` names controls whose saved value a newer view revision no longer allows."""

    revision: int
    values: Values
    selected: tuple[tuple[str, str], ...]
    runs: Mapping[str, str]
    reset: tuple[str, ...] = ()


def _invalid(detail: str) -> ViewError:
    return ViewError(ViewErrorCode.STATE_INVALID, ViewStage.STATE, detail)


def decode_state(view: View, raw: Mapping[str, object], revision: int, offered: Mapping[str, frozenset[str]]) -> ViewState:
    """``offered`` lists the runs each cell source may show."""
    if set(raw) != {"values", "selected", "runs"}:
        raise _invalid("state fields must be values, selected and runs")
    sources = {source.id for source in view.sources}
    selected = raw["selected"]
    if not isinstance(selected, list) or len(selected) > _SELECTED_MAX:
        raise _invalid(f"at most {_SELECTED_MAX} rows can be selected")
    pairs: list[tuple[str, str]] = []
    for item in selected:
        if not isinstance(item, list) or len(item) != 2 or not all(isinstance(part, str) for part in item):
            raise _invalid("a selected row is a source and a row key")
        if item[0] not in sources:
            raise _invalid("a selected row belongs to an unknown source")
        pairs.append((item[0], item[1]))
    if len(set(pairs)) != len(pairs):
        raise _invalid("a row is selected twice")
    runs = raw["runs"]
    if not isinstance(runs, dict) or any(run not in offered.get(name, frozenset()) for name, run in runs.items()):
        raise _invalid("a run does not belong to this view")
    return ViewState(revision, decode_values(view, raw["values"]), tuple(pairs), dict(runs))


def encode_state(state: ViewState) -> dict[str, object]:
    return {
        "values": dict(state.values), "selected": [list(pair) for pair in state.selected], "runs": dict(state.runs),
    }


def offered_runs(view: View, store: ViewStore, view_id: str) -> dict[str, frozenset[str]]:
    actions = {action.id: action.source for action in view.actions}
    offered = {s.id: {s.locator} for s in view.sources if s.kind is SourceKind.CELL_OUTPUT}
    for run in store.runs(view_id):
        source = actions.get(run.action)
        if source in offered:
            offered[source].add(run.run)
    return {name: frozenset(runs) for name, runs in offered.items()}


def load_state(view: View, store: ViewStore, view_id: str) -> ViewState:
    saved = store.state(view_id, OWNER_ACTOR)
    if saved is None:
        return ViewState(0, decode_values(view, {}), (), {})
    body = strict_json(saved.body)
    assert isinstance(body, dict)
    offered = offered_runs(view, store, view_id)
    if saved.view_revision == view_revision(view):
        return decode_state(view, body, saved.state_revision, offered)
    return _carry(view, body, saved.state_revision, offered)


def _carry(view: View, body: dict, revision: int, offered: Mapping[str, frozenset[str]]) -> ViewState:
    """A new view revision keeps each saved choice it still allows and names the rest."""
    known = {control.id for control in view.controls}
    sources = {source.id for source in view.sources}
    kept: dict[str, Scalar | None] = {}
    reset = []
    for name, value in body["values"].items():
        if name not in known:
            continue
        try:
            kept[name] = decode_values(view, {name: value})[name]
        except ViewError:
            reset.append(name)
    return ViewState(
        revision, decode_values(view, kept),
        tuple((source, key) for source, key in body["selected"] if source in sources),
        {name: run for name, run in body["runs"].items() if run in offered.get(name, frozenset())},
        tuple(sorted(reset)),
    )


def with_runs(project: NotebookProject, owner: Path, view: View, runs: Mapping[str, str]) -> tuple[Source, ...]:
    """The view's sources, with a chosen run in place of the one it was saved with."""
    sources = []
    for source in view.sources:
        run = runs.get(source.id, source.locator)
        if run == source.locator:
            sources.append(source)
            continue
        chosen = Source(source.id, source.kind, run, source.digest)
        digest = live_digest(project, owner, chosen)
        assert digest is not None
        sources.append(Source(source.id, source.kind, run, digest))
    return tuple(sources)


def resolve_all(
    project: NotebookProject, owner: Path, store: ViewStore, view: View, runs: Mapping[str, str]
) -> dict[str, Resolved]:
    return {s.id: resolve(project, owner, store, s) for s in with_runs(project, owner, view, runs)}


def encode_markers(store: ViewStore, view_id: str, sources: Mapping[str, Resolved]) -> list[dict[str, object]]:
    """A marker keeps its row key. It is outdated once the data it pointed at has changed."""
    result = []
    for marker in store.markers(view_id):
        resolved = sources.get(marker.source)
        rows = () if resolved is None or resolved.rows is None else resolved.rows
        result.append({
            "agent": marker.agent, "source": marker.source, "key": marker.row_key,
            "present": any(row.key == marker.row_key for row in rows),
            "current": resolved is not None and resolved.source.digest == marker.digest
            and resolved.state in {SourceState.CURRENT, SourceState.INPUTS_CHANGED},
        })
    return result


def place_marker(store: ViewStore, view_id: str, agent: str, resolved: Resolved, key: str) -> None:
    if resolved.rows is None or all(row.key != key for row in resolved.rows):
        raise ViewError(ViewErrorCode.ROW_MISSING, ViewStage.STATE, "no row has this key")
    store.put_marker(view_id, Marker(agent, resolved.source.id, resolved.source.digest, key))


def selection_payload(
    view_id: str, view: View, state: ViewState, sources: Mapping[str, Resolved]
) -> dict[str, object]:
    """Exactly what leaves the view: the chosen rows, the filters and each source's digest."""
    if not state.selected:
        raise ViewError(ViewErrorCode.SELECTION_EMPTY, ViewStage.SEND, "no rows are selected")
    groups = []
    for source_id in dict.fromkeys(source for source, _ in state.selected):
        resolved = sources[source_id]
        rows = {row.key: row for row in resolved.rows or ()}
        keys = [key for source, key in state.selected if source == source_id]
        gone = [key for key in keys if key not in rows]
        if gone:
            raise ViewError(ViewErrorCode.SELECTION_STALE, ViewStage.SEND, f"{len(gone)} selected rows are gone")
        columns = tuple(COLUMNS[resolved.source.kind])
        groups.append({
            "source": source_id, "kind": str(resolved.source.kind), "from": resolved.source.locator,
            "digest": resolved.source.digest, "state": str(resolved.state), "split": resolved.split,
            "total": len(rows), "rows": [encode_row(rows[key], columns) for key in keys],
        })
    payload = {
        "view": view.title, "view_id": view_id, "view_revision": view_revision(view),
        "values": dict(state.values), "selection": groups,
    }
    if len(dump(payload)) > _TEXT_MAX:
        raise ViewError(ViewErrorCode.SELECTION_TOO_LARGE, ViewStage.SEND, f"a selection may hold {_TEXT_MAX} characters")
    return payload


def context_selection(project: NotebookProject, owner: Path, snapshot: ProjectSnapshot, view_id: str) -> dict[str, object]:
    """The thread selection for a view, rebuilt from the saved state each time it is checked."""
    _, _, view = find_view(snapshot.pages, view_id)
    store = ViewStore(owner, snapshot.project_id)
    state = load_state(view, store, view_id)
    payload = selection_payload(view_id, view, state, resolve_all(project, owner, store, view, state.runs))
    return {
        "excerpt": dump(payload),
        "filters": {"view_revision": view_revision(view), "state_revision": state.revision},
    }
