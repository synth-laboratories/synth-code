"""Headless local plugin discovery, isolated loading, reload without duplicate hooks, and undo."""

from __future__ import annotations

import hashlib
import importlib.util
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from .contracts import (
    ApprovalTier,
    Capability,
    JsonObject,
    PluginManifest,
    SdkErrorCode,
    SdkValidationError,
)
from .job_contracts import ToolPin, check_tool_limits
from .manifest import load_plugin_manifest
from .schemas import (
    RpcCallReceipt,
    SchemaCatalog,
    TypedRpcBoundary,
    assert_no_private_sdk_imports,
)

__all__ = (
    "DiscoveredPlugin",
    "LocalPluginHost",
    "PluginContext",
    "PluginLoadReceipt",
    "PluginScope",
    "TriggerDeliveryReceipt",
    "compute_plugin_tree_digest",
    "discover_plugins",
)

ToolHandler = Callable[[JsonObject], JsonObject]
TriggerHandler = Callable[[JsonObject], Mapping[str, Any] | None]
EvaluatorHandler = Callable[[JsonObject], JsonObject]
ProjectionHandler = Callable[[JsonObject], JsonObject]
CleanupCallback = Callable[[], None]

_DEDUPE_WINDOW = 512
_MAX_HEADLESS_TEMPLATE_CHARS = 1024
_MAX_HEADLESS_VALUE_CHARS = 1024
_MAX_HEADLESS_RENDER_CHARS = 2048
_SAFE_PLACEHOLDER_KEY_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$")
_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_FORBIDDEN_CONTROL_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]"
)


def _sanitize_headless_text(value: str, *, max_chars: int) -> str:
    cleaned = _ANSI_ESCAPE_RE.sub("", value)
    cleaned = _FORBIDDEN_CONTROL_RE.sub("", cleaned)
    if len(cleaned) > max_chars:
        return cleaned[:max_chars]
    return cleaned


def _safe_scalar_value(value: Any) -> str | None:
    if value is None:
        return "unavailable"
    if isinstance(value, (str, int, float, bool)):
        return _sanitize_headless_text(str(value), max_chars=_MAX_HEADLESS_VALUE_CHARS)
    return None


def _format_headless_template(template: str, values: Mapping[str, str]) -> str | None:
    """Expand simple `{key}` placeholders linearly without str.format_map width or attribute evaluation."""
    if len(template) > _MAX_HEADLESS_TEMPLATE_CHARS:
        return None
    out: list[str] = []
    total = 0
    i = 0
    n = len(template)
    while i < n:
        ch = template[i]
        if ch == "{":
            if i + 1 < n and template[i + 1] == "{":
                piece = "{"
                i += 2
            else:
                end = template.find("}", i + 1)
                if end == -1:
                    return None
                key = template[i + 1 : end]
                if not _SAFE_PLACEHOLDER_KEY_RE.fullmatch(key):
                    return None
                piece = values.get(key, "unavailable")
                i = end + 1
        elif ch == "}":
            if i + 1 < n and template[i + 1] == "}":
                piece = "}"
                i += 2
            else:
                return None
        else:
            next_open = template.find("{", i)
            next_close = template.find("}", i)
            stops = [pos for pos in (next_open, next_close) if pos != -1]
            stop = min(stops) if stops else n
            piece = template[i:stop]
            i = stop
        remaining = _MAX_HEADLESS_RENDER_CHARS - total
        if remaining <= 0:
            break
        if len(piece) > remaining:
            out.append(piece[:remaining])
            total = _MAX_HEADLESS_RENDER_CHARS
            break
        out.append(piece)
        total += len(piece)
    return "".join(out)


class PluginScope(StrEnum):
    USER = "user"
    PROJECT = "project"


@dataclass(frozen=True, slots=True)
class DiscoveredPlugin:
    plugin_id: str
    version: str
    scope: PluginScope
    path: Path
    manifest: PluginManifest
    overrides_scope: PluginScope | None = None


@dataclass(frozen=True, slots=True)
class PluginLoadReceipt:
    plugin_id: str
    version: str
    revision_digest: str
    generation: int
    hook_counts: Mapping[str, int]
    approved_grants: frozenset[Capability]


@dataclass(frozen=True, slots=True)
class TriggerDeliveryReceipt:
    plugin_id: str
    trigger_id: str
    event_type: str
    dedupe_key: str
    status: str
    target_roles: tuple[str, ...]
    reason: str
    result: Mapping[str, Any] | None = None


def compute_plugin_tree_digest(plugin_dir: Path) -> str:
    """Compute a deterministic SHA-256 digest over all regular files in a plugin directory."""
    hasher = hashlib.sha256()
    root = plugin_dir.resolve()
    for path in sorted(root.rglob("*")):
        if "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        file_digest = hashlib.sha256(path.read_bytes()).hexdigest()
        hasher.update(f"{rel}:{file_digest}\n".encode())
    return hasher.hexdigest()


def discover_plugins(
    project_root: Path, *, user_root: Path | None = None
) -> tuple[DiscoveredPlugin, ...]:
    """Discover user-wide and project plugins using metadata only (zero code execution)."""
    discovered: dict[str, DiscoveredPlugin] = {}
    roots: list[tuple[PluginScope, Path]] = []
    if user_root is not None:
        roots.append((PluginScope.USER, user_root / ".synth" / "plugins"))
    roots.append((PluginScope.PROJECT, project_root / ".synth" / "plugins"))

    for scope, plugins_dir in roots:
        if not plugins_dir.is_dir() or plugins_dir.is_symlink():
            continue
        for entry in sorted(plugins_dir.iterdir()):
            if not entry.is_dir() or entry.is_symlink():
                continue
            if not (entry / "plugin.toml").is_file():
                continue
            manifest = load_plugin_manifest(entry)
            prior = discovered.get(manifest.id)
            discovered[manifest.id] = DiscoveredPlugin(
                plugin_id=manifest.id,
                version=manifest.version,
                scope=scope,
                path=entry,
                manifest=manifest,
                overrides_scope=prior.scope if prior is not None else None,
            )
    return tuple(discovered[key] for key in sorted(discovered))


class PluginContext:
    """Registration surface handed to a public plugin's `register(ctx)` entrypoint."""

    def __init__(self, manifest: PluginManifest, settings: Mapping[str, Any]) -> None:
        self.manifest = manifest
        self.settings = dict(settings)
        self._declared_tools = {t.id for t in manifest.tools}
        self._declared_triggers = {t.id for t in manifest.triggers}
        self._declared_evaluators = {e.id for e in manifest.evaluators}
        self._declared_projections = {p.id for p in manifest.projections}
        self._declared_services = {
            (s.id, m) for s in manifest.services for m in s.methods
        }
        self.tools: dict[str, ToolHandler] = {}
        self.triggers: dict[str, TriggerHandler] = {}
        self.evaluators: dict[str, EvaluatorHandler] = {}
        self.projections: dict[str, ProjectionHandler] = {}
        self.services: dict[tuple[str, str], ToolHandler] = {}
        self.cleanups: list[CleanupCallback] = []

    def register_tool(self, tool_id: str, handler: ToolHandler) -> None:
        if tool_id not in self._declared_tools:
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                self.manifest.id,
                f"tools.{tool_id}",
                f"cannot register undeclared tool {tool_id!r}",
            )
        if tool_id in self.tools:
            raise SdkValidationError(
                SdkErrorCode.DUPLICATE_HOOK,
                self.manifest.id,
                f"tools.{tool_id}",
                f"duplicate tool hook registration for {tool_id!r}",
            )
        self.tools[tool_id] = handler

    def register_trigger(self, trigger_id: str, handler: TriggerHandler) -> None:
        if trigger_id not in self._declared_triggers:
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                self.manifest.id,
                f"triggers.{trigger_id}",
                f"cannot register undeclared trigger {trigger_id!r}",
            )
        if trigger_id in self.triggers:
            raise SdkValidationError(
                SdkErrorCode.DUPLICATE_HOOK,
                self.manifest.id,
                f"triggers.{trigger_id}",
                f"duplicate trigger hook registration for {trigger_id!r}",
            )
        self.triggers[trigger_id] = handler

    def register_evaluator(self, evaluator_id: str, handler: EvaluatorHandler) -> None:
        if evaluator_id not in self._declared_evaluators:
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                self.manifest.id,
                f"evaluators.{evaluator_id}",
                f"cannot register undeclared evaluator {evaluator_id!r}",
            )
        if evaluator_id in self.evaluators:
            raise SdkValidationError(
                SdkErrorCode.DUPLICATE_HOOK,
                self.manifest.id,
                f"evaluators.{evaluator_id}",
                f"duplicate evaluator hook registration for {evaluator_id!r}",
            )
        self.evaluators[evaluator_id] = handler

    def register_service(self, service_id: str, method: str, handler: ToolHandler) -> None:
        key = (service_id, method)
        if key not in self._declared_services:
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                self.manifest.id,
                f"services.{service_id}.{method}",
                f"cannot register undeclared service method {service_id}.{method}",
            )
        if key in self.services:
            raise SdkValidationError(
                SdkErrorCode.DUPLICATE_HOOK,
                self.manifest.id,
                f"services.{service_id}.{method}",
                f"duplicate service hook registration for {service_id}.{method}",
            )
        self.services[key] = handler

    def register_projection(self, projection_id: str, handler: ProjectionHandler) -> None:
        if projection_id not in self._declared_projections:
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                self.manifest.id,
                f"projections.{projection_id}",
                f"cannot register undeclared projection {projection_id!r}",
            )
        if projection_id in self.projections:
            raise SdkValidationError(
                SdkErrorCode.DUPLICATE_HOOK,
                self.manifest.id,
                f"projections.{projection_id}",
                f"duplicate projection hook registration for {projection_id!r}",
            )
        self.projections[projection_id] = handler

    def register_cleanup(self, callback: CleanupCallback) -> None:
        self.cleanups.append(callback)


@dataclass(frozen=True, slots=True)
class _PluginSnapshot:
    manifest: PluginManifest
    revision_digest: str
    approved_grants: frozenset[Capability]
    settings: Mapping[str, Any]
    file_backup: Mapping[str, bytes]


class _ActivePlugin:
    def __init__(
        self,
        plugin_dir: Path,
        manifest: PluginManifest,
        revision_digest: str,
        generation: int,
        approved_grants: frozenset[Capability],
        settings: Mapping[str, Any],
        ctx: PluginContext,
        rpc: TypedRpcBoundary,
        file_backup: Mapping[str, bytes],
        history: list[_PluginSnapshot],
    ) -> None:
        self.plugin_dir = plugin_dir
        self.manifest = manifest
        self.revision_digest = revision_digest
        self.generation = generation
        self.approved_grants = approved_grants
        self.settings = dict(settings)
        self.ctx = ctx
        self.rpc = rpc
        self.file_backup = dict(file_backup)
        self.history = history


def _capture_files(plugin_dir: Path) -> dict[str, bytes]:
    backup: dict[str, bytes] = {}
    root = plugin_dir.resolve()
    for path in sorted(root.rglob("*")):
        if "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        if path.is_symlink() or not path.is_file():
            continue
        backup[path.relative_to(root).as_posix()] = path.read_bytes()
    return backup


def _restore_files(plugin_dir: Path, backup: Mapping[str, bytes]) -> None:
    root = plugin_dir.resolve()
    existing = set(_capture_files(root))
    target = set(backup)
    for stale in sorted(existing - target):
        (root / stale).unlink(missing_ok=True)
    for rel, content in sorted(backup.items()):
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)


class LocalPluginHost:
    """Headless offline host for testing, reloading, and undoing public SDK plugins."""

    def __init__(self, *, activation_allowed: Callable[[], bool] | None = None) -> None:
        self._activation_allowed = activation_allowed
        self._active: dict[str, _ActivePlugin] = {}
        self._seen_dedupe_keys: dict[tuple[str, str], dict[bytes, None]] = {}
        self._module_counter = 0

    def _check_activation(self, plugin_id: str, *, field: str = "entrypoint") -> None:
        """Recheck host-owned authority at each transition to plugin code."""
        if self._activation_allowed is not None and self._activation_allowed() is not True:
            if plugin_id in self._active:
                try:
                    self.unload(plugin_id)
                except SdkValidationError:
                    pass
            raise SdkValidationError(
                SdkErrorCode.PERMISSION_DENIED,
                plugin_id,
                field,
                "package approval is no longer current",
            )

    def _activate_directory(
        self,
        plugin_dir: Path,
        *,
        approved_grants: frozenset[Capability],
        settings_override: Mapping[str, Any] | None,
        generation: int,
        history: list[_PluginSnapshot],
    ) -> _ActivePlugin:
        manifest = load_plugin_manifest(plugin_dir)
        self._check_activation(manifest.id)
        assert_no_private_sdk_imports(plugin_dir, plugin_id=manifest.id)
        missing_grants = manifest.grants.capabilities - approved_grants
        if missing_grants:
            raise SdkValidationError(
                SdkErrorCode.PERMISSION_DENIED,
                manifest.id,
                "grants.capabilities",
                f"unapproved capabilities {sorted(c.value for c in missing_grants)}",
            )
        effective_settings: dict[str, Any] = {}
        if manifest.settings is not None:
            effective_settings.update(manifest.settings.defaults)
            if settings_override:
                effective_settings.update(settings_override)
            settings_cat = SchemaCatalog(manifest.id, {"settings": manifest.settings.schema})
            settings_cat.validate_object(
                "settings",
                "settings",
                effective_settings,
                error_code=SdkErrorCode.MANIFEST_INVALID,
            )

        catalog = SchemaCatalog(manifest.id, manifest.schemas)
        rpc = TypedRpcBoundary(manifest.id, catalog)
        ctx = PluginContext(manifest, effective_settings)

        if manifest.entrypoint is not None:
            rel_file, func_name = manifest.entrypoint.split(":", 1)
            entry_path = (plugin_dir / rel_file).resolve()
            if not entry_path.is_file() or not entry_path.is_relative_to(plugin_dir.resolve()):
                raise SdkValidationError(
                    SdkErrorCode.MANIFEST_INVALID,
                    manifest.id,
                    "entrypoint",
                    f"entrypoint file {rel_file!r} is missing or escapes plugin root",
                )
            self._module_counter += 1
            mod_name = f"_synth_public_plugin_{manifest.id.replace('-', '_')}_{self._module_counter}"
            spec = importlib.util.spec_from_file_location(mod_name, entry_path)
            if spec is None or spec.loader is None:
                raise SdkValidationError(
                    SdkErrorCode.RELOAD_FAILED,
                    manifest.id,
                    "entrypoint",
                    f"unable to load module spec from {rel_file!r}",
                )
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            try:
                self._check_activation(manifest.id)
                spec.loader.exec_module(module)
                register_fn = getattr(module, func_name, None)
                if not callable(register_fn):
                    raise SdkValidationError(
                        SdkErrorCode.MANIFEST_INVALID,
                        manifest.id,
                        "entrypoint",
                        f"entrypoint callable {func_name!r} not found in {rel_file!r}",
                    )
                self._check_activation(manifest.id)
                register_fn(ctx)
            except SdkValidationError:
                self._run_cleanups(ctx)
                raise
            except Exception as exc:
                self._run_cleanups(ctx)
                raise SdkValidationError(
                    SdkErrorCode.RELOAD_FAILED,
                    manifest.id,
                    "entrypoint",
                    f"plugin initialization failed: {exc}",
                ) from exc
            finally:
                sys.modules.pop(mod_name, None)

        digest = compute_plugin_tree_digest(plugin_dir)
        return _ActivePlugin(
            plugin_dir=plugin_dir.resolve(),
            manifest=manifest,
            revision_digest=digest,
            generation=generation,
            approved_grants=frozenset(approved_grants),
            settings=effective_settings,
            ctx=ctx,
            rpc=rpc,
            file_backup=_capture_files(plugin_dir),
            history=history,
        )

    @staticmethod
    def _run_cleanups(ctx: PluginContext) -> None:
        errors: list[str] = []
        for cb in reversed(ctx.cleanups):
            try:
                cb()
            except Exception as exc:  # noqa: BLE001 - plugin code; every cleanup runs, then all causes are raised
                errors.append(str(exc))
        ctx.tools.clear()
        ctx.triggers.clear()
        ctx.evaluators.clear()
        ctx.projections.clear()
        ctx.services.clear()
        ctx.cleanups.clear()
        if errors:
            raise SdkValidationError(
                SdkErrorCode.RELOAD_FAILED,
                ctx.manifest.id,
                "cleanup",
                f"cleanup callbacks failed: {'; '.join(errors)}",
            )

    @staticmethod
    def _counts(active: _ActivePlugin) -> dict[str, int]:
        return {
            "tools": len(active.ctx.tools),
            "triggers": len(active.ctx.triggers),
            "evaluators": len(active.ctx.evaluators),
            "services": len(active.ctx.services),
            "projections": len(active.ctx.projections),
            "cleanups": len(active.ctx.cleanups),
        }

    def load(
        self,
        plugin_dir: Path,
        *,
        approved_grants: frozenset[Capability] | None = None,
        settings_override: Mapping[str, Any] | None = None,
    ) -> PluginLoadReceipt:
        manifest = load_plugin_manifest(plugin_dir)
        if manifest.id in self._active:
            raise SdkValidationError(
                SdkErrorCode.DUPLICATE_HOOK,
                manifest.id,
                "plugin",
                "plugin is already loaded; call reload() instead",
            )
        grants = approved_grants if approved_grants is not None else frozenset()
        active = self._activate_directory(
            plugin_dir,
            approved_grants=grants,
            settings_override=settings_override,
            generation=1,
            history=[],
        )
        self._active[manifest.id] = active
        return PluginLoadReceipt(
            plugin_id=manifest.id,
            version=active.manifest.version,
            revision_digest=active.revision_digest,
            generation=active.generation,
            hook_counts=self._counts(active),
            approved_grants=active.approved_grants,
        )

    def reload(
        self,
        plugin_id: str,
        *,
        approved_grants: frozenset[Capability] | None = None,
        settings_override: Mapping[str, Any] | None = None,
    ) -> PluginLoadReceipt:
        if plugin_id not in self._active:
            raise SdkValidationError(
                SdkErrorCode.RELOAD_FAILED, plugin_id, "plugin", "plugin is not loaded"
            )
        prior = self._active[plugin_id]
        snapshot = _PluginSnapshot(
            manifest=prior.manifest,
            revision_digest=prior.revision_digest,
            approved_grants=prior.approved_grants,
            settings=dict(prior.settings),
            file_backup=dict(prior.file_backup),
        )
        grants = approved_grants if approved_grants is not None else prior.approved_grants
        settings = settings_override if settings_override is not None else prior.settings

        # Dispose all prior hooks before re-registering so reload never leaves duplicates.
        self._run_cleanups(prior.ctx)
        try:
            updated = self._activate_directory(
                prior.plugin_dir,
                approved_grants=grants,
                settings_override=settings,
                generation=prior.generation + 1,
                history=[*prior.history, snapshot],
            )
        except SdkValidationError:
            # Restore prior working revision cleanly on reload failure.
            _restore_files(prior.plugin_dir, snapshot.file_backup)
            restored = self._activate_directory(
                prior.plugin_dir,
                approved_grants=snapshot.approved_grants,
                settings_override=snapshot.settings,
                generation=prior.generation,
                history=list(prior.history),
            )
            self._active[plugin_id] = restored
            raise
        self._forget_events(plugin_id)
        self._active[plugin_id] = updated
        return PluginLoadReceipt(
            plugin_id=plugin_id,
            version=updated.manifest.version,
            revision_digest=updated.revision_digest,
            generation=updated.generation,
            hook_counts=self._counts(updated),
            approved_grants=updated.approved_grants,
        )

    def undo(self, plugin_id: str) -> PluginLoadReceipt:
        if plugin_id not in self._active:
            raise SdkValidationError(
                SdkErrorCode.UNDO_UNAVAILABLE, plugin_id, "plugin", "plugin is not loaded"
            )
        current = self._active[plugin_id]
        if not current.history:
            raise SdkValidationError(
                SdkErrorCode.UNDO_UNAVAILABLE,
                plugin_id,
                "undo",
                "no previous revision available to undo",
            )
        previous = current.history[-1]
        remaining_history = list(current.history[:-1])
        self._run_cleanups(current.ctx)
        _restore_files(current.plugin_dir, previous.file_backup)
        restored = self._activate_directory(
            current.plugin_dir,
            approved_grants=previous.approved_grants,
            settings_override=previous.settings,
            generation=current.generation + 1,
            history=remaining_history,
        )
        self._forget_events(plugin_id)
        self._active[plugin_id] = restored
        return PluginLoadReceipt(
            plugin_id=plugin_id,
            version=restored.manifest.version,
            revision_digest=restored.revision_digest,
            generation=restored.generation,
            hook_counts=self._counts(restored),
            approved_grants=restored.approved_grants,
        )

    def _forget_events(self, plugin_id: str) -> None:
        for key in tuple(self._seen_dedupe_keys):
            if key[0] == plugin_id:
                del self._seen_dedupe_keys[key]

    def unload(self, plugin_id: str) -> int:
        self._forget_events(plugin_id)
        if plugin_id not in self._active:
            return 0
        active = self._active.pop(plugin_id)
        disposed = sum(self._counts(active).values())
        self._run_cleanups(active.ctx)
        return disposed

    def hook_counts(self, plugin_id: str) -> dict[str, int]:
        if plugin_id not in self._active:
            return {
                "tools": 0,
                "triggers": 0,
                "evaluators": 0,
                "services": 0,
                "projections": 0,
                "cleanups": 0,
            }
        return self._counts(self._active[plugin_id])

    def _loaded(self, plugin_id: str, field: str) -> _ActivePlugin:
        if plugin_id not in self._active:
            raise SdkValidationError(SdkErrorCode.EXECUTION_REFUSED, plugin_id, field, "plugin is not loaded")
        return self._active[plugin_id]

    def get_manifest(self, plugin_id: str) -> PluginManifest:
        return self._loaded(plugin_id, "plugin").manifest

    def pin_tool(self, plugin_id: str, tool_id: str, payload: JsonObject) -> ToolPin:
        self._check_activation(plugin_id, field=f"tools.{tool_id}")
        active = self._loaded(plugin_id, f"tools.{tool_id}")
        spec = next((t for t in active.manifest.tools if t.id == tool_id), None)
        if spec is None or tool_id not in active.ctx.tools:
            raise SdkValidationError(
                SdkErrorCode.EXECUTION_REFUSED, plugin_id, tool_id, "unregistered job tool",
            )
        return ToolPin.capture(active.manifest, spec, active.revision_digest, active.settings, payload)

    def invoke_tool(
        self,
        plugin_id: str,
        tool_id: str,
        payload: JsonObject,
        *,
        approved_tiers: frozenset[ApprovalTier] = frozenset({ApprovalTier.READ}),
        before_dispatch: Callable[[ToolPin], None] | None = None,
    ) -> RpcCallReceipt:
        self._check_activation(plugin_id, field=f"tools.{tool_id}")
        active = self._loaded(plugin_id, f"tools.{tool_id}")
        tool_spec = next((t for t in active.manifest.tools if t.id == tool_id), None)
        if tool_spec is None or tool_id not in active.ctx.tools:
            raise SdkValidationError(
                SdkErrorCode.EXECUTION_REFUSED,
                plugin_id,
                f"tools.{tool_id}",
                f"tool {tool_id!r} is not registered",
            )
        if tool_spec.approval not in approved_tiers:
            raise SdkValidationError(
                SdkErrorCode.PERMISSION_DENIED,
                plugin_id,
                f"tools.{tool_id}",
                f"tool requires {tool_spec.approval.value} approval tier",
                expected=tool_spec.approval.value,
            )
        check_tool_limits(active.manifest, active.approved_grants, tool_spec, payload)
        if before_dispatch is not None:
            payload, _ = SchemaCatalog(plugin_id, active.manifest.schemas).validate_object(
                tool_spec.input_schema_ref, tool_id, payload, error_code=SdkErrorCode.INPUT_INVALID,
            )
            before_dispatch(ToolPin.capture(
                active.manifest, tool_spec, active.revision_digest, active.settings, payload,
            ))
            self._check_activation(plugin_id, field=f"tools.{tool_id}")
            if self._loaded(plugin_id, tool_id) is not active:
                raise SdkValidationError(
                    SdkErrorCode.EXECUTION_REFUSED, plugin_id, tool_id, "plugin changed during admission",
                )
        return active.rpc.call(
            subject=f"tool:{tool_id}",
            input_schema_ref=tool_spec.input_schema_ref,
            output_schema_ref=tool_spec.output_schema_ref,
            payload=payload,
            handler=active.ctx.tools[tool_id],
        )

    def invoke_evaluator(
        self, plugin_id: str, evaluator_id: str, payload: JsonObject
    ) -> RpcCallReceipt:
        self._check_activation(plugin_id, field=f"evaluators.{evaluator_id}")
        active = self._loaded(plugin_id, f"evaluators.{evaluator_id}")
        ev_spec = next((e for e in active.manifest.evaluators if e.id == evaluator_id), None)
        if ev_spec is None or evaluator_id not in active.ctx.evaluators:
            raise SdkValidationError(
                SdkErrorCode.EXECUTION_REFUSED, plugin_id, f"evaluators.{evaluator_id}",
                f"evaluator {evaluator_id!r} is not registered",
            )
        return active.rpc.call(
            subject=f"evaluator:{evaluator_id}",
            input_schema_ref=ev_spec.input_schema_ref,
            output_schema_ref=ev_spec.output_schema_ref,
            payload=payload,
            handler=active.ctx.evaluators[evaluator_id],
        )

    def call_service(self, plugin_id: str, service_id: str, method: str, payload: JsonObject) -> RpcCallReceipt:
        self._check_activation(plugin_id, field=f"services.{service_id}.{method}")
        active = self._loaded(plugin_id, f"services.{service_id}")
        spec = next((s for s in active.manifest.services if s.id == service_id), None)
        handler = active.ctx.services.get((service_id, method))
        if spec is None or handler is None:
            raise SdkValidationError(
                SdkErrorCode.EXECUTION_REFUSED, plugin_id, f"services.{service_id}.{method}",
                f"service method {service_id}.{method} is not registered",
            )
        return active.rpc.call(
            subject=f"service:{service_id}.{method}",
            input_schema_ref=spec.input_schema_ref,
            output_schema_ref=spec.output_schema_ref,
            payload=payload,
            handler=handler,
        )

    def project(
        self, plugin_id: str, projection_id: str, state: JsonObject | None, events: list[JsonObject]
    ) -> JsonObject:
        """``handler({"state": …, "events": […]})`` returns the next state, which must fit its schema."""
        self._check_activation(plugin_id, field=f"projections.{projection_id}")
        active = self._loaded(plugin_id, f"projections.{projection_id}")
        spec = next((p for p in active.manifest.projections if p.id == projection_id), None)
        handler = active.ctx.projections.get(projection_id)
        if spec is None or handler is None:
            raise SdkValidationError(
                SdkErrorCode.EXECUTION_REFUSED, plugin_id, f"projections.{projection_id}", "not registered"
            )
        reduced = handler({"state": state, "events": events})
        validated, _ = SchemaCatalog(plugin_id, active.manifest.schemas).validate_object(
            spec.state_schema_ref, f"projection:{projection_id}", reduced, error_code=SdkErrorCode.OUTPUT_INVALID
        )
        return validated

    def dispatch_event(
        self,
        event_type: str,
        payload: JsonObject,
        *,
        dedupe_key: str | None = None,
    ) -> tuple[TriggerDeliveryReceipt, ...]:
        receipts: list[TriggerDeliveryReceipt] = []
        for plugin_id, active in sorted(self._active.items()):
            self._check_activation(plugin_id, field=f"events.{event_type}")
            for trigger in active.manifest.triggers:
                if trigger.event_type != event_type:
                    continue
                resolved_key = dedupe_key or "|".join(
                    str(payload.get(field, "<missing>")) for field in trigger.dedupe_key_fields
                )
                if Capability.EVENT_SUBSCRIBE not in active.approved_grants:
                    receipts.append(
                        TriggerDeliveryReceipt(
                            plugin_id=plugin_id,
                            trigger_id=trigger.id,
                            event_type=event_type,
                            dedupe_key=resolved_key,
                            status="denied",
                            target_roles=trigger.target_roles,
                            reason="missing event_subscribe capability",
                        )
                    )
                    continue
                # A mount's short replay window is separate from durable journal custody.
                window = self._seen_dedupe_keys.setdefault((plugin_id, trigger.id), {})
                seen_id = hashlib.sha256(resolved_key.encode("utf-8")).digest()
                if seen_id in window:
                    receipts.append(
                        TriggerDeliveryReceipt(
                            plugin_id=plugin_id,
                            trigger_id=trigger.id,
                            event_type=event_type,
                            dedupe_key=resolved_key,
                            status="deduplicated",
                            target_roles=trigger.target_roles,
                            reason="event already processed for dedupe key",
                        )
                    )
                    continue
                handler = active.ctx.triggers.get(trigger.id)
                if handler is None:
                    receipts.append(
                        TriggerDeliveryReceipt(
                            plugin_id=plugin_id,
                            trigger_id=trigger.id,
                            event_type=event_type,
                            dedupe_key=resolved_key,
                            status="skipped",
                            target_roles=trigger.target_roles,
                            reason="no trigger handler registered",
                        )
                    )
                    continue
                self._check_activation(plugin_id, field=f"triggers.{trigger.id}")
                outcome = handler(dict(payload))
                self._check_activation(plugin_id, field=f"triggers.{trigger.id}")
                if self._active.get(plugin_id) is not active:
                    raise SdkValidationError(
                        SdkErrorCode.EXECUTION_REFUSED, plugin_id, trigger.id, "mount changed during delivery"
                    )
                if len(window) >= _DEDUPE_WINDOW:
                    del window[next(iter(window))]
                window[seen_id] = None
                if outcome and outcome.get("wake") is True:
                    receipts.append(
                        TriggerDeliveryReceipt(
                            plugin_id=plugin_id,
                            trigger_id=trigger.id,
                            event_type=event_type,
                            dedupe_key=resolved_key,
                            status="woke",
                            target_roles=trigger.target_roles,
                            reason=str(outcome.get("reason", "condition met")),
                            result=dict(outcome),
                        )
                    )
                else:
                    receipts.append(
                        TriggerDeliveryReceipt(
                            plugin_id=plugin_id,
                            trigger_id=trigger.id,
                            event_type=event_type,
                            dedupe_key=resolved_key,
                            status="skipped",
                            target_roles=trigger.target_roles,
                            reason=str((outcome or {}).get("reason", "threshold not met")),
                            result=dict(outcome) if outcome else None,
                        )
                    )
        return tuple(receipts)

    def render_view_headless(
        self, plugin_id: str, view_id: str, measurement: Mapping[str, Any]
    ) -> str:
        """Render a declarative view using its text fallback without any UI dependency."""
        self._check_activation(plugin_id, field=f"views.{view_id}")
        manifest = self.get_manifest(plugin_id)
        view = next((v for v in manifest.views if v.id == view_id), None)
        if view is None:
            raise SdkValidationError(
                SdkErrorCode.EXECUTION_REFUSED,
                plugin_id,
                f"views.{view_id}",
                f"unknown view {view_id!r}",
            )
        safe_values: dict[str, str] = {}
        for key, value in measurement.items():
            if not isinstance(key, str):
                continue
            scalar = _safe_scalar_value(value)
            if scalar is not None:
                safe_values[key] = scalar
        rendered = _format_headless_template(view.text_fallback, safe_values)
        if rendered is not None:
            return _sanitize_headless_text(rendered, max_chars=_MAX_HEADLESS_RENDER_CHARS)
        safe_title = _sanitize_headless_text(view.title, max_chars=256)
        pairs = ", ".join(
            f"{_sanitize_headless_text(k, max_chars=64)}={v}" for k, v in sorted(safe_values.items())
        )
        fallback = f"{safe_title}: {pairs}" if pairs else safe_title
        return _sanitize_headless_text(fallback, max_chars=_MAX_HEADLESS_RENDER_CHARS)
