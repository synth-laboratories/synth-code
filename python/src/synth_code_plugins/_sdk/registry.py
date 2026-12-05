"""Typed registration and isolated dispatch for fixture plugins."""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Mapping
from concurrent.futures import Future
from functools import partial
from threading import Event
from types import MappingProxyType
from typing import TypeVar

from .callback_wire import MAX_RENDER_LINE_CHARS, MAX_RENDER_ROWS
from .callbacks import CallbackCache, CallbackState, CallbackWorkers
from .contracts import (
    MAX_CONTEXT_CHARS,
    MAX_PAYLOAD_BYTES,
    Activation,
    ApprovalTier,
    ContractError,
    Health,
    JsonObject,
    Lifecycle,
    Manifest,
    Permission,
    Pin,
    Refusal,
    RefusalCode,
    ToolReceipt,
    ViewSpec,
)
from .lifecycle import Action, PluginLifecycle
from .manifest import load_manifest
from .schemas import SchemaCatalog
from .sources import SourceCapture, SourceProjection
from .surfaces import (
    ContextSnapshot,
    Entrypoints,
    RenderedView,
    RenderRequest,
    display_line,
)

__all__ = ("FixturePlugin", "PluginRegistry")

T = TypeVar("T")


def _read_context(plugin: str, callback: Callable[[], ContextSnapshot]) -> ContextSnapshot:
    snapshot = callback()
    if (
        not isinstance(snapshot, ContextSnapshot)
        or type(snapshot.text) is not str
        or not isinstance(snapshot.health, Health)
    ):
        raise ContractError(
            Refusal(
                RefusalCode.OUTPUT_INVALID,
                plugin,
                "context",
                "expected typed context text and health",
            )
        )
    clean_text = display_line(snapshot.text)
    return ContextSnapshot(clean_text[:MAX_CONTEXT_CHARS], snapshot.health)


def _render_view(
    plugin: str,
    callback: Callable[[RenderRequest], tuple[str, ...]],
    view: ViewSpec,
    sources: dict[str, SourceCapture],
    cursors: dict[str, bytes],
) -> RenderedView:
    request = RenderRequest(
        view,
        MappingProxyType({key: source.snapshot() for key, source in sources.items()}),
        MappingProxyType({key: json.loads(payload) for key, payload in cursors.items()}),
    )
    lines = callback(request)
    if type(lines) is not tuple or len(lines) > MAX_RENDER_ROWS:
        raise ContractError(
            Refusal(
                RefusalCode.OUTPUT_INVALID,
                plugin,
                request.view.id,
                "renderer must return a bounded tuple of lines",
                expected=MAX_RENDER_ROWS,
            )
        )
    if any(type(line) is not str or len(line) > MAX_RENDER_LINE_CHARS for line in lines):
        raise ContractError(
            Refusal(
                RefusalCode.OUTPUT_INVALID,
                plugin,
                request.view.id,
                "renderer line exceeds type or character budget",
                expected=MAX_RENDER_LINE_CHARS,
            )
        )
    return RenderedView(
        tuple(display_line(line) for line in lines),
        tuple((key, source.health) for key, source in request.sources.items()),
    )


class FixturePlugin:
    """One plugin's independent source, tool, cursor, and renderer state."""

    def __init__(
        self,
        manifest: Manifest,
        schemas: SchemaCatalog,
        entrypoints: Entrypoints,
        workers: CallbackWorkers,
    ) -> None:
        self.manifest = manifest
        self._schemas = schemas
        self._lifecycle = PluginLifecycle()
        self._workers = workers
        self._context_cache: CallbackCache[ContextSnapshot] = CallbackCache()
        self._view_caches: dict[str, CallbackCache[RenderedView]] = {}
        self._sources = {
            spec.id: SourceProjection(manifest.id, spec, schemas, self._active)
            for spec in manifest.sources
        }
        self._panels = {spec.id: spec for spec in manifest.panels}
        self._views = {spec.id: spec for spec in manifest.views}
        self._cursors = {spec.id: spec for spec in manifest.cursors}
        self._cursor_values: dict[str, bytes] = {}
        self._verbs = (
            {verb.id: verb for verb in manifest.tool.verbs} if manifest.tool is not None else {}
        )
        declarations = manifest.entrypoints
        self._skill = self._resolve(declarations.skill, entrypoints.skills, "skill")
        self._context = self._resolve(declarations.context, entrypoints.contexts, "context")
        self._render = self._resolve(declarations.renderer, entrypoints.renderers, "renderer")
        self._tool = self._resolve(declarations.tool, entrypoints.tools, "tool")
        self._failures: dict[tuple[str, str], Refusal] = {}
        self._lifecycle.advance(Action.VALIDATE)

    @property
    def state(self) -> Lifecycle:
        if self._lifecycle.serving:
            degraded = bool(
                self._failures
                or isinstance(self._context_cache.collect(), Refusal)
                or any(isinstance(cache.collect(), Refusal) for cache in self._view_caches.values())
                or any(source.refusal is not None for source in self._sources.values())
            )
            self._lifecycle.observe_health(degraded=degraded)
        return self._lifecycle.phase

    def mount(self, grants: Collection[Permission]) -> Refusal | None:
        if not self._lifecycle.permits(Action.MOUNT):
            return self._refusal(
                RefusalCode.INACTIVE, "mount", "mount requires validated or unmounted state"
            )
        missing = self.manifest.permissions.difference(grants)
        if missing:
            return self._refusal(
                RefusalCode.PERMISSION_DENIED, "mount", f"missing grants {sorted(missing)}"
            )
        self._lifecycle.advance(Action.MOUNT)
        return None

    def activate(
        self,
        *,
        workspace_detected: bool = False,
        explicit: bool = False,
    ) -> Refusal | None:
        if not self._lifecycle.permits(Action.ACTIVATE):
            return self._refusal(
                RefusalCode.INACTIVE, "activate", "activation requires mounted state"
            )
        trigger = self.manifest.activation
        if (trigger is Activation.WORKSPACE_DETECT and not workspace_detected) or (
            trigger is Activation.EXPLICIT and not explicit
        ):
            return self._refusal(
                RefusalCode.INACTIVE, "activate", f"activation requires {trigger.value}"
            )
        self._lifecycle.advance(Action.ACTIVATE)
        return None

    def unmount(self) -> None:
        self._lifecycle.advance(Action.UNMOUNT)
        self._failures.clear()
        self._context_cache.cancel()
        self._context_cache = CallbackCache()
        for cache in self._view_caches.values():
            cache.cancel()
        self._view_caches.clear()
        self._cursor_values.clear()
        for source in self._sources.values():
            source.reset_live()

    def skill(self) -> str | None:
        return self._skill if self._active() else None

    def source(self, source_id: str) -> SourceProjection | Refusal:
        if not self._active():
            return self._refusal(
                RefusalCode.INACTIVE, source_id, "source requires an active plugin"
            )
        source = self._sources.get(source_id)
        if source is None:
            return self._refusal(RefusalCode.NOT_FOUND, source_id, "source is not declared")
        return source

    def context(self, revision: int) -> CallbackState[ContextSnapshot]:
        if not self._active() or self._context is None:
            return CallbackState(None, pending=False)
        return self._context_cache.refresh(
            revision,
            lambda cancelled: self._workers.submit(
                self.manifest.id,
                "context",
                partial(_read_context, self.manifest.id, self._context),
                cancelled,
                result_type=ContextSnapshot,
            ),
        )

    def render(self, view_id: str) -> CallbackState[RenderedView]:
        if not self._active():
            return CallbackState(
                self._refusal(
                    RefusalCode.INACTIVE,
                    view_id,
                    "render requires an active plugin",
                ),
                pending=False,
            )
        view = self._views.get(view_id)
        if view is None:
            return CallbackState(
                self._refusal(
                    RefusalCode.NOT_FOUND,
                    view_id,
                    "view is not declared",
                ),
                pending=False,
            )
        assert self._render is not None
        sources = self._panels[view.panel].sources
        key = (
            tuple(self._sources[source_id].revision for source_id in sources),
            tuple(self._cursor_values.get(cursor_id) for cursor_id in view.consumes),
        )
        cache = self._view_caches.get(view_id)
        if cache is None:
            cache = CallbackCache()
            self._view_caches[view_id] = cache
        render = self._render

        def start(cancelled: Event) -> Future[RenderedView | Refusal] | Refusal:
            captured_sources = {
                source_id: self._sources[source_id].capture() for source_id in sources
            }
            captured_cursors = {
                cursor_id: self._cursor_values[cursor_id]
                for cursor_id in view.consumes
                if cursor_id in self._cursor_values
            }
            return self._workers.submit(
                self.manifest.id,
                view_id,
                partial(
                    _render_view, self.manifest.id, render, view, captured_sources, captured_cursors
                ),
                cancelled,
                result_type=RenderedView,
                source_ids=sources,
            )

        return cache.refresh(key, start)

    def await_context(self, revision: int) -> ContextSnapshot | Refusal | None:
        """Collect a bounded result in fixture tests outside any paint loop."""
        state = self.context(revision)
        return self._context_cache.collect(wait=True) if state.pending else state.latest

    def await_render(self, view_id: str) -> RenderedView | Refusal | None:
        """Collect a bounded result in fixture tests outside any paint loop."""
        state = self.render(view_id)
        return self._view_caches[view_id].collect(wait=True) if state.pending else state.latest

    def emit_cursor(self, view_id: str, cursor_id: str, value: JsonObject) -> Refusal | None:
        if not self._active():
            return self._refusal(
                RefusalCode.INACTIVE, view_id, "cursor emission requires an active plugin"
            )
        view = self._views.get(view_id)
        if view is None or cursor_id not in view.emits:
            return self._refusal(
                RefusalCode.NOT_FOUND, view_id, f"view cannot emit cursor {cursor_id!r}"
            )
        spec = self._cursors[cursor_id]
        try:
            encoded = self._schemas.encode(spec.schema_ref, cursor_id, value, MAX_PAYLOAD_BYTES)
        except ContractError as error:
            return error.refusal
        self._cursor_values[cursor_id] = encoded
        return None

    def call_tool(
        self,
        verb_id: str,
        arguments: JsonObject,
        *,
        approval: ApprovalTier = ApprovalTier.READ,
    ) -> ToolReceipt | Refusal:
        if not self._active():
            return self._refusal(RefusalCode.INACTIVE, verb_id, "tool requires an active plugin")
        verb = self._verbs.get(verb_id)
        if verb is None:
            return self._refusal(RefusalCode.NOT_FOUND, verb_id, "tool verb is not declared")
        if verb.approval is not ApprovalTier.READ and approval is not verb.approval:
            return self._refusal(
                RefusalCode.APPROVAL_REQUIRED,
                verb_id,
                "tool verb approval required",
                expected=verb.approval.value,
            )
        try:
            encoded = self._schemas.encode(
                verb.input_schema_ref, verb_id, arguments, MAX_PAYLOAD_BYTES
            )
        except ContractError as error:
            return error.refusal
        return self._invoke(
            "tool",
            verb_id,
            lambda: self._call_tool(verb_id, json.loads(encoded), verb.output_schema_ref),
        )

    def _active(self) -> bool:
        return self._lifecycle.serving

    def _resolve(self, key: str | None, catalog: Mapping[str, T], subject: str) -> T | None:
        if key is None:
            return None
        if key not in catalog:
            raise ContractError(
                self._refusal(
                    RefusalCode.MANIFEST_INVALID,
                    subject,
                    f"entrypoint {key!r} has no fixture binding",
                )
            )
        return catalog[key]

    def _invoke(self, surface: str, subject: str, callback: Callable[[], T]) -> T | Refusal:
        key = (surface, subject)
        try:
            output = callback()
        except ContractError as error:
            self._failures[key] = error.refusal
            return error.refusal
        except Exception as error:  # noqa: BLE001 - third-party callback isolation boundary
            refusal = self._refusal(
                RefusalCode.CALLBACK_FAILED,
                subject,
                f"{surface} callback raised {type(error).__name__}",
            )
            self._failures[key] = refusal
            return refusal
        self._failures.pop(key, None)
        return output

    def _call_tool(
        self, verb_id: str, arguments: JsonObject, output_schema_ref: str
    ) -> ToolReceipt:
        assert self._tool is not None
        receipt = self._tool(verb_id, arguments)
        if not isinstance(receipt, ToolReceipt):
            raise ContractError(
                self._refusal(
                    RefusalCode.OUTPUT_INVALID,
                    verb_id,
                    "tool must return a typed receipt",
                )
            )
        if receipt.pin is not None:
            if (
                not isinstance(receipt.pin, Pin)
                or type(receipt.pin.view_id) is not str
                or type(receipt.pin.source_id) is not str
            ):
                raise ContractError(
                    self._refusal(
                        RefusalCode.OUTPUT_INVALID,
                        verb_id,
                        "tool pin must be a typed source/view link",
                    )
                )
            view = self._views.get(receipt.pin.view_id)
            if view is None or receipt.pin.source_id not in self._panels[view.panel].sources:
                raise ContractError(
                    self._refusal(
                        RefusalCode.OUTPUT_INVALID,
                        verb_id,
                        "pin must bind a declared view to one of its sources",
                    )
                )
        encoded = self._schemas.encode(
            output_schema_ref, verb_id, receipt.result, MAX_PAYLOAD_BYTES
        )
        return ToolReceipt(json.loads(encoded), receipt.pin)

    def _refusal(
        self,
        code: RefusalCode,
        subject: str,
        detail: str,
        expected: str | None = None,
    ) -> Refusal:
        return Refusal(code, self.manifest.id, subject, detail, expected)


class PluginRegistry:
    """Fixture host with a fixed dialect/version catalog and no discovery side effects."""

    def __init__(
        self, dialect_versions: Mapping[str, int], *, callback_timeout_s: float = 1.0
    ) -> None:
        self._dialect_versions = dict(dialect_versions)
        self._plugins: dict[str, FixturePlugin] = {}
        self._workers = CallbackWorkers(callback_timeout_s)

    def close(self) -> None:
        for plugin in self._plugins.values():
            plugin.unmount()
        self._workers.close()

    def register(
        self,
        manifest_toml: str,
        schemas: Mapping[str, JsonObject],
        entrypoints: Entrypoints,
    ) -> FixturePlugin:
        manifest = load_manifest(manifest_toml)
        if manifest.id in self._plugins:
            raise ContractError(
                Refusal(
                    RefusalCode.DUPLICATE_PLUGIN,
                    manifest.id,
                    "plugin.toml",
                    "plugin ID is already registered",
                )
            )
        catalog = SchemaCatalog(manifest.id, schemas)
        for source in manifest.sources:
            expected = self._dialect_versions.get(source.dialect)
            if expected is None:
                raise ContractError(
                    Refusal(
                        RefusalCode.DIALECT_UNKNOWN,
                        manifest.id,
                        source.id,
                        f"unsupported source dialect {source.dialect!r}",
                        actual=source.dialect,
                    )
                )
            if expected != source.dialect_version:
                raise ContractError(
                    Refusal(
                        RefusalCode.DIALECT_VERSION,
                        manifest.id,
                        source.id,
                        "unsupported source dialect version",
                        expected=expected,
                        actual=source.dialect_version,
                    )
                )
            catalog.require(source.schema_ref, source.id)
        for cursor in manifest.cursors:
            catalog.require(cursor.schema_ref, cursor.id)
        if manifest.tool is not None:
            for verb in manifest.tool.verbs:
                catalog.require(verb.input_schema_ref, verb.id)
                catalog.require(verb.output_schema_ref, verb.id)

        plugin = FixturePlugin(manifest, catalog, entrypoints, self._workers)
        self._plugins[manifest.id] = plugin
        return plugin

    def get(self, plugin_id: str) -> FixturePlugin | None:
        return self._plugins.get(plugin_id)
