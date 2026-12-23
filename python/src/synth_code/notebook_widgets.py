"""Small tools written by an agent, as their owner uses them: read, save, run, use, stop, restore.

Owner surface. Agents read and propose through ``notebook_widgets_agent``; nothing here is a tool of theirs.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from .limits import LIMITS
from .notebook_history import history_list
from .notebook_project import Block, NotebookProject, Page, ProjectError, ProjectSnapshot
from .notebook_views import render
from .notebook_views_evaluate import decode_values
from .notebook_views_schema import Source, ViewError
from .notebook_views_sources import Resolved, live_digest
from .notebook_views_state import resolve_all
from .notebook_views_store import ViewStore
from .notebook_widget_runtime import WidgetPanels, WidgetRuntime, widget_panels
from .notebook_widgets_schema import (
    Widget,
    WidgetError,
    WidgetErrorCode,
    WidgetStage,
    code_revision,
    decode_widget,
    encode_widget,
    find_widget,
    holds_widget,
    read_widget,
    script_keys,
    widget_revision,
    write_widget,
)

__all__ = ("handle", "opened", "resolved_sources")


@dataclass(frozen=True, slots=True)
class _Desk:
    project: NotebookProject
    owner: Path
    snapshot: ProjectSnapshot

    def runtime(self, widget_id: str, widget: Widget) -> WidgetRuntime:
        return WidgetRuntime(self.owner, self.snapshot.project_id, widget_id, widget)


def _fields(params: Mapping[str, object], *names: str) -> tuple[str, ...]:
    """Every text field of a request, in order. ``call`` is the one field that is not text."""
    if params.keys() != set(names):
        raise WidgetError(WidgetErrorCode.INVALID, WidgetStage.DECODE, "unexpected request fields")
    values = tuple(params[name] for name in names if name not in ("widget", "call"))
    for value in values:
        if not isinstance(value, str) or not 0 < len(value) <= LIMITS.notebook_relative_path_chars_max or "\0" in value:
            raise WidgetError(WidgetErrorCode.INVALID, WidgetStage.DECODE, "a request field must be text")
    return values  # type: ignore[return-value]


def resolved_sources(project: NotebookProject, owner: Path, project_id: str, widget: Widget) -> dict[str, Resolved]:
    return dict(resolve_all(project, owner, ViewStore(owner, project_id), widget.data, {}))


def opened(
    project: NotebookProject, owner: Path, snapshot: ProjectSnapshot, widget_id: str,
    show: Callable[[WidgetRuntime, WidgetPanels | None], dict[str, object]],
) -> dict[str, object]:
    """A widget with its data's state, its run's state and its panels."""
    page, _, widget = find_widget(snapshot.pages, widget_id)
    sources = resolved_sources(project, owner, snapshot.project_id, widget)
    shown = show(WidgetRuntime(owner, snapshot.project_id, widget_id, widget), widget_panels(widget, sources))
    return {
        "widget_id": widget_id, "page_id": page.id, "project_revision": snapshot.revision,
        "widget": encode_widget(widget), "widget_revision": widget_revision(widget),
        "code_revision": code_revision(widget),
        "sources": render(widget.data, sources, decode_values(widget.data, {}))["sources"], **shown,
    }


def _open(
    desk: _Desk, widget_id: str,
    show: Callable[[WidgetRuntime, WidgetPanels | None], dict[str, object]] = WidgetRuntime.show,
) -> dict[str, object]:
    return opened(desk.project, desk.owner, desk.snapshot, widget_id, show)


def _present(panels: WidgetPanels | None) -> WidgetPanels:
    if panels is None:
        raise WidgetError(WidgetErrorCode.DATA_UNAVAILABLE, WidgetStage.RUN, "a source of this widget cannot be read")
    return panels


def _list(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    _fields(params)
    widgets = []
    for page in desk.snapshot.pages:
        for block in page.blocks:
            if not holds_widget(block):
                continue
            entry = {"widget_id": block.id, "page_id": page.id, "page": page.title, "title": block.text}
            try:
                widget = read_widget(block)
            except (WidgetError, ViewError) as exc:
                widgets.append({**entry, "widget_revision": None, "code_revision": None, "state": None,
                                "error": str(exc.code)})
                continue
            read = {**entry, "widget_revision": widget_revision(widget), "code_revision": code_revision(widget)}
            try:
                widgets.append({**read, "state": str(desk.runtime(block.id, widget).state), "error": None})
            except WidgetError as exc:
                widgets.append({**read, "state": None, "error": str(exc.code)})
    return {"widgets": widgets}


def _get(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    (widget_id,) = _fields(params, "widget_id")
    return _open(desk, widget_id)


def _preview(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    """A widget nobody saved yet: its panels with their rows, and the keys its script names. Nothing runs or is kept."""
    if params.keys() != {"widget"}:
        raise WidgetError(WidgetErrorCode.INVALID, WidgetStage.DECODE, "unexpected request fields")
    widget = decode_widget(params["widget"])
    sources = resolved_sources(desk.project, desk.owner, desk.snapshot.project_id, widget)
    # No saved widget has this ID, so no earlier approval can be read for it.
    shown = desk.runtime("preview:" + code_revision(widget), widget).peek(widget_panels(widget, sources))
    found = script_keys(widget.script)
    return {
        "widget": encode_widget(widget), "limits": shown["limits"], "panels": shown["panels"],
        "sources": render(widget.data, sources, decode_values(widget.data, {}))["sources"],
        "keys": [{"keys": key, "title": title} for key, title in found.named], "keys_unread": found.unread,
    }


def _run(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    widget_id, approved = _fields(params, "widget_id", "code_revision")
    return _open(desk, widget_id, lambda runtime, panels: runtime.start(approved, _present(panels)))


def _stop(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    (widget_id,) = _fields(params, "widget_id")

    def stop(runtime: WidgetRuntime, panels: WidgetPanels | None) -> dict[str, object]:
        runtime.stop()
        return runtime.show(panels)

    return _open(desk, widget_id, stop)


def _call(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    widget_id, panel = _fields(params, "widget_id", "panel", "call")
    return _open(desk, widget_id, lambda runtime, panels: runtime.call(panel, params["call"], _present(panels)))


def _press(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    widget_id, keys = _fields(params, "widget_id", "keys")
    return _open(desk, widget_id, lambda runtime, panels: runtime.press(keys, _present(panels)))


def _send(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    """The proposed message, for the composer. Sending stays with the thread and its person."""
    widget_id, panel = _fields(params, "widget_id", "panel")
    _, _, widget = find_widget(desk.snapshot.pages, widget_id)
    # Only a running tool has a message, and only the person runs one.
    words = desk.runtime(widget_id, widget).draft(panel)
    return {
        "payload": f"I ran the tool “{widget.title}”. Its message:\n{words}",
        "context": {"kind": "block", "target_id": widget_id, "revision": desk.snapshot.revision},
    }


def _save(desk: _Desk, pages: tuple[Page, ...]) -> _Desk:
    try:
        saved = desk.project.save(desk.snapshot.revision, title=desk.snapshot.title, pages=pages)
    except ProjectError as exc:
        raise WidgetError(
            WidgetErrorCode.CHANGED, WidgetStage.STORE, "the notebook could not be saved", cause=str(exc.code)
        ) from exc
    return replace(desk, snapshot=saved)


def _put(desk: _Desk, page_id: str, block: Block) -> dict[str, object]:
    """Save the block in place, or at the end of its page when the page no longer has it."""
    page = next((page for page in desk.snapshot.pages if page.id == page_id), None)
    if page is None:
        raise WidgetError(WidgetErrorCode.MISSING, WidgetStage.STORE, "no page has this ID")
    if any(held.id == block.id for held in page.blocks):
        blocks = tuple(block if held.id == block.id else held for held in page.blocks)
    else:
        blocks = (*page.blocks, block)
    pages = tuple(replace(item, blocks=blocks) if item.id == page_id else item for item in desk.snapshot.pages)
    return _open(_save(desk, pages), block.id)


def _create(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    page_id, revision = _fields(params, "page_id", "widget", "project_revision")
    _unchanged(desk, revision)
    return _put(desk, page_id, write_widget(None, decode_widget(params["widget"])))


def _unchanged(desk: _Desk, revision: str) -> None:
    if revision != desk.snapshot.revision:
        raise WidgetError(WidgetErrorCode.CHANGED, WidgetStage.STORE, "the notebook changed since it was read")


def _expected(desk: _Desk, widget_id: str, expected: str) -> tuple[Page, Block, Widget]:
    found = find_widget(desk.snapshot.pages, widget_id)
    if expected != widget_revision(found[2]):
        raise WidgetError(WidgetErrorCode.CHANGED, WidgetStage.STORE, "the widget changed since it was read")
    return found


def _update(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    widget_id, expected = _fields(params, "widget_id", "expected_revision", "widget")
    page, block, _ = _expected(desk, widget_id, expected)
    return _put(desk, page.id, write_widget(block, decode_widget(params["widget"])))


def _refresh(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    """Pin the widget to the live data. The code is the same, so a running widget keeps running."""
    widget_id, expected = _fields(params, "widget_id", "expected_revision")
    page, block, widget = _expected(desk, widget_id, expected)
    sources = []
    for source in widget.data.sources:
        digest = live_digest(desk.project, desk.owner, source)
        if digest is None:
            raise WidgetError(WidgetErrorCode.DATA_UNAVAILABLE, WidgetStage.STORE, "a source of this widget cannot be read")
        sources.append(Source(source.id, source.kind, source.locator, digest))
    refreshed = replace(widget, data=replace(widget.data, sources=tuple(sources)))
    # A file that no longer reads as this kind of source must not replace a working pin.
    resolved_sources(desk.project, desk.owner, desk.snapshot.project_id, refreshed)
    return _open(desk, widget_id) if refreshed == widget else _put(desk, page.id, write_widget(block, refreshed))


def _versions(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    """Each different definition this widget has had, oldest first, with a notebook revision that holds it."""
    (widget_id,) = _fields(params, "widget_id")
    versions: dict[str, dict[str, object]] = {}
    history = history_list(desk.project)
    for row in history["revisions"]:
        for page in desk.project.revision(row["revision"]).pages:
            for block in page.blocks:
                if block.id == widget_id and holds_widget(block):
                    widget = read_widget(block)
                    versions.setdefault(widget_revision(widget), {
                        "widget_revision": widget_revision(widget), "code_revision": code_revision(widget),
                        "restore_from": row["revision"], "saved_at": row["timestamp"], "title": widget.title,
                    })
    return {"widget_id": widget_id, "versions": list(versions.values()), "truncated": history["truncated"]}


def _restore(desk: _Desk, params: Mapping[str, object]) -> dict[str, object]:
    """Bring back an earlier version. It is stopped until its owner runs that code."""
    widget_id, restore_from, revision = _fields(params, "widget_id", "restore_from", "project_revision")
    _unchanged(desk, revision)
    try:
        earlier = desk.project.revision(restore_from)
    except ProjectError as exc:
        raise WidgetError(WidgetErrorCode.MISSING, WidgetStage.STORE, "no such revision", cause=str(exc.code)) from exc
    page, block, _ = find_widget(earlier.pages, widget_id)
    holder = next((item for item in desk.snapshot.pages if any(b.id == widget_id for b in item.blocks)), page)
    return _put(desk, holder.id, block)


_OPERATIONS: Mapping[str, Callable[[_Desk, Mapping[str, object]], dict[str, object]]] = {
    "list": _list, "get": _get, "preview": _preview, "create": _create, "update": _update, "refresh": _refresh,
    "versions": _versions, "restore": _restore, "run": _run, "stop": _stop, "call": _call, "press": _press,
    "send": _send,
}


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    operation = _OPERATIONS.get(action)
    if operation is None:
        raise WidgetError(WidgetErrorCode.UNKNOWN_ACTION, WidgetStage.DECODE, "unknown widget operation")
    return operation(_Desk(project, owner, project.read()), params)
