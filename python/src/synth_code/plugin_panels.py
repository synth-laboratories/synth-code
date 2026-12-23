"""The views of the packages a project has turned on, as panels that every surface can open.

A view is data: the package's code never runs here. The panel shows the last value that an approved read of the
package gave this session, and it leaves the graph when the package is turned off, blocked or removed.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Final

from .block_store import (
    PLUGIN_VIEW,
    BlockStore,
    SurfaceId,
    first_payload,
    is_core_panel,
    is_current,
    surface_id,
)
from .block_view import NO_VALUE
from .blocks import BlockId
from .cells import sanitize_text
from .limits import LIMITS
from .plugin_runtime.active_packages import Activation, ActivePackages, read_activation
from .plugin_sdk.contracts import (
    ClientSurface,
    PluginManifest,
    ViewContract,
    ViewPrimitive,
)
from .surface_graph import (
    ActorKind,
    SurfaceIntent,
    SurfaceKind,
    SurfaceRecord,
    SurfaceRole,
    SurfaceVisibility,
    TrustState,
)
from .swift_panels import render_panel

__all__ = ("PluginView", "read", "sync")

_REMOVED: Final = "plugin_view_removed"
# The space `render_panel` gives each text, in bytes.
_TITLE, _LABEL, _VALUE = 96, 80, 160
_READS: Final = """
    SELECT f.output FROM effects AS e JOIN file_actions AS f ON f.run=e.run AND f.id=e.id
    WHERE e.run=? AND e.phase='succeeded' AND f.action='"plugin_read"' AND f.output IS NOT NULL
        AND json_extract(e.body,'$.binding.package')=? AND json_extract(e.body,'$.binding.revision')=?
        AND json_extract(e.body,'$.binding.tool') IN (SELECT value FROM json_each(?))
    ORDER BY e.cursor DESC LIMIT 1
"""


@dataclass(frozen=True, slots=True)
class _Declared:
    """One view of an enabled package, with the reads that can fill it."""

    package: str
    revision: str
    view: ViewContract
    fields: tuple[str, ...]
    tools: tuple[str, ...]

    @property
    def surface(self) -> SurfaceId:
        # A `swift_panel` name has no slash, so the two can never be one panel.
        named = surface_id(BlockId(f"{self.package}/{self.view.id}"))
        if len(named) <= LIMITS.plugin_host_identity_chars_max:
            return named
        return surface_id(BlockId(f"{self.package}/{hashlib.sha256(self.view.id.encode()).hexdigest()[:16]}"))


@dataclass(frozen=True, slots=True)
class PluginView:
    """One view and what it shows now."""

    surface: SurfaceId
    revision: str
    filled: bool
    panel: Mapping[str, object]


def read(db: sqlite3.Connection, run: str) -> tuple[PluginView, ...] | None:
    """The views of this session's project, or None when its package store cannot be read."""
    held = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    bound = db.execute("SELECT target FROM binding WHERE id=1").fetchone() if "binding" in held else None
    if bound is None:
        return ()
    workspace = Path(bound[0])
    try:
        activation = read_activation(workspace)
        declared = () if activation is None else _declared(workspace, activation)
    except (OSError, ValueError):
        return None
    reads = {"effects", "file_actions"} <= held
    found = [(item, _value(db, run, item) if reads else {}) for item in declared]
    return tuple(PluginView(item.surface, item.revision, bool(value), _panel(item, value)) for item, value in found)


@lru_cache(maxsize=8)
def _declared(workspace: Path, activation: Activation) -> tuple[_Declared, ...]:
    packages = ActivePackages.decode(workspace, activation)
    return tuple(
        _Declared(name, packages.records[name].content_digest, view, fields, tuple(
            tool.id for tool in manifest.tools if tool.output_schema_ref == _schema(manifest, view)))
        for name in sorted(packages.admission.specs) for manifest in (packages.manifests[name],)
        for view in manifest.views if set(view.surfaces) != {ClientSurface.HEADLESS}
        for fields in (_fields(manifest, view),) if fields
    )


def _schema(manifest: PluginManifest, view: ViewContract) -> str:
    return next(source.schema_ref for source in manifest.data_sources if source.id == view.source_id)


def _fields(manifest: PluginManifest, view: ViewContract) -> tuple[str, ...]:
    named = view.fields or tuple(manifest.schemas[_schema(manifest, view)].get("properties", ()))
    return named[:LIMITS.swift_panel_rows]


def _value(db: sqlite3.Connection, run: str, item: _Declared) -> Mapping[str, object]:
    row = db.execute(_READS, (run, item.package, item.revision, json.dumps(item.tools))).fetchone()
    found = None if row is None else json.loads(row[0])
    return found if isinstance(found, dict) else {}


def _panel(item: _Declared, value: Mapping[str, object]) -> dict[str, object]:
    units = dict(item.view.units)
    return {
        "title": _fit(item.view.title, _TITLE), "subtitle": "" if value else "No data yet", "unit": "",
        "style": "metrics" if item.view.primitive is ViewPrimitive.METRICS else "table",
        "rows": [{"label": _fit(_label(name, units.get(name)), _LABEL), "value": _shown(value.get(name))}
                 for name in item.fields],
    }


def _label(name: str, unit: str | None) -> str:
    words = name.replace("_", " ").strip().capitalize() or name
    return f"{words} ({unit})" if unit else words


def _shown(value: object) -> float | int | str:
    match value:
        case bool():
            return "yes" if value else "no"
        case int() | float() if abs(value) <= 1e15:
            return value
        case int() | float():
            return f"{value:g}"
        case str() if value.strip():
            return _fit(value, _VALUE)
        case _:
            return NO_VALUE


def _fit(text: str, size: int) -> str:
    """One line that the panel can hold. The package wrote it, so no control character passes."""
    line = " ".join(sanitize_text(text).split())
    return line if len(line.encode()) <= size else line.encode()[:size - 3].decode(errors="ignore") + "…"


def sync(blocks: BlockStore, views: tuple[PluginView, ...] | None) -> None:
    """One panel for each view, closed until somebody opens it. An unreadable store keeps its panels."""
    if views is None:
        return
    store, wanted = blocks.graph, {view.surface: view for view in views}
    records = {record.surface_id: record for record in store.list_surfaces(include_retired=True)}
    for key, record in records.items():
        if record.is_live and _owned(record) and key not in wanted:
            store.retire_surface(key, reason=_REMOVED)
    for key, view in wanted.items():
        old = records.get(key)
        if old is not None and (not _owned(old) or not old.is_live and _closed(old, view)):
            continue
        _draw(blocks, old, view)


def _owned(record: SurfaceRecord) -> bool:
    return is_core_panel(record) and record.payload["managed_by"] == PLUGIN_VIEW


def _closed(old: SurfaceRecord, view: PluginView) -> bool:
    """The person closed this view of this revision. Another revision is another panel."""
    return old.payload["revision"] == view.revision and f"retired:{_REMOVED}" not in old.diagnostics


def _draw(blocks: BlockStore, old: SurfaceRecord | None, view: PluginView) -> None:
    title, summary = str(view.panel["title"]), str(view.panel["subtitle"])
    native = {name: view.panel[name] for name in ("subtitle", "unit", "style", "rows")}
    payload = {"managed_by": PLUGIN_VIEW, "revision": view.revision, "filled": view.filled,
               "inline_html": render_panel(view.panel), "native_panel": native}
    if old is None or not old.is_live:
        blocks.graph.register_surface(
            surface_id=view.surface, title=title, summary=summary, kind=SurfaceKind.LOCAL_APP, owner_role="core",
            active_host="mac_pill", replace_retired=old is not None, actor_kind=ActorKind.SYSTEM,
            payload=first_payload(view.surface, title, payload), trust_state=TrustState.COMPILED_ONLY,
            intent=SurfaceIntent(visibility=SurfaceVisibility.HIDDEN_WARM, role=SurfaceRole.POPUP,
                                 anchor="beside_pill"),
        )
        return
    held = old.to_dict()["payload"]
    if old.title != title or not is_current(old) or any(held.get(name) != value for name, value in payload.items()):
        blocks.replace_panel(view.surface, title=title, summary=summary, payload=payload)
