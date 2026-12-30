"""Mount SDK callbacks as messages. Only a disposable sandbox imports the reviewed bytes."""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from synth_code_plugins._sdk.backend_process import BackendRefused, invoke_backend

from ..limits import LIMITS
from ..plugin_sdk.bundle_models import BUNDLE_LOCK_FILENAME
from ..plugin_sdk.contracts import MAX_DECLARATIONS, Capability, SdkErrorCode, SdkValidationError
from ..plugin_sdk.manifest import load_plugin_manifest
from ..plugin_sdk.runtime import (
    LocalPluginHost,
    PluginContext,
    PluginLoadReceipt,
    _ActivePlugin,
    _capture_files,
    _PluginSnapshot,
    compute_plugin_tree_digest,
)
from ..plugin_sdk.schemas import SchemaCatalog, TypedRpcBoundary
from .package_files import copy_package

__all__ = ("ConfinedPluginHost", "capture_revision")

_WORKER = "synth_code.plugin_runtime._confined_worker"
_HISTORY_LIMIT = 8


def capture_revision(
    package: Path, expected_digest: str | None, *, installed: bool = False,
) -> tuple[str, dict[str, bytes]]:
    """Read one bounded tree without links. Never use the author's folder as a sandbox mount."""
    package = package.absolute()
    try:
        with TemporaryDirectory(prefix="sdk-review-") as private:
            folder = Path(private)
            copy_package(package.parent, package.name, folder)
            if any(folder.rglob("*.pyc")):
                raise ValueError("package contains bytecode")
            if installed:
                # The signed-off payload excludes the package manager's generated lock.
                (folder / BUNDLE_LOCK_FILENAME).unlink(missing_ok=True)
            digest = compute_plugin_tree_digest(folder)
            if expected_digest is not None and digest != expected_digest:
                raise SdkValidationError(
                    SdkErrorCode.PERMISSION_DENIED, package.name, "revision", "reviewed package changed"
                )
            return digest, _capture_files(folder)
    except SdkValidationError:
        raise
    except (OSError, ValueError) as error:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID, package.name, "package", "unsafe or unreadable revision"
        ) from error


def _stage(folder: Path, files: Mapping[str, bytes]) -> None:
    for relative, data in files.items():
        path = folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o400)


def _worker(python: Path, snapshot: _PluginSnapshot, family: str, key: str | tuple, payload: dict) -> dict:
    plugin = snapshot.manifest.id
    try:
        with TemporaryDirectory(prefix="sdk-call-") as private:
            folder = Path(private).resolve() / "package"
            folder.mkdir(mode=0o700)
            _stage(folder, snapshot.file_backup)
            request = {
                "id": plugin, "package": str(folder), "revision": snapshot.revision_digest,
                "grants": sorted(grant.value for grant in snapshot.approved_grants),
                "settings": snapshot.settings, "family": family, "key": key, "payload": payload,
            }
            return invoke_backend(
                python, Path(sys.base_prefix), _WORKER, folder.with_name("state"), frozenset(),
                request, timeout=LIMITS.plugin_event_page_seconds, read_paths=(folder,), writable_state=False,
            )
    except (OSError, TypeError, ValueError, RecursionError) as error:
        code = SdkErrorCode.EXECUTION_REFUSED
        if isinstance(error, BackendRefused) and error.cause in SdkErrorCode._value2member_map_:
            code = SdkErrorCode(error.cause)
        raise SdkValidationError(code, plugin, family, "confined callback refused") from error


def _registration(context: PluginContext, registered: dict, proxy: Callable) -> None:
    """Register only manifest-declared hook names. A worker cannot supply a callable."""
    methods = {
        "tools": context.register_tool, "evaluators": context.register_evaluator,
        "projections": context.register_projection, "triggers": context.register_trigger,
        "services": context.register_service,
    }
    try:
        if set(registered) != {*methods, "cleanups"}:
            raise ValueError
        for family, register in methods.items():
            keys = registered[family]
            if type(keys) is not list or len(keys) > MAX_DECLARATIONS:
                raise ValueError
            for key in keys:
                if family == "services":
                    if type(key) is not list or len(key) != 2 or any(type(part) is not str for part in key):
                        raise ValueError
                    register(*key, proxy(family, tuple(key)))
                elif type(key) is str:
                    register(key, proxy(family, key))
                else:
                    raise ValueError
        count = registered["cleanups"]
        if type(count) is not int or not 0 <= count <= MAX_DECLARATIONS:
            raise ValueError
        # The real callbacks finish inside each worker, including the registration probe.
        for _ in range(count):
            context.register_cleanup(lambda: None)
    except (TypeError, ValueError) as error:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID, context.manifest.id, "registration", "invalid callback list"
        ) from error


def _snapshot(
    package: Path, digest: str | None, grants: frozenset[Capability], settings: Mapping[str, Any] | None,
    *, installed: bool = False,
) -> _PluginSnapshot:
    revision, files = capture_revision(package, digest, installed=installed)
    with TemporaryDirectory(prefix="sdk-manifest-") as private:
        _stage(Path(private), files)
        manifest = load_plugin_manifest(Path(private))
    requested = manifest.grants.capabilities
    if requested - grants:
        raise SdkValidationError(
            SdkErrorCode.PERMISSION_DENIED, manifest.id, "grants.capabilities", "missing package grants"
        )
    effective = {}
    if manifest.settings is not None:
        catalog = SchemaCatalog(manifest.id, {"settings": manifest.settings.schema})
        effective, _ = catalog.validate_object(
            "settings", "settings", {**manifest.settings.defaults, **(settings or {})},
            error_code=SdkErrorCode.MANIFEST_INVALID,
        )
    return _PluginSnapshot(manifest, revision, frozenset(requested), effective, files)


class ConfinedPluginHost(LocalPluginHost):
    """Use the SDK's typed call boundary with stateless, read-only, offline OS workers.

    Undo reactivates a reviewed snapshot. It never writes files in an author's working tree.
    A host providing an activation predicate must check authority for the pinned revision.
    """

    def __init__(
        self, *, activation_allowed: Callable[[], bool] | None = None,
        python: Path | None = None, expected_digest: str | None = None,
    ) -> None:
        super().__init__(activation_allowed=activation_allowed)
        self._python = python or Path(sys.executable)
        self._expected_digest = expected_digest
        self._installed: dict[str, Callable[[], bool]] = {}

    def _check_activation(self, plugin_id: str, *, field: str = "entrypoint") -> None:
        super()._check_activation(plugin_id, field=field)
        current = self._installed.get(plugin_id)
        if current is not None and current() is not True:
            self.unload(plugin_id)
            raise SdkValidationError(
                SdkErrorCode.PERMISSION_DENIED, plugin_id, field, "installed approval has changed"
            )

    def unload(self, plugin_id: str) -> int:
        self._installed.pop(plugin_id, None)
        return super().unload(plugin_id)

    def load_installed(
        self, plugin_dir: Path, *, plugin_id: str, approved_grants: frozenset[Capability],
        expected_digest: str, current: Callable[[], bool],
    ) -> PluginLoadReceipt:
        """Only a fresh install review can change a package on this mount."""
        if plugin_id in self._active or plugin_id in self._installed:
            raise SdkValidationError(SdkErrorCode.DUPLICATE_HOOK, plugin_id, "plugin", "already loaded")
        snapshot = _snapshot(plugin_dir, expected_digest, approved_grants, None, installed=True)
        if snapshot.manifest.id != plugin_id:
            raise SdkValidationError(SdkErrorCode.PERMISSION_DENIED, plugin_id, "plugin", "identity changed")
        self._installed[plugin_id] = current
        try:
            return self._mount(plugin_dir.absolute(), snapshot, [], None)
        finally:
            if plugin_id not in self._active:
                self._installed.pop(plugin_id, None)

    def _mount(
        self, root: Path, snapshot: _PluginSnapshot, history: list[_PluginSnapshot], prior: _ActivePlugin | None,
        before_publish: Callable[[], object] | None = None,
    ) -> PluginLoadReceipt:
        manifest = snapshot.manifest
        plugin = manifest.id
        if self._expected_digest is not None and self._expected_digest != snapshot.revision_digest:
            raise SdkValidationError(SdkErrorCode.PERMISSION_DENIED, plugin, "revision", "revision differs")
        if self._active.get(plugin) is not prior:
            raise SdkValidationError(SdkErrorCode.DUPLICATE_HOOK, plugin, "plugin", "unexpected mount")
        self._check_activation(plugin)
        registration = _worker(self._python, snapshot, "registration", "", {})
        self._check_activation(plugin)
        context = PluginContext(manifest, snapshot.settings)

        def proxy(family, key):
            def call(payload):
                self._check_activation(plugin, field=family)
                if self._active.get(plugin) is not active:
                    raise SdkValidationError(SdkErrorCode.EXECUTION_REFUSED, plugin, family, "stale hook")
                reply = _worker(self._python, snapshot, family, key, payload)
                self._check_activation(plugin, field=family)
                if self._active.get(plugin) is not active or set(reply) != {"value"}:
                    raise SdkValidationError(SdkErrorCode.EXECUTION_REFUSED, plugin, family, "stale reply")
                value = reply["value"]
                if type(value) is not dict and not (family == "triggers" and value is None):
                    raise SdkValidationError(SdkErrorCode.OUTPUT_INVALID, plugin, family, "expected object")
                return value
            return call

        _registration(context, registration, proxy)
        active = _ActivePlugin(
            root, manifest, snapshot.revision_digest, 1 if prior is None else prior.generation + 1,
            snapshot.approved_grants, snapshot.settings, context,
            TypedRpcBoundary(plugin, SchemaCatalog(plugin, manifest.schemas)), snapshot.file_backup, history,
        )
        if self._active.get(plugin) is not prior:
            raise SdkValidationError(SdkErrorCode.EXECUTION_REFUSED, plugin, "plugin", "mount changed")
        # The new worker and schemas are ready. Keep the old hooks if consent fails.
        if before_publish is not None:
            before_publish()
        if prior is not None:
            self.unload(plugin)
        self._active[plugin] = active
        return PluginLoadReceipt(
            plugin, manifest.version, active.revision_digest, active.generation, self._counts(active), active.approved_grants
        )

    def load(
        self, plugin_dir: Path, *, approved_grants: frozenset[Capability] | None = None,
        settings_override: Mapping[str, Any] | None = None, expected_digest: str | None = None,
        before_publish: Callable[[], object] | None = None,
    ) -> PluginLoadReceipt:
        snapshot = _snapshot(
            plugin_dir, self._expected_digest if expected_digest is None else expected_digest,
            approved_grants or frozenset(), settings_override,
        )
        return self._mount(plugin_dir.absolute(), snapshot, [], None, before_publish)

    def reload(
        self, plugin_id: str, *, approved_grants: frozenset[Capability] | None = None,
        settings_override: Mapping[str, Any] | None = None, expected_digest: str | None = None,
        before_publish: Callable[[], object] | None = None,
    ) -> PluginLoadReceipt:
        if plugin_id in self._installed:
            raise SdkValidationError(
                SdkErrorCode.PERMISSION_DENIED, plugin_id, "reload", "installed package requires a new review"
            )
        current = self._loaded(plugin_id, "reload")
        previous = _PluginSnapshot(
            current.manifest, current.revision_digest, current.approved_grants, current.settings, current.file_backup
        )
        replacement = _snapshot(
            current.plugin_dir, current.revision_digest if expected_digest is None else expected_digest,
            current.approved_grants if approved_grants is None else approved_grants,
            current.settings if settings_override is None else settings_override,
        )
        if replacement.manifest.id != plugin_id:
            raise SdkValidationError(SdkErrorCode.PERMISSION_DENIED, plugin_id, "plugin", "identity changed")
        return self._mount(
            current.plugin_dir, replacement, [*current.history, previous][-_HISTORY_LIMIT:], current, before_publish
        )

    def undo(self, plugin_id: str) -> PluginLoadReceipt:
        current = self._loaded(plugin_id, "undo")
        if not current.history:
            raise SdkValidationError(SdkErrorCode.UNDO_UNAVAILABLE, plugin_id, "undo", "no earlier revision")
        return self._mount(current.plugin_dir, current.history[-1], current.history[:-1], current)
