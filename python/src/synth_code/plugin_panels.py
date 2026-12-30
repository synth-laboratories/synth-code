"""The views of the packages a project has turned on, as panels that every surface can open.

A view is data: the package's code never runs here. The panel shows the last value that an approved read of the
package gave this session, and it leaves the graph when the package is turned off, blocked or removed.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Final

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

if TYPE_CHECKING:
    from .client import Client
    from .plugin_events import MountedRoute
    from .plugin_events.mounted import ProjectionReader
    from .plugin_sdk import EventLedger
    from .surface_graph import SurfaceGraphStore

__all__ = (
    "PluginView", "attach_projection", "forget_projection", "has_projection", "mount_projection",
    "offer_projection", "read", "remember_projection", "sync",
)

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
    from_event: bool = False


@dataclass(slots=True, eq=False)
class _Mount:
    client: Client
    route: MountedRoute
    reader: ProjectionReader
    view: str
    activation: Activation
    owner: Mapping[str, object]
    authority: str
    journal: Path
    identity: tuple[int, int]
    live: bool = True

    def value(self, db: sqlite3.Connection, item: _Declared, activation: Activation) -> Mapping[str, object]:
        if (not self.live or activation != self.activation or self.client.viewer is not None
                or self.client.run != self.route.scope.session):
            return {}
        if str(self.journal) != db.execute("PRAGMA database_list").fetchone()[2]:
            return {}
        try:
            info = self.journal.lstat()
            if (info.st_dev, info.st_ino) != self.identity or self.client.companion("status") != self.owner:
                return {}
            from .plugin_sdk.core_authority import core_authority

            store = self.route.workspace / ".synth/plugins"
            if core_authority(store) != self.authority:
                return {}
            value = self.reader.current(self.route, item.revision)
            if core_authority(store) != self.authority or read_activation(self.route.workspace) != activation:
                return {}
            return value if self.live and value is not None else {}
        except (OSError, ValueError, sqlite3.Error):
            # A revoked, closed or invalid binding has no authority to display its previous value.
            return {}


# A terminal uses a pool for reads. A mount belongs to an owner journal and run,
# never to whichever thread happens to render the next frame.
_MOUNTS: dict[tuple[Path, str, str, str], _Mount] = {}
_LOCK = Lock()


def _choice(client: Client) -> Path:
    from .memory_paths import HOME_ENV

    named = os.environ.get(HOME_ENV, "").strip()
    home = Path(named).expanduser() if named else Path.home() / ".synth-code"
    tag = hashlib.sha256(os.fsencode(client.state.resolve()) + b"\0" + client.run.encode()).hexdigest()
    return home / "event-panels" / (tag + ".json")


def remember_projection(client: Client, route: MountedRoute, ledger: EventLedger, view: str) -> None:
    """Owner action. Choose one enrolled projection for this thread across client restarts.

    A saved preference cannot enroll, dispatch or open a panel. Only a visible panel
    may reattach. A changed owner, approval, package or ledger needs a new choice.
    """
    from .plugin_events.saved import choose

    mount = _validate(client, route, ledger, view)
    choose(_choice(client), mount)


def offer_projection(client: Client, route: MountedRoute, ledger: EventLedger, view: str) -> str:
    """Offer an enrolled projection to this thread's owner without selecting or displaying it."""
    from .plugin_events.saved import choose

    mount = _validate(client, route, ledger, view)
    return choose(_choice(client).with_suffix(".offer"), mount)


def attach_projection(client: Client, block: str, offer: str) -> None:
    """Select one host-issued offer and open its existing panel. Never enroll or dispatch."""
    from .client import bound_workspace
    from .plugin_events.saved import accept
    from .plugin_sdk import EventDenied
    from .surface_graph import SurfaceGraphStore
    from .surface_runtime import refresh_session_panels

    if client.viewer is not None:
        raise EventDenied("wrong_panel_session")
    workspace = bound_workspace(client)
    activation = read_activation(workspace)
    if activation is None:
        raise EventDenied("package_off")
    item = next((i for i in _declared(workspace, activation) if f"{i.package}/{i.view.id}" == block), None)
    if item is None:
        raise EventDenied("unknown_panel")
    root = refresh_session_panels(client)
    if root is None:
        raise EventDenied("unknown_panel")
    graph = SurfaceGraphStore(root / "graph.json")
    record = graph.get_surface(item.surface)
    if not record.is_live or not _owned(record) or record.payload.get("revision") != item.revision:
        raise EventDenied("wrong_panel_revision")
    accept(_choice(client), client, workspace, activation, (item.package, item.view.id),
           item.revision, offer, lambda: graph.show_surface(item.surface))
    refresh_session_panels(client)


def forget_projection(client: Client) -> None:
    """Owner action. Detach the saved panel without modifying the event journal."""
    from .plugin_events.saved import forget
    from .plugin_sdk import EventDenied
    from .surface_runtime import refresh_session_panels

    if client.viewer is not None:
        raise EventDenied("wrong_panel_session")
    forget(_choice(client))
    refresh_session_panels(client)


def has_projection(client: Client, blocks: tuple[str, ...]) -> bool:
    """Refresh only an open event panel, at the block pane's existing poll interval."""
    if client.viewer is not None or not blocks:
        return False
    if any("/" in name for name in blocks) and _choice(client).is_file():
        from .plain_file import decode
        from .plain_file import read as read_choice

        try:
            saved = decode(read_choice(_choice(client)) or b"{}")
            if f"{saved['package']}/{saved['view']}" in blocks:
                return True
        except (OSError, ValueError, KeyError):
            return True
    with _LOCK:
        return any(m.live and m.client.state == client.state and m.route.scope.session == client.run
                   and f"{m.route.package}/{m.view}" in blocks for m in _MOUNTS.values())


@contextmanager
def mount_projection(client: Client, route: MountedRoute, ledger: EventLedger, view: str) -> Iterator[None]:
    """Attach one owner-approved, read-only projection for this client context.

    No user identity, cursor, data or ledger path is accepted from a plugin. A new
    process can opt into persistent display with remember_projection instead.
    """
    from .plugin_sdk import EventDenied
    from .surface_runtime import refresh_session_panels

    mount = _validate(client, route, ledger, view)
    journal = mount.journal
    key = (journal, client.run, route.package, view)
    with _LOCK:
        if key in _MOUNTS:
            raise EventDenied("panel_already_mounted")
        if any(m.journal == journal and m.route.scope.session == client.run
               and m.route.scope.principal != route.scope.principal for m in _MOUNTS.values()):
            raise EventDenied("wrong_panel_principal")
        _MOUNTS[key] = mount
    try:
        yield
    finally:
        with _LOCK:
            mount.live = False
            del _MOUNTS[key]
        refresh_session_panels(client)


def _validate(client: Client, route: MountedRoute, ledger: EventLedger, view: str) -> _Mount:
    from .plugin_events.mounted import ProjectionReader
    from .plugin_sdk import EventDenied
    from .plugin_sdk.core_authority import core_authority

    if client.viewer is not None or client.run != route.scope.session or route.role is not None:
        raise EventDenied("wrong_panel_session")
    authority = core_authority(route.workspace / ".synth/plugins")
    if authority is None:
        raise EventDenied("unavailable_panel_owner")
    owner = client.companion("status")
    if owner.get("status") != "unbound" and not (
        owner.get("status") == "active" and owner.get("run") == client.run and owner.get("generation")
    ):
        raise EventDenied("unavailable_panel_owner")
    if Path(client.send("describe")["target"]) != route.workspace:
        raise EventDenied("wrong_panel_workspace")
    activation = read_activation(route.workspace)
    if activation is None:
        raise EventDenied("package_off")
    active = ActivePackages.decode(route.workspace, activation)
    if route.package not in active.admission.specs:
        raise EventDenied("package_off")
    manifest = active.manifests[route.package]
    schemas = {p.state_schema_ref for p in manifest.projections if p.id == route.handler}
    if not any(v.id == view and _schema(manifest, v) in schemas for v in manifest.views):
        raise EventDenied("wrong_panel_schema")
    route.current(ledger, active.records[route.package].content_digest)
    journal = client.state.resolve() / "journal.sqlite"
    info = journal.lstat()
    return _Mount(client, route, ProjectionReader.capture(ledger), view, activation, owner, authority, journal,
                   (info.st_dev, info.st_ino))


def read(db: sqlite3.Connection, run: str, *, client: Client | None = None,
         graph: SurfaceGraphStore | None = None) -> tuple[PluginView, ...] | None:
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
    journal = Path(db.execute("PRAGMA database_list").fetchone()[2])
    with _LOCK:
        mounts = {(package, view): m for (path, session, package, view), m in _MOUNTS.items()
                  if session == run and path == journal and m.route.workspace == workspace}
    saved = None
    if (client is not None and client.viewer is None and client.run == run and graph is not None
            and declared and not mounts and journal == client.state.resolve() / "journal.sqlite"
            and _choice(client).is_file()):
        opened = {r.surface_id for r in graph.list_surfaces()
                  if r.is_live and _owned(r) and r.intent.visibility is SurfaceVisibility.VISIBLE}
        visible = {(i.package, i.view.id): i.revision for i in declared if i.surface in opened}
        if visible:
            from .plugin_events.saved import current

            saved = current(_choice(client), client, workspace, activation, visible)
    found = []
    for item in declared:
        mount = mounts.get((item.package, item.view.id))
        selected = saved is not None and saved[0] == (item.package, item.view.id)
        if selected:
            value = saved[1]
        elif mount is not None:
            value = mount.value(db, item, activation)
        else:
            value = _value(db, run, item) if reads else {}
        found.append(PluginView(item.surface, item.revision, bool(value), _panel(item, value), selected or mount is not None))
    return tuple(found)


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
        # Unreadable settings cannot extend an event grant. Ordinary read panels
        # retain the existing last-known-good behavior.
        for record in blocks.graph.list_surfaces():
            if record.is_live and _owned(record) and record.payload.get("event_projection"):
                blocks.graph.retire_surface(record.surface_id, reason=_REMOVED)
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
    payload = {"managed_by": PLUGIN_VIEW, "revision": view.revision, "filled": view.filled, "event_projection": view.from_event,
               "inline_html": render_panel(view.panel), "native_panel": native}
    if old is None or not old.is_live:
        blocks.opened(blocks.graph.register_surface(
            surface_id=view.surface, title=title, summary=summary, kind=SurfaceKind.LOCAL_APP, owner_role="core",
            active_host="mac_pill", replace_retired=old is not None, actor_kind=ActorKind.SYSTEM,
            payload=first_payload(view.surface, title, payload), trust_state=TrustState.COMPILED_ONLY,
            intent=SurfaceIntent(visibility=SurfaceVisibility.HIDDEN_WARM, role=SurfaceRole.POPUP,
                                 anchor="beside_pill"),
        ))
        return
    held = old.to_dict()["payload"]
    if old.title != title or not is_current(old) or any(held.get(name) != value for name, value in payload.items()):
        blocks.replace_panel(view.surface, title=title, summary=summary, payload=payload)
